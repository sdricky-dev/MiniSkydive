#!/bin/bash
# =============================================================================
# start_all.sh — MiniSkydive 一键启动/停止/自检
#
#   ./scripts/start_all.sh            # 启动：模型服务 → brain → 桌面 App
#   ./scripts/start_all.sh status     # 查看各组件状态
#   ./scripts/start_all.sh stop       # 停止全部
#   ./scripts/start_all.sh doctor     # 深度自检（含端到端连通性）
#
# 组件与端口：
#   本地视觉模型(MLX)  127.0.0.1:8000   权重在本地，离线运行，无需 API Key
#   Brain(推理服务)    127.0.0.1:8790   语音/视觉/动作执行核心
#   桌面 App           菜单栏悬浮条      连接 brain 的 WebSocket
#   浏览器控制台       http://127.0.0.1:8790/console
# =============================================================================
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT_LLM="${PORT_LLM:-8000}"
PORT_BRAIN="${PORT_BRAIN:-8790}"
LOG_DIR="$HOME/Library/Logs/Skydive-Agent"
BRAIN_LOG="$LOG_DIR/brain.log"

if [ -t 1 ] && [ "${NO_COLOR:-}" = "" ]; then
  C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YEL=$'\033[33m'
  C_BLU=$'\033[34m'; C_DIM=$'\033[2m'; C_RST=$'\033[0m'
else
  C_RED=""; C_GRN=""; C_YEL=""; C_BLU=""; C_DIM=""; C_RST=""
fi
info() { printf "%s[信息]%s %s\n" "$C_BLU" "$C_RST" "$*"; }
ok()   { printf "%s[成功]%s %s\n" "$C_GRN" "$C_RST" "$*"; }
warn() { printf "%s[警告]%s %s\n" "$C_YEL" "$C_RST" "$*" >&2; }
err()  { printf "%s[错误]%s %s\n" "$C_RED" "$C_RST" "$*" >&2; }
hint() { printf "%s        ↳ %s%s\n" "$C_DIM" "$*" "$C_RST" >&2; }

port_up() { nc -z 127.0.0.1 "$1" >/dev/null 2>&1; }

# ---------------------------------------------------------------- 启动模型服务
# 主模型端点由配置决定：
#   * 指向本脚本自带的 MLX 服务 (127.0.0.1:8000) → 由 serve_local_vlm.sh 拉起
#   * 指向其它本地服务 (如 oMLX 127.0.0.1:8007) → 只做连通性探测，不擅自启动
configured_llm_url() {
  local url=""
  if [ -f "$ROOT/.env.local" ]; then
    url="$(grep -E '^SKYDIVE_API_BASE_URL=' "$ROOT/.env.local" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
  fi
  if [ -z "$url" ] && [ -f "$ROOT/config.toml" ]; then
    url="$(grep -E '^base_url = ' "$ROOT/config.toml" | head -1 | cut -d'"' -f2)"
  fi
  echo "${url:-http://127.0.0.1:8000/v1}"
}

start_llm() {
  local url; url="$(configured_llm_url)"
  local port; port="$(echo "$url" | sed -E 's#.*:([0-9]+).*#\1#')"
  if [ "$port" = "8000" ]; then
    if port_up "$PORT_LLM"; then
      ok "视觉模型服务已在 127.0.0.1:$PORT_LLM 运行中"
      return 0
    fi
    info "启动本地视觉模型服务（首次加载权重约需 30~60 秒）..."
    "$ROOT/scripts/serve_local_vlm.sh" serve
    return $?
  fi
  # 外部本地服务（如 oMLX）：只探测
  if curl -sS --max-time 5 -o /dev/null "$url/models" 2>/dev/null; then
    ok "主模型端点可达: $url"
    return 0
  fi
  warn "主模型端点不可达: $url"
  hint "该端点由外部服务提供，请先启动它（例如 oMLX）后重试"
  hint "若想改回本机 MLX 模型：把 .env.local 的 SKYDIVE_API_BASE_URL 改为 http://127.0.0.1:8000/v1"
  return 1
}

# ---------------------------------------------------------------- 启动 brain
start_brain() {
  if port_up "$PORT_BRAIN"; then
    ok "Brain 已在 127.0.0.1:$PORT_BRAIN 运行中"
    return 0
  fi
  if [ ! -x "$ROOT/.venv/bin/skydive-agent" ]; then
    err "Python 环境缺失，请先执行: ./install.sh"
    return 1
  fi
  mkdir -p "$LOG_DIR"
  info "启动 Brain ..."
  (
    cd "$ROOT"
    nohup "$ROOT/.venv/bin/skydive-agent" serve \
      --config "${SKYDIVE_CONFIG_FILE:-$ROOT/config.toml}" \
      --host 127.0.0.1 --port "$PORT_BRAIN" \
      >"$BRAIN_LOG" 2>&1 </dev/null &
  )
  for _ in $(seq 1 40); do
    port_up "$PORT_BRAIN" && { ok "Brain 已就绪 (ws://127.0.0.1:$PORT_BRAIN/v1/session)"; return 0; }
    sleep 0.5
  done
  err "Brain 启动失败，日志末尾："
  tail -n 15 "$BRAIN_LOG" >&2
  return 1
}

# ---------------------------------------------------------------- 启动 App
start_app() {
  local APP="$ROOT/app/build/MiniSkydive.app"
  if [ ! -d "$APP" ]; then
    info "未找到 App，正在编译 ..."
    "$ROOT/app/scripts/bundle.sh" >/dev/null 2>&1 || { err "App 编译失败"; return 1; }
  fi
  pkill -x MiniSkydive 2>/dev/null || true
  sleep 0.5
  open "$APP"
  # 菜单栏 App 冷启动（LaunchServices + 权限检查）可能要十几秒才出现，这里轮询等待
  for _ in $(seq 1 30); do
    # 用 pgrep 而非 "ps aux | grep -q"：后者在 set -o pipefail 下会因
    # grep 提前退出触发 SIGPIPE(141)，导致明明有进程却判定为"未启动"
    if pgrep -f "MiniSkydive.app/Contents/MacOS" >/dev/null 2>&1; then
      ok "MiniSkydive.app 已启动"
      return 0
    fi
    sleep 1
  done
  warn "30 秒内未检测到 App 进程"
  hint "若系统拦截了首次运行，请在「系统设置 → 隐私与安全性」点「仍要打开」后重试"
  hint "也可手动运行: open '$APP'"
  return 1
}

# ---------------------------------------------------------------- 状态
show_status() {
  local url; url="$(configured_llm_url)"
  echo "── 组件状态 ──────────────────────────────────────"
  local probe
  probe="$(curl -sS --max-time 5 -o /dev/null -w "%{http_code}" "$url/models" 2>/dev/null)"
  case "$probe" in
    2*|3*) printf "  %-16s %s可达%s    %s\n" "主模型端点" "$C_GRN" "$C_RST" "$url" ;;
    401|403) printf "  %-16s %s可达(需鉴权)%s %s\n" "主模型端点" "$C_YEL" "$C_RST" "$url" ;;
    *)   printf "  %-16s %s不可达%s  %s\n" "主模型端点" "$C_RED" "$C_RST" "$url" ;;
  esac
  if port_up "$PORT_LLM"; then
    printf "  %-16s %s运行中%s  http://127.0.0.1:%s/v1（本机 MLX，当前未用作主模型）\n" "本机 MLX 服务" "$C_GRN" "$C_RST" "$PORT_LLM"
  fi
  if port_up "$PORT_BRAIN"; then
    printf "  %-16s %s运行中%s  http://127.0.0.1:%s\n" "Brain" "$C_GRN" "$C_RST" "$PORT_BRAIN"
  else
    printf "  %-16s %s未启动%s\n" "Brain" "$C_RED" "$C_RST"
  fi
  if pgrep -f "MiniSkydive.app/Contents/MacOS" >/dev/null 2>&1; then
    printf "  %-16s %s运行中%s\n" "桌面 App" "$C_GRN" "$C_RST"
  else
    printf "  %-16s %s未启动%s\n" "桌面 App" "$C_RED" "$C_RST"
  fi
  echo "  控制台           http://127.0.0.1:$PORT_BRAIN/console"
}

# ---------------------------------------------------------------- doctor
do_doctor() {
  show_status
  echo
  echo "── 连通性 ────────────────────────────────────────"
  local url; url="$(configured_llm_url)"
  local tok=""
  if [ -f "$ROOT/.env.local" ]; then
    tok="$(grep -E '^SKYDIVE_API_TOKEN=' "$ROOT/.env.local" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
  fi
  local m
  if [ -n "$tok" ]; then
    m="$(curl -sS --max-time 8 -H "Authorization: Bearer $tok" "$url/models" 2>/dev/null | head -c 200)"
  else
    m="$(curl -sS --max-time 8 "$url/models" 2>/dev/null | head -c 200)"
  fi
  case "$m" in
    *"API key required"*|*"Invalid API key"*)
      printf "  LLM 端点: %s可达但鉴权失败%s (%s)\n" "$C_YEL" "$C_RST" "$url"
      hint "检查 .env.local 里的 SKYDIVE_API_TOKEN 是否与服务端一致" ;;
    "")
      printf "  LLM 端点: %s不可达%s (%s)\n" "$C_RED" "$C_RST" "$url" ;;
    *)
      printf "  LLM 端点: %s\n" "$m" ;;
  esac
  if port_up "$PORT_BRAIN"; then
    h="$(curl -sS --max-time 5 "http://127.0.0.1:$PORT_BRAIN/health" 2>/dev/null \
         | python3 -c 'import sys,json;d=json.load(sys.stdin);print("state=%s asr=%s model=%s" % (d.get("state"), d.get("asr_mode"), str(d.get("model"))[-40:]))' 2>/dev/null)"
    printf "  Brain 健康: %s\n" "${h:-可访问}"
  else
    printf "  Brain 健康: %s不可达%s\n" "$C_RED" "$C_RST"
  fi
  echo
  echo "── 权限与配置 ────────────────────────────────────"
  if [ -x "$ROOT/.venv/bin/python" ]; then
    "$ROOT/.venv/bin/python" - <<'PY' 2>&1 | sed 's/^/  /'
from skydive_agent.actions.executor import check_macos_permissions
from skydive_agent.audio.vad import make_vad
from skydive_agent.config import load_config
cfg = load_config("config.toml")
p = check_macos_permissions()
print(f"VAD 后端 : {make_vad(cfg.vad).backend_name}")
print(f"屏幕录制 : {'有' if p.get('screen_recording') else '无'}   辅助功能: {'有' if p.get('accessibility') else '无'}")
print(f"LLM      : {cfg.llm.base_url}  model={cfg.llm.model[-42:]}  dialect={cfg.llm.dialect}")
print(f"ASR      : {cfg.asr.mode} ({cfg.asr.model})")
PY
  fi
  echo
  echo "── 提醒 ──────────────────────────────────────────"
  echo "  · 屏幕必须已解锁，否则视觉捕获是黑帧"
  echo "  · App 需单独授予麦克风/屏幕录制权限（brain 走终端进程权限，两者独立）"
  echo "  · 7×24 监听请关闭显示器自动休眠，或使用 caffeinate -dimsu"
}

# ---------------------------------------------------------------- 停止
stop_all() {
  pkill -x MiniSkydive 2>/dev/null || true
  pkill -f "skydive_agent\.cli serve|skydive-agent serve" 2>/dev/null || true
  "$ROOT/scripts/serve_local_vlm.sh" stop >/dev/null 2>&1 || true
  ok "已停止 MiniSkydive.app、Brain 与本地模型服务"
}

# ---------------------------------------------------------------- 开机自启
LAUNCHD_LABEL="com.miniskydive.local-vlm"
LAUNCHD_PLIST="$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"

launchd_install() {
  mkdir -p "$HOME/Library/LaunchAgents"
  local py="$HOME/Library/Application Support/Skydive-Agent/venvs/mlx-vlm/bin/python"
  local mdir="$HOME/Library/Application Support/Skydive-Agent/models/mlx-community__Qwen3-VL-8B-Instruct-4bit"
  if [ ! -x "$py" ]; then
    err "找不到 MLX 运行环境: $py"
    hint "先执行: ./scripts/serve_local_vlm.sh download"
    return 1
  fi
  cat > "$LAUNCHD_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LAUNCHD_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$py</string>
    <string>-m</string>
    <string>mlx_vlm.server</string>
    <string>--model</string><string>$mdir</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>$PORT_LLM</string>
    <string>--max-tokens</string><string>4096</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HF_HUB_OFFLINE</key><string>1</string>
    <key>HF_HOME</key><string>$HOME/Library/Application Support/Skydive-Agent/models/hf</string>
    <key>NO_PROXY</key><string>127.0.0.1,localhost,::1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG_DIR/local-vlm.launchd.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/local-vlm.launchd.err.log</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$(id -u)/$LAUNCHD_LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$LAUNCHD_PLIST" 2>/dev/null \
    || launchctl load "$LAUNCHD_PLIST" 2>/dev/null || true
  ok "已安装开机自启: $LAUNCHD_PLIST"
  hint "查看状态: launchctl list | grep $LAUNCHD_LABEL"
  hint "卸载自启: $0 launchd-uninstall"
}

launchd_uninstall() {
  launchctl bootout "gui/$(id -u)/$LAUNCHD_LABEL" 2>/dev/null || true
  rm -f "$LAUNCHD_PLIST"
  ok "已移除开机自启"
}

case "${1:-start}" in
  start)   start_llm && start_brain && start_app && echo && show_status ;;
  status)  show_status ;;
  doctor)  do_doctor ;;
  stop)    stop_all ;;
  launchd-install)   launchd_install ;;
  launchd-uninstall) launchd_uninstall ;;
  *) echo "用法: $0 [start|status|doctor|stop|launchd-install|launchd-uninstall]"; exit 2 ;;
esac
