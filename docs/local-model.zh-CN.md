# 本地模型部署指南（macOS / Apple Silicon）

本文档说明如何在本机（无需任何云端 API Key）提供 **OpenAI 兼容的视觉大模型端点**，
供 MiniSkydive 使用。

> 需要：macOS 14+（Apple Silicon）、Python 3.11+。
> 两种方案任选其一：
> * **方案 A（当前配置）**：主模型走 **oMLX**（`http://127.0.0.1:8007/v1`），模型来自外置盘；
> * **方案 B**：用本项目自带的 **MLX 服务**跑 `mlx-community/Qwen3-VL-8B-Instruct-4bit`（`127.0.0.1:8000`）。

---

## 0. 当前配置速览

| 项 | 值 |
| --- | --- |
| 主模型端点 | `http://127.0.0.1:8007/v1`（oMLX 提供） |
| 主模型 | `Swift-Qwen4-35B-A3B-GSQ-RCO-IQ3_S`（`model_type: vlm`，自带 mmproj 视觉投影器，512K 上下文） |
| 鉴权 | Bearer Token，取自 oMLX 的 `~/.omlx/settings.json` → `auth.api_key` |
| ASR | 内置本地 SenseVoice-Small int8（零 Key） |
| 配置位置 | `.env.local`（gitignored）+ `config.toml`（兜底默认值） |

`.env.local` 关键三项：

```bash
SKYDIVE_API_BASE_URL="http://127.0.0.1:8007/v1"
SKYDIVE_MODEL="Swift-Qwen4-35B-A3B-GSQ-RCO-IQ3_S"
SKYDIVE_API_TOKEN="<oMLX 的 api_key>"
```

> **换模型不用改 MiniSkydive 配置**：oMLX 里换模型后，只要新模型的 `id` 不变就不用动；
> 若 `id` 变了，只需同步改 `.env.local` 的 `SKYDIVE_MODEL`（或在 App 的「API」面板热切换）。

### 0.1 拿到 oMLX 的 API Key

Key 保存在 oMLX 自己的配置里：

```bash
python3 -c "import json,pathlib;print(json.loads((pathlib.Path.home()/'.omlx'/'settings.json').read_text())['auth']['api_key'])"
```

把它填进 `.env.local` 的 `SKYDIVE_API_TOKEN`。也可用 oMLX 的「Reveal API Key」
（管理后台 `/admin`，需要管理员密码）。

### 0.2 确认模型支持视觉

MiniSkydive **必须**用支持图片输入的模型（`model_type: vlm`）。查 oMLX 的模型清单：

```bash
KEY=$(python3 -c "import json,pathlib;print(json.loads((pathlib.Path.home()/'.omlx'/'settings.json').read_text())['auth']['api_key'])")
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:8007/v1/models \
  | python3 -c "import sys,json;[print(m['id'],'|',m.get('model_type'),'|ctx',m.get('max_model_len')) for m in json.load(sys.stdin)['data']]"
```

纯文本模型（没有 `mmproj-*.gguf`）不能当主模型——Agent 会"看不见"屏幕。

### 0.3 启动顺序

oMLX 由它自己的 App 提供；MiniSkydive 这边：

```bash
./scripts/start_all.sh     # 启动 brain + App（主模型端点只做连通性探测，不擅自拉起外部服务）
```

`start_all.sh` 会读 `.env.local` 里的 `SKYDIVE_API_BASE_URL`：
* 端口 8000 → 自动执行 `scripts/serve_local_vlm.sh serve` 拉起本机 MLX 服务；
* 其他端口（如 oMLX 的 8007）→ 只探测连通性，并提示外部服务是否在线。

---

## 1. 方案 A：oMLX 作为主模型

见上文第 0 节。补充说明：

* **上下文更长**：该模型 `max_model_len` 为 524288，但 `config.toml` 里 `[context] max_tokens` 仍保持
  `32768`——35B IQ3_S 权重本身就要几十 GB 内存，窗口开太大容易触发内存压力。
  需要更长记忆时可调大，但请留意 `top -l 1` 里的 `PhysMem`。
* **鉴权**：oMLX 默认开启 API Key 校验。MiniSkydive 会自动带上 `Authorization: Bearer <token>`，
  无需额外设置。
* **GGUF 模型的思考模式**：oMLX 会把 `chat_template_kwargs.enable_thinking` 映射到该 GGUF 的思考块，
  实测反思阶段能看到 `reasoning_tokens`，`response_format={"type":"json_object"}` 也能正常返回 JSON。

---

## 2. 方案 B：本项目自带的 MLX 服务

### 2.1 一键启动

```bash
./scripts/serve_local_vlm.sh doctor    # 自检：环境 / 权重 / 端点 / 配置对齐
./scripts/serve_local_vlm.sh download  # 下载权重（支持断点续传 + SHA-256 校验）
./scripts/serve_local_vlm.sh serve     # 启动本地模型服务（默认 127.0.0.1:8000）
./scripts/serve_local_vlm.sh stop      # 停止服务
```

启动后，把下面三项填进 MiniSkydive（App 菜单栏 → **API** 面板，或 `.env.local`）：

| 配置项 | 值 |
| --- | --- |
| API Base URL | `http://127.0.0.1:8000/v1` |
| Model | **权重目录的绝对路径**（见下方说明），如 `/Users/<你>/Library/Application Support/Skydive-Agent/models/mlx-community__Qwen3-VL-8B-Instruct-4bit` |
| API Token | 任意非空字符串，或留空 |

> **Model 必须写本地路径，不能写仓库名。**
> MLX-VLM 的 `/v1/chat/completions` 会用 `model` 字段去定位权重。
> 写仓库名（如 `mlx-community/Qwen3-VL-8B-Instruct-4bit`）时它会尝试联网拉取，
> 在离线模式下直接返回 `400 Failed to load model`。
> 用 `curl http://127.0.0.1:8000/v1/models` 可以看到服务实际接受的 `id` 值。

权重路径由下载脚本自动维护（`$HOME/Library/Application Support/Skydive-Agent/models/<仓库名>`），
查询当前值：

```bash
./scripts/serve_local_vlm.sh doctor | grep '权重目录'
```

### 2.2 免鉴权与离线

服务脚本默认 **免鉴权**（`API_KEY` 留空）且 **离线加载**（`HF_HUB_OFFLINE=1`）：

* 免鉴权：服务只监听 `127.0.0.1`，仅本机可达；项目自带的健康检查不带鉴权头，
  带鉴权会导致 `start_app.sh` 误报 "LLM endpoint NOT reachable"。
* 离线：权重与 tokenizer 已完整落在本地，禁止再联网补拉。
  否则 mlx-vlm 会去 hf-mirror 补文件，而本机 Python 的 TLS 指纹会被链路拦截，导致启动卡住。

需要鉴权时：`API_KEY=your-token ./scripts/serve_local_vlm.sh serve`。

---

### 2.3 模型选择

| 模型 | 体积 | 特点 |
| --- | --- | --- |
| `mlx-community/Qwen3-VL-8B-Instruct-4bit` | ~5.7 GB | **推荐**：速度快、显存占用低，日常够用（本机实测单图推理 ~0.8s） |
| `mlx-community/Qwen3-VL-30B-A3B-Instruct-4bit` | ~19 GB | MoE（30B 总参 / 3B 激活）：推理更强，64GB 内存可跑 |
| `mlx-community/Qwen3-VL-4B-Instruct-4bit` | ~3 GB | 极低配机器的兜底方案 |

切换模型：

```bash
./scripts/serve_local_vlm.sh download --model mlx-community/Qwen3-VL-30B-A3B-Instruct-4bit
./scripts/serve_local_vlm.sh serve    --model mlx-community/Qwen3-VL-30B-A3B-Instruct-4bit
```

切换后记得同步修改 MiniSkydive 的 `Model` 字段（改成新的权重目录绝对路径）。

### 2.4 下载源：国内优先 ModelScope

下载器会自动优先使用 **ModelScope**（国内速度快，实测 20~35 MB/s），
失败时回退到 hf-mirror 镜像：

```bash
SOURCE=modelscope ./scripts/serve_local_vlm.sh download   # 强制指定
SOURCE=hf        ./scripts/serve_local_vlm.sh download   # 强制用 HF 镜像
```

两个源的文件内容与 sha256 完全一致，切换源不会影响已下载的分块（可跨源续传）。

---

## 3. 本地服务与 MiniSkydive 的对接细节

MiniSkydive 的 LLM 客户端会额外带两个参数，本地服务需要能容忍：

* `chat_template_kwargs: {enable_thinking: true|false}` —— MLX-VLM 原生支持（对应 Qwen3 的思考开关）；
* `response_format: {"type": "json_object"}` —— MLX-VLM 会转成 logits 约束解码，保证反思阶段输出可解析 JSON。

因此 `config.toml` 中 `dialect` 应保持 **`qwen4`**（它只发 `enable_thinking` + 顶层 `reasoning_effort`），
不要用 `deepseek`（会额外发 `thinking_mode`，那是给 vLLM 部署的 Qwen/DeepSeek 用的）。

---

## 4. 已知坑与解法

### 4.1 本机只有 Command Line Tools 时，原生 App 编译失败

**症状**

```
error: external macro implementation type 'SwiftUIMacros.StateMacro' could not be found
error: cannot assign to property: 'self' is immutable
```

**原因**：macOS 27 SDK 把 SwiftUI 的 `@State` / `@FocusState` 改成了编译器宏，
而实现宏的插件 `SwiftUIMacros` 只随 **完整 Xcode** 分发，Command Line Tools 里没有。

**解法**（`app/scripts/bundle.sh` 已内置）：自动探测每个候选 SDK 能否真正编译
SwiftUI 宏，选中**最新可用**的那个（本机为 `MacOSX26.5.sdk`，其中 `@State` 仍是 property wrapper）：

```
==> Using macOS SDK: /Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk
```

也可手动指定：

```bash
SKYDIVE_SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk ./app/scripts/bundle.sh
```

装了完整 Xcode 后无需任何改动 —— 探测会自动选中 27.3 SDK。

### 4.2 Python 的 TLS 指纹被网络链路拦截

**症状**：Python 的 `urllib` / `requests` / `httpx` 访问 `hf-mirror.com`、`pypi.org` 时报
`SSL: UNEXPECTED_EOF_WHILE_READING`，而 `curl` 一切正常。

**解法**：下载器 `scripts/download_hf_model.py` 内部一律调用 `/usr/bin/curl`，
不依赖 Python 的 TLS 栈。MiniSkydive 自身访问云端 API 走 httpx，
本方案中 LLM 端点在 `127.0.0.1`，不涉及 TLS。

### 4.3 镜像限流 / Range 被忽略

hf-mirror.com 在高频请求下会返回 `429`，个别节点还会忽略 `Range` 请求的起点
（返回 206 但起点是 0）。下载器对此的处理：

* 分块并发（默认 64MB/块、10~12 并发），单块失败只重试该块；
* 校验每个分块响应的 `Content-Range` 起点，不匹配立即丢弃重来；
* `--max-filesize` 兜底，防止服务端返回整文件时临时文件膨胀；
* 合并后用镜像 API 提供的 **官方 sha256** 校验，失败则整文件重下；
* 分块级断点续传：中断后重跑 `download` 不会重下已完成的部分。

### 4.4 仓库里的 `model.safetensors.index.json` 可能是过期的

部分 `mlx-community` 仓库残留了量化前（bf16）的索引文件，它指向并不存在的分片。
MLX-VLM 读到这种索引会按错误的分片名加载而失败。
下载器会在合并后核对索引引用的分片是否都在本地，**不一致就删除该索引**，
让 MLX-VLM 改用 `*.safetensors` 自动匹配。

---

## 5. 常见检查命令

```bash
# 服务是否活着、看模型列表
curl -s http://127.0.0.1:8000/v1/models | head -c 300

# MiniSkydive 的整体自检（配置 / 权限 / VAD / 端点）
./start_app.sh doctor

# 看服务日志
tail -f ~/Library/Logs/Skydive-Agent/local-vlm.log
```

若要让本地模型和云端 API 互为备份，可在 `config.toml` 中配置回退：

```toml
[llm]
base_url = "http://127.0.0.1:8000/v1"
model = "mlx-community/Qwen3-VL-8B-Instruct-4bit"
fallback_base_url = "https://api.siliconflow.cn/v1"   # 本地服务不可用时自动切换
fallback_model = "Qwen/Qwen3-VL-32B-Instruct"
```
