#!/bin/bash
# =============================================================================
# serve_local_vlm.sh — 本地视觉大模型（MLX）服务，为 MiniSkydive 提供
#                        OpenAI 兼容的 /v1/chat/completions 端点。
#
# 用法：
#   ./scripts/serve_local_vlm.sh download      # 只下载权重（可断点续传）
#   ./scripts/serve_local_vlm.sh serve         # 启动服务（默认行为）
#   ./scripts/serve_local_vlm.sh doctor        # 自检：环境/权重/端点/模型可用性
#   ./scripts/serve_local_vlm.sh stop          # 停止后台服务
#
# 常用选项：
#   --model REPO     切换模型（默认 mlx-community/Qwen3-VL-8B-Instruct-4bit）
#   --port PORT      监听端口（默认 8000，与 config.toml 的 base_url 对齐）
#   --host HOST      监听地址（默认 127.0.0.1，仅本机可访问）
#   --max-tokens N   单次生成上限（默认 4096）
#
# 说明：
#   * 模型权重放在 ~/Library/Application Support/Skydive-Agent/models/hf
#   * 默认走 hf-mirror.com 镜像（国内网络可用）；HF_ENDPOINT 可覆盖
#   * 服务端为 MLX 原生（Apple Silicon / Metal），无需 API Key
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# ---- 默认配置（可用环境变量覆盖） -------------------------------------------
MODEL="${MODEL:-mlx-community/Qwen3-VL-8B-Instruct-4bit}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
MAX_TOKENS="${MAX_TOKENS:-4096}"
API_KEY="${API_KEY:-}"   # 留空 = 免鉴权（服务只监听 127.0.0.1，仅本机可达）
# 下载源: auto(优先 ModelScope) | modelscope | hf
SOURCE="${SOURCE:-auto}"

SUPPORT_DIR="$HOME/Library/Application Support/Skydive-Agent"
VENV_DIR="$SUPPORT_DIR/venvs/mlx-vlm"
VENV_PY="$VENV_DIR/bin/python"
# 权重落在独立目录（不塞进 HF 缓存），便于断点续传与直接本地加载
MODEL_DIR="$SUPPORT_DIR/models/${MODEL//\//__}"
HF_HOME_DIR="$SUPPORT_DIR/models/hf"
LOG_DIR="$HOME/Library/Logs/Skydive-Agent"
LOG_FILE="$LOG_DIR/local-vlm.log"
PID_FILE="$LOG_DIR/local-vlm.pid"

export HF_HOME="$HF_HOME_DIR"
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
# 权重与 tokenizer 已完整落到本地，禁止再联网补拉（否则会卡在 Python TLS 握手上）
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
# 本地服务不要被系统代理（ClashX/Surge 等）劫持
export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost,::1}"
export no_proxy="$NO_PROXY"

# ---- 彩色输出 ---------------------------------------------------------------
if [ -t 1 ] && [ "${NO_COLOR:-}" = "" ]; then
  C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YEL=$'\033[33m'
  C_BLU=$'\033[34m'; C_DIM=$'\033[2m';  C_RST=$'\033[0m'
else
  C_RED=""; C_GRN=""; C_YEL=""; C_BLU=""; C_DIM=""; C_RST=""
fi
info()  { printf "%s[信息]%s %s\n" "$C_BLU" "$C_RST" "$*"; }
ok()    { printf "%s[成功]%s %s\n" "$C_GRN" "$C_RST" "$*"; }
warn()  { printf "%s[警告]%s %s\n" "$C_YEL" "$C_RST" "$*" >&2; }
err()   { printf "%s[错误]%s %s\n" "$C_RED" "$C_RST" "$*" >&2; }
hint()  { printf "%s        ↳ %s%s\n" "$C_DIM" "$*" "$C_RST" >&2; }

# ---- 参数解析 ---------------------------------------------------------------
ACTION="serve"
while [ $# -gt 0 ]; do
  case "$1" in
    serve|download|doctor|stop) ACTION="$1"; shift ;;
    --model) MODEL="$2"; shift 2 ;;
    --port)  PORT="$2";  shift 2 ;;
    --host)  HOST="$2";  shift 2 ;;
    --max-tokens) MAX_TOKENS="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) err "未知参数: $1"; hint "用 --help 查看用法"; exit 2 ;;
  esac
done

ensure_venv() {
  if [ ! -x "$VENV_PY" ]; then
    err "找不到 MLX 运行环境: $VENV_PY"
    hint "请先执行: ./scripts/serve_local_vlm.sh doctor  # 会提示安装步骤"
    hint "或手动安装: uv venv --python 3.12 '$VENV_DIR' && uv pip install --python '$VENV_PY' mlx-vlm"
    exit 1
  fi
}

have_model() {
  # 只有下载器确认全部文件下载且 SHA-256 校验通过后才会写 .complete 标记
  [ -f "$MODEL_DIR/.complete" ] && [ -f "$MODEL_DIR/config.json" ]
}

cmd_download() {
  ensure_venv
  mkdir -p "$SUPPORT_DIR/models" "$LOG_DIR"
  info "模型仓库: $MODEL"
  info "下载源  : $HF_ENDPOINT  (国内可用；可用 HF_ENDPOINT 覆盖)"
  info "保存目录: $MODEL_DIR"
  echo
  if have_model; then
    ok "权重已存在，跳过下载"
    du -sh "$MODEL_DIR" 2>/dev/null | awk '{print "      "$1}'
    return 0
  fi
  "$VENV_PY" "$ROOT/scripts/download_hf_model.py" \
    --repo "$MODEL" --dest "$MODEL_DIR" --base "$HF_ENDPOINT" \
    --source "${SOURCE:-auto}" --workers "${WORKERS:-8}" \
    || {
      err "下载未完成"
      hint "网络恢复后重跑本命令即可续传（分块级断点续传，不会重下已完成部分）"
      hint "换源重试: SOURCE=modelscope $0 download   或   HF_ENDPOINT=https://huggingface.co $0 download"
      exit 1
    }
  ok "下载完成: $MODEL_DIR"
}

cmd_serve() {
  ensure_venv
  mkdir -p "$LOG_DIR"

  # 已有实例在跑就直接复用
  if curl -sS --max-time 2 "http://${HOST}:${PORT}/v1/models" >/dev/null 2>&1; then
    ok "本地模型服务已在 http://${HOST}:${PORT} 运行中"
    return 0
  fi

  if ! have_model; then
    warn "未发现模型权重，正在下载 $MODEL （首次约需数分钟~数十分钟）"
    SKYDIVE_TARGET_MODEL="$MODEL" cmd_download
  fi

  info "启动 MLX 视觉模型服务"
  info "  模型    : $MODEL"
  info "  权重    : $MODEL_DIR"
  info "  地址    : http://${HOST}:${PORT}/v1"
  info "  日志    : $LOG_FILE"
  echo

  (
    cd "$ROOT"
    # 注意: bash 3.2 下空数组展开会触发 set -u，这里用显式分支避免
    if [ -n "$API_KEY" ]; then
      nohup "$VENV_PY" -m mlx_vlm.server \
        --model "$MODEL_DIR" --host "$HOST" --port "$PORT" \
        --max-tokens "$MAX_TOKENS" --api-key "$API_KEY" \
        >"$LOG_FILE" 2>&1 </dev/null &
    else
      nohup "$VENV_PY" -m mlx_vlm.server \
        --model "$MODEL_DIR" --host "$HOST" --port "$PORT" \
        --max-tokens "$MAX_TOKENS" \
        >"$LOG_FILE" 2>&1 </dev/null &
    fi
    echo $! > "$PID_FILE"
  )

  info "等待模型加载完成（首次加载需要把权重读进内存）..."
  for i in $(seq 1 240); do
    if curl -sS --max-time 2 "http://${HOST}:${PORT}/v1/models" >/dev/null 2>&1; then
      ok "服务就绪: http://${HOST}:${PORT}/v1"
      info "在 MiniSkydive 中填写: Base URL = http://${HOST}:${PORT}/v1   Model = $MODEL"
      return 0
    fi
    if ! kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null; then
      err "服务进程已退出，最后 20 行日志："
      tail -n 20 "$LOG_FILE" >&2 || true
      hint "常见原因：内存不足（换更小的量化模型）或权重损坏（重新 download）"
      exit 1
    fi
    sleep 1
  done
  err "等待超时（240s），最后 20 行日志："
  tail -n 20 "$LOG_FILE" >&2 || true
  exit 1
}

cmd_stop() {
  if [ -f "$PID_FILE" ]; then
    local pid; pid="$(cat "$PID_FILE")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      ok "已停止本地模型服务 (pid $pid)"
    else
      info "服务进程不在运行"
    fi
    rm -f "$PID_FILE"
  else
    pkill -f "mlx_vlm.server" 2>/dev/null && ok "已停止 mlx_vlm.server" || info "未发现运行中的服务"
  fi
}

cmd_doctor() {
  echo "── 环境 ──────────────────────────────────────────────"
  printf "  机器架构     : %s\n" "$(uname -m)"
  printf "  Python 环境  : %s\n" "$VENV_PY"
  if [ -x "$VENV_PY" ]; then
    printf "  mlx-vlm 版本 : %s\n" "$("$VENV_PY" -c 'import mlx_vlm,sys;print(getattr(mlx_vlm,"__version__","unknown"))' 2>/dev/null || echo "未安装")"
    printf "  MLX 可用     : %s\n" "$("$VENV_PY" -c 'import mlx.core as mx;print(mx.default_device())' 2>/dev/null || echo "否")"
  else
    printf "  状态         : %s缺失（执行 doctor 的安装提示）%s\n" "$C_YEL" "$C_RST"
  fi

  echo
  echo "── 模型 ──────────────────────────────────────────────"
  printf "  目标模型     : %s\n" "$MODEL"
  printf "  权重目录     : %s\n" "$MODEL_DIR"
  printf "  下载镜像     : %s\n" "$HF_ENDPOINT"
  if have_model; then
    ok "权重已就绪"
    du -sh "$MODEL_DIR" 2>/dev/null | awk '{print "      "$1}'
  else
    warn "权重未下载 -> 运行: $0 download"
  fi

  echo
  echo "── 端点 ──────────────────────────────────────────────"
  if curl -sS --max-time 2 "http://${HOST}:${PORT}/v1/models" >/dev/null 2>&1; then
    ok "服务运行中: http://${HOST}:${PORT}/v1"
    curl -sS --max-time 3 "http://${HOST}:${PORT}/v1/models" 2>/dev/null | head -c 400; echo
  else
    warn "服务未运行 -> 运行: $0 serve"
  fi

  echo
  echo "── MiniSkydive 配置对齐 ──────────────────────────────"
  printf "  应填写 Base URL : http://${HOST}:${PORT}/v1\n"
  printf "  应填写 Model    : %s\n" "$MODEL"
  printf "  API Token       : 任意非空字符串（本地服务不校验）\n"
}

case "$ACTION" in
  serve)    cmd_serve ;;
  download) cmd_download ;;
  doctor)   cmd_doctor ;;
  stop)     cmd_stop ;;
  *)        err "未知动作: $ACTION"; exit 2 ;;
esac
