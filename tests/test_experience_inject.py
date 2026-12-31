"""Unit tests for experience injection assembly (spec v0.2 §7.2).

Covers the Top-4 candidate window, last-line truncation (``…（已截断）``) and
whole-card dropping, including the ``over-budget-4`` scenario from the
rpa-console.html prototype (4 long-summary cards → 3 injected, 3rd trimmed by
41 chars, 4th dropped entirely; 825 → 600 chars).
"""
from __future__ import annotations

from datetime import datetime

from skydive_agent.config import ExperienceConfig
from skydive_agent.context.experience_inject import (
    INJECT_FOOTER,
    INJECT_HEADER,
    TRUNCATION_MARKER,
    build_inject_block,
    card_prefix,
    card_summary,
    inject_for_query,
)
from skydive_agent.context.experience_store import (
    ExperienceCard,
    ExperienceScope,
    ExperienceStats,
    ExperienceStore,
)

NOW = datetime(2026, 12, 22, 18, 0, 0)
RECENT = "2026-12-22 17:30:00"

# Long-summary texts copied 1:1 from the rpa-console.html over-budget-4 preset.
LONG_A = (
    "批量重命名分两步走：先 dry-run 列出每个文件的「旧名 → 新名 → 金额 → 月份」映射，检查重名冲突数为 0 再落盘；"
    "落盘时用 mv -n，保留原文件的创建时间，失败的文件单独汇总，不要边识别边改名，避免中途失败留下半改状态；"
    "改名完成后核对文件数：保留 + 重命名 + 待确认 应等于扫描总数，不等就停下排查并把映射清单写入日志归档"
)
LONG_B = (
    "下载目录里很容易出现「发票.pdf」「发票(1).pdf」同名或近名文件；用 mv 覆盖前先判断目标是否存在，"
    "存在就加序号后缀并记入日志，绝不静默覆盖；批量脚本必须 set -e 并逐条打印结果，一旦中途失败就停止后续改名，"
    "避免一半改完一半没改；改名前把原文件名写入日志首行，出错时可据此恢复；日志按批次追加，不要在循环里覆盖写同一行"
)
LONG_C = (
    "扫描件 PDF 的文本层为空，直接复制或 pdftotext 只会得到空白；改用 macOS Vision 做 OCR，"
    "语言优先级指定 zh-Hans 再 en-US，识别区域裁到页面下半部分找「价税合计」更稳，单页耗时约 0.6s，"
    "超过 300dpi 的图先缩到 1600px 再识别；识别结果写入临时 JSON，等全部页面处理完再统一采用，避免半截写入"
)
LONG_D = (
    "每次整理先输出「保留 / 重命名 / 移入 _duplicates / 待确认」四组清单，不直接删除任何文件；"
    "金额或抬头拿不准的一律归入待确认，等用户确认后再继续，单次运行最多处理 30 个文件，超出就分批并在日志里记录批号，"
    "方便断点续跑与复盘；待确认清单里附上判定原因（金额缺失 / 抬头不符 / 同名冲突），确认后自动归档到对应月份目录"
)


def _card(
    *,
    id: str,
    kind: str,
    goal: str = "整理下载目录里的发票",
    confidence: float = 0.8,
    seen: int = 1,
    playbook: list[str] | None = None,
    failure_lesson: str = "",
    do_not: list[str] | None = None,
    aliases: list[str] | None = None,
    apps: tuple[str, ...] = ("Finder",),
    platform: str = "macos",
    status: str = "active",
    last_used: str = RECENT,
    updated_at: str = RECENT,
) -> ExperienceCard:
    return ExperienceCard(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        created_at=RECENT,
        updated_at=updated_at,
        goal_pattern=goal,
        aliases=list(aliases or []),
        scope=ExperienceScope(apps=list(apps), platform=platform),
        playbook=list(playbook or []),
        failure_lesson=failure_lesson,
        do_not=list(do_not or []),
        stats=ExperienceStats(
            seen=seen,
            success_after_hint=0,
            contradictions=0,
            last_used=last_used,
            last_seen=last_used,
            confidence=confidence,
        ),
        status=status,  # type: ignore[arg-type]
        source="human",
    )


def _over_budget_4_cards() -> list[ExperienceCard]:
    return [
        _card(
            id="exp_20261222T170800_4a1b2c",
            kind="success_playbook",
            confidence=0.84,
            seen=9,
            playbook=[LONG_A],
            aliases=["发票批量重命名", "整理发票文件名", "发票按月份归档"],
        ),
        _card(
            id="exp_20261222T170800_5b2c3d",
            kind="failure_lesson",
            confidence=0.72,
            seen=5,
            failure_lesson=LONG_B,
            aliases=["发票文件名冲突", "发票被覆盖了", "mv 覆盖同名文件"],
        ),
        _card(
            id="exp_20261222T170800_6c3d4e",
            kind="env_note",
            confidence=0.69,
            seen=3,
            playbook=[LONG_C],
            aliases=["扫描发票识别", "发票 OCR 空白", "发票没有文本"],
        ),
        _card(
            id="exp_20261222T170800_7d4e5f",
            kind="preference",
            confidence=0.64,
            seen=4,
            playbook=[LONG_D],
            aliases=["整理发票偏好", "发票整理先出清单", "删除前先确认"],
        ),
    ]


def _hits_for_over_budget_4(cards: list[ExperienceCard]):
    store = ExperienceStore.from_cards(cards)
    return store.retrieve(
        "整理下载目录里的发票",
        app_hints=["Finder"],
        platform="macos",
        now=NOW,
    )


# ---------------------------------------------------------------------------
# over-budget-4: Top-4 window → 3 kept (3rd trimmed) + 4th dropped entirely
# ---------------------------------------------------------------------------


def test_over_budget_4_injects_three_trims_third_and_drops_fourth():
    cards = _over_budget_4_cards()
    assert [len(LONG_A), len(LONG_B), len(LONG_C), len(LONG_D)] == [171, 167, 178, 170]

    hits = _hits_for_over_budget_4(cards)
    assert [h.experience_id for h in hits] == [c.id for c in cards]

    res = build_inject_block(hits, ExperienceConfig())

    assert res.candidates == 4
    assert res.injected == 3
    assert res.chars == 600
    assert res.raw_chars == 825
    assert res.limit == 600
    assert res.truncated is True

    assert [len(line) for line in res.lines] == [21, 190, 186, 162, 37]
    assert res.lines[0] == INJECT_HEADER
    assert res.lines[-1] == INJECT_FOOTER
    assert res.lines[3].startswith("- [环境备注 · 置信 0.69] ")
    assert res.lines[3].endswith(TRUNCATION_MARKER)
    assert res.lines[3].endswith("缩到 1600" + TRUNCATION_MARKER)

    assert res.trimmed_card == 3
    assert res.trimmed_chars == 41
    assert res.dropped_count == 1
    assert res.dropped_from == 4
    assert res.dropped_ids == ("exp_20261222T170800_7d4e5f",)
    # The dropped 4th card must not appear in the injected block at all.
    assert "每次整理先输出" not in res.text
    assert "用户偏好" not in res.text

    assert res.meta == "已注入 3 条 · 丢弃 1 条 · 600 / 600 字符 · 已截断（原文 825 字符）"
    assert res.notice.startswith(
        "⚠ 已触发 600 字符预算截断：第 3 条摘要截去 41 字符；"
        "第 4 条低分卡片（用户偏好 · 置信 0.64）整条丢弃、未注入。"
        "候选原文 825 字符 → 注入 3 条 600 字符；"
    )
    assert "「…（已截断）」之后的内容与整条丢弃的卡片不会进入首步提示" in res.notice

    payload = res.to_dict()
    assert payload == {
        "candidates": 4,
        "injected": 3,
        "dropped_count": 1,
        "dropped_from": 4,
        "dropped_ids": ["exp_20261222T170800_7d4e5f"],
        "trimmed_card": 3,
        "trimmed_chars": 41,
        "chars": 600,
        "raw_chars": 825,
        "limit": 600,
        "truncated": True,
        "lines": 5,
        "meta": res.meta,
        "notice": res.notice,
    }


def test_inject_for_query_over_budget_4_matches_retrieval_and_assembly():
    cards = _over_budget_4_cards()
    store = ExperienceStore.from_cards(cards, config=ExperienceConfig())

    hits, res = inject_for_query(
        store,
        "整理下载目录里的发票",
        app_hints=["Finder"],
        platform="macos",
        now=NOW,
    )

    assert [h.experience_id for h in hits] == [c.id for c in cards]
    assert res.candidates == 4
    assert res.injected == 3
    assert res.chars == 600
    assert res.raw_chars == 825
    assert res.trimmed_card == 3
    assert res.trimmed_chars == 41
    assert res.dropped_count == 1
    assert res.dropped_ids == ("exp_20261222T170800_7d4e5f",)


def test_three_candidates_trim_last_line_without_dropping():
    cards = _over_budget_4_cards()[:3]
    hits = _hits_for_over_budget_4(cards)
    res = build_inject_block(hits, ExperienceConfig())

    assert res.candidates == 3
    assert res.injected == 3
    assert res.chars == 600
    assert res.raw_chars == 635
    assert res.trimmed_card == 3
    assert res.trimmed_chars == 41
    assert res.dropped_count == 0
    assert res.dropped_from is None
    assert res.dropped_ids == ()
    assert res.meta == "已注入 3 条 · 600 / 600 字符 · 已截断（原文 635 字符）"
    assert res.notice == (
        "⚠ 已触发 600 字符预算截断：第 3 条摘要截去 41 字符。"
        "候选原文 635 字符 → 注入 3 条 600 字符；"
        "「…（已截断）」之后的内容不会进入首步提示，完整内容见经验库卡片。"
    )
    assert "整条丢弃" not in res.notice


def test_fifth_candidate_is_outside_top4_window_and_not_counted_as_dropped():
    cards = _over_budget_4_cards()
    extra = _card(
        id="exp_20261222T170800_8e5f6a",
        kind="success_playbook",
        confidence=0.55,
        playbook=["额外候选摘要（第 5 条，不应进入候选窗口）"],
    )
    hits = _hits_for_over_budget_4(cards + [extra])

    res = build_inject_block(hits, ExperienceConfig())

    # Candidate window is capped at Top 4 by score: the 5th card is never
    # considered, so it cannot be injected nor counted in dropped_ids.
    assert res.candidates == 4
    assert res.injected == 3
    assert res.dropped_count == 1
    assert res.dropped_ids == ("exp_20261222T170800_7d4e5f",)
    assert "额外候选摘要" not in res.text
    assert "exp_20261222T170800_8e5f6a" not in res.dropped_ids


def test_min_partial_chars_budget_drops_cards_from_third_when_trim_too_short():
    hits = _hits_for_over_budget_4(_over_budget_4_cards())
    res = build_inject_block(hits, ExperienceConfig(min_partial_chars=150))

    # After two full lines only 137 summary characters fit on line 3 (< 150),
    # so the 3rd card and everything after it are dropped whole.
    assert res.candidates == 4
    assert res.injected == 2
    assert res.chars == 437
    assert res.raw_chars == 825
    assert res.trimmed_card is None
    assert res.trimmed_chars == 0
    assert res.dropped_count == 2
    assert res.dropped_from == 3
    assert res.dropped_ids == (
        "exp_20261222T170800_6c3d4e",
        "exp_20261222T170800_7d4e5f",
    )
    assert [len(line) for line in res.lines] == [21, 190, 186, 37]
    assert res.meta == "已注入 2 条 · 丢弃 2 条 · 437 / 600 字符 · 已截断（原文 825 字符）"
    assert res.notice == (
        "⚠ 已触发 600 字符预算截断：第 3 条起 2 条低分卡片整条丢弃、未注入。"
        "候选原文 825 字符 → 注入 2 条 437 字符；"
        "「…（已截断）」之后的内容与整条丢弃的卡片不会进入首步提示，完整内容见经验库卡片。"
    )
    assert "环境备注" not in res.text
    assert "用户偏好" not in res.text


def test_max_candidates_config_narrows_the_window():
    hits = _hits_for_over_budget_4(_over_budget_4_cards())
    res = build_inject_block(hits, ExperienceConfig(max_candidates=3))

    assert res.candidates == 3
    assert res.injected == 3
    assert res.chars == 600
    assert res.raw_chars == 635
    assert res.trimmed_card == 3
    assert res.trimmed_chars == 41
    assert res.dropped_count == 0


def test_max_inject_chars_700_keeps_three_full_lines_then_drops_fourth():
    hits = _hits_for_over_budget_4(_over_budget_4_cards())
    res = build_inject_block(hits, ExperienceConfig(max_inject_chars=700))

    assert [len(line) for line in res.lines] == [21, 190, 186, 197, 37]
    assert res.chars == 635
    assert res.raw_chars == 825
    assert res.trimmed_card is None
    assert res.trimmed_chars == 0
    assert res.dropped_count == 1
    assert res.dropped_from == 4
    assert res.meta == "已注入 3 条 · 丢弃 1 条 · 635 / 700 字符 · 已截断（原文 825 字符）"
    assert res.notice == (
        "⚠ 已触发 700 字符预算截断：第 4 条低分卡片（用户偏好 · 置信 0.64）整条丢弃、未注入。"
        "候选原文 825 字符 → 注入 3 条 635 字符；"
        "「…（已截断）」之后的内容与整条丢弃的卡片不会进入首步提示，完整内容见经验库卡片。"
    )


def test_inject_min_confidence_filters_cards_before_window():
    hits = _hits_for_over_budget_4(_over_budget_4_cards())
    res = build_inject_block(hits, ExperienceConfig(inject_min_confidence=0.70))

    assert res.candidates == 2
    assert res.injected == 2
    assert res.chars == 437
    assert res.raw_chars == 437
    assert res.truncated is False
    assert res.dropped_count == 0
    assert res.lines[0] == INJECT_HEADER
    assert res.meta == "已注入 2 条 · 437 / 600 字符"
    assert res.notice == ""


def test_low_confidence_card_gets_marker_and_is_placed_after_high_confidence():
    low = _card(
        id="exp_20261222T180000_aaaaaa",
        kind="env_note",
        confidence=0.58,
        playbook=["低置信卡片摘要"],
    )
    high = _card(
        id="exp_20261222T180000_bbbbbb",
        kind="success_playbook",
        confidence=0.80,
        playbook=["高置信卡片摘要"],
    )
    res = build_inject_block([low, high], ExperienceConfig())

    assert res.injected == 2
    assert res.truncated is False
    # High-confidence card comes first, even though it was passed second.
    assert res.lines[1].startswith("- [成功×1 · 置信 0.80] 高置信卡片摘要")
    assert res.lines[2].startswith("- [环境备注 · 置信 0.58] 低置信卡片摘要（低置信）")
    assert res.lines[2].endswith("（低置信）")
    assert res.meta == "已注入 2 条 · " + f"{res.chars}" + " / 600 字符"


def test_below_inject_min_confidence_is_not_injected():
    card = _card(
        id="exp_20261222T180000_cccccc",
        kind="preference",
        confidence=0.49,
        playbook=["低于注入阈值的卡片"],
    )
    res = build_inject_block([card], ExperienceConfig())

    assert res.candidates == 0
    assert res.injected == 0
    assert res.text == ""
    assert res.meta == "无命中 · 不注入"
    assert res.notice == ""


def test_empty_candidates_produce_no_placeholder_text():
    res = build_inject_block([], ExperienceConfig())

    assert res.text == ""
    assert res.lines == ()
    assert res.chars == 0
    assert res.injected == 0
    assert res.candidates == 0
    assert res.truncated is False
    assert res.trimmed_card is None
    assert res.dropped_count == 0
    assert res.dropped_from is None
    assert res.dropped_ids == ()
    assert res.meta == "无命中 · 不注入"
    assert res.notice == ""
    assert res.to_dict()["dropped_count"] == 0


def test_inactive_cards_are_ignored_and_kept_items_report_truncation():
    active_cards = _over_budget_4_cards()
    retired = _card(
        id="exp_retired",
        kind="success_playbook",
        status="retired",
        confidence=0.99,
        playbook=["已退役卡片内容"],
    )
    res = build_inject_block([retired, *active_cards], ExperienceConfig())

    assert res.candidates == 4
    assert [it.card_id for it in res.items] == [c.id for c in active_cards[:3]]
    assert [it.truncated for it in res.items] == [False, False, True]
    assert res.items[-1].summary == res.lines[3].removeprefix("- [环境备注 · 置信 0.69] ").removesuffix(TRUNCATION_MARKER)
    assert "已退役卡片内容" not in res.text


def test_tiny_budget_drops_all_candidates_with_honest_accounting():
    cards = _over_budget_4_cards()[:2]
    res = build_inject_block(cards, ExperienceConfig(max_inject_chars=80))

    assert res.text == ""
    assert res.lines == ()
    assert res.chars == 0
    assert res.injected == 0
    assert res.candidates == 2
    assert res.dropped_count == 2
    assert res.dropped_from == 1
    assert res.dropped_ids == (cards[0].id, cards[1].id)
    assert res.truncated is True
    assert res.raw_chars == 437
    assert res.meta == "已注入 0 条 · 丢弃 2 条 · 0 / 80 字符 · 已截断（原文 437 字符）"
    assert res.notice.startswith(
        "⚠ 已触发 80 字符预算截断：第 1 条起 2 条低分卡片整条丢弃、未注入。"
        "候选原文 437 字符 → 注入 0 条 0 字符；"
    )


def test_trimmed_summary_after_punctuation_strip_still_respects_min_partial_chars():
    first = _card(id="exp_first_trim", kind="preference", playbook=["短"], confidence=0.80)
    noisy = _card(id="exp_noisy_trim", kind="env_note", playbook=["abc" + "，" * 60], confidence=0.70)
    prefix1 = card_prefix(first)
    line1 = prefix1 + card_summary(first, max_card_chars=180, low_confidence_marker=True)
    prefix2 = card_prefix(noisy)
    # Engineer the exact budget so line 2's summary budget is 16 chars (== min_partial_chars),
    # but stripping trailing punctuation would collapse it to "abc" (3 chars < 16).
    min_partial = 16
    limit = (
        min_partial
        + len(prefix2)
        + len(TRUNCATION_MARKER)
        + len(INJECT_HEADER)
        + len(INJECT_FOOTER)
        + 2
        + len(line1)
        + 1
    )
    res = build_inject_block(
        [first, noisy],
        ExperienceConfig(max_inject_chars=limit, min_partial_chars=min_partial),
    )
    assert res.injected == 1
    assert res.dropped_count == 1 and res.dropped_from == 2
    assert res.dropped_ids == ("exp_noisy_trim",)
    assert res.trimmed_card is None and res.trimmed_chars == 0
    assert "abc" not in res.text and TRUNCATION_MARKER not in res.text
    assert res.meta == f"已注入 1 条 · 丢弃 1 条 · {res.chars} / {limit} 字符 · 已截断（原文 {res.raw_chars} 字符）"


def test_card_summary_rendering_rules():
    success = _card(
        id="exp_s",
        kind="success_playbook",
        playbook=["要点一", "要点二", "要点三"],
        do_not=["不要用 Spotlight"],
        confidence=0.82,
    )
    assert card_summary(success, max_card_chars=180) == "要点一；要点二；不要用 Spotlight"

    failure = _card(
        id="exp_f",
        kind="failure_lesson",
        failure_lesson="表格线会吃小数点",
        do_not=["不要按 cmd+f"],
        confidence=0.74,
    )
    assert card_summary(failure, max_card_chars=180) == "表格线会吃小数点；不要按 cmd+f"

    alias = _card(
        id="exp_a",
        kind="asr_alias",
        goal="打开{app}",
        aliases=["打开计算机应用", "打开计算机"],
        confidence=0.70,
    )
    assert card_summary(alias, max_card_chars=180) == "「打开计算机应用」≈「打开{app}」"

    env = _card(id="exp_e", kind="env_note", playbook=["放大镜不在 AX 树里"], confidence=0.69)
    assert card_summary(env, max_card_chars=180) == "放大镜不在 AX 树里"

    pref = _card(id="exp_p", kind="preference", playbook=["先出清单再动手"], confidence=0.64)
    assert card_summary(pref, max_card_chars=180) == "先出清单再动手"

    # max_card_chars caps each card summary (with ellipsis, never mid-escape).
    long_text = "很长的摘要" * 40
    capped = _card(id="exp_l", kind="env_note", playbook=[long_text], confidence=0.80)
    summary = card_summary(capped, max_card_chars=50)
    assert len(summary) == 50
    assert summary.endswith("…")

    # Low confidence (< 0.6) gets the marker at the end of the line.
    low = _card(id="exp_low", kind="env_note", playbook=["摘"], confidence=0.55)
    assert card_summary(low, max_card_chars=180) == "摘（低置信）"

    # Prefix format mirrors the spec template.
    assert card_prefix(success) == "- [成功×1 · 置信 0.82] "
    assert card_prefix(failure) == "- [失败×1 · 置信 0.74] "
    assert card_prefix(alias) == "- [别名 · 置信 0.70] "
    assert card_prefix(env) == "- [环境备注 · 置信 0.69] "
    assert card_prefix(pref) == "- [用户偏好 · 置信 0.64] "
