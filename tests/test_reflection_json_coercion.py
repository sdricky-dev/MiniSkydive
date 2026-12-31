"""反思 JSON 解析的容错测试。

覆盖实际部署中常见的模型输出偏差：
  * next_action_plan 写成 JSON 数组 / 对象，而不是字符串
  * task_completed / should_continue 写成 "true"/"false" 字符串
这些偏差此前会让整轮反思结论被丢弃（"invalid reflection JSON"）。
"""
from __future__ import annotations

import pytest

from skydive_agent.agent.reflector import parse_reflection_json


def test_plain_json_object_still_parses():
    d = parse_reflection_json(
        '{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
    )
    assert d.task_completed is True
    assert d.should_continue is False
    assert d.next_action_plan == ""


def test_next_action_plan_as_list_is_joined():
    d = parse_reflection_json(
        '{"task_completed": false, "should_continue": true, '
        '"next_action_plan": ["解锁屏幕", "打开计算器"]}'
    )
    assert d.should_continue is True
    assert "解锁屏幕" in d.next_action_plan
    assert "打开计算器" in d.next_action_plan
    # 合并上游后采用上游的换行拼接（不再加 "1. " 序号前缀）。
    assert d.next_action_plan == "解锁屏幕\n打开计算器"


def test_next_action_plan_as_dict_is_flattened():
    d = parse_reflection_json(
        '{"task_completed": false, "should_continue": true, '
        '"next_action_plan": {"step1": "点击图标", "step2": "确认"}}'
    )
    assert "点击图标" in d.next_action_plan
    assert "确认" in d.next_action_plan


def test_boolean_strings_are_coerced():
    d = parse_reflection_json(
        '{"task_completed": "true", "should_continue": "false", "next_action_plan": ""}'
    )
    assert d.task_completed is True
    assert d.should_continue is False


def test_missing_plan_becomes_empty_string():
    d = parse_reflection_json('{"task_completed": true, "should_continue": false}')
    assert d.next_action_plan == ""


def test_alias_keys_still_supported():
    d = parse_reflection_json(
        '{"task_completed": false, "need_continue": true, "next_step": "等待两秒后重试"}'
    )
    assert d.should_continue is True
    assert d.next_action_plan == "等待两秒后重试"


def test_fenced_json_block_is_accepted():
    d = parse_reflection_json(
        '```json\n{"task_completed": true, "should_continue": false, "next_action_plan": ""}\n```'
    )
    assert d.task_completed is True


def test_non_json_still_raises():
    with pytest.raises(Exception):
        parse_reflection_json("任务已完成，没有更多动作。")
