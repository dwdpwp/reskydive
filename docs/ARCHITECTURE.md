# Reskydive 架构与协议（v0.5.1）

Reskydive 是一个 Skydive 风格的 Windows 语音桌面代理：用户对着电脑说话（或打字），屏幕上方显示一条悬浮玻璃条；应用理解屏幕内容，通过原生工具调用操作鼠标 / 键盘 / 浏览器，并可在屏幕上画出笔迹、标注和字幕。**不是一个带侧栏 / 主页的「工作台」界面。**

参考产品（仅作设计参照）：

- OpenAI Skydive：语音 computer-use、逐动作执行、可打断、屏幕标注。
- MiniSkydive（Python 后端参考）：SenseVoice 本地 ASR + Silero VAD、fast/slow 循环、动作 DSL、长上下文压缩、Overlay 笔迹。
- Opensky（Electron 桌面端参考）：玻璃浮条 + sheet、原生工具调用、确定性 Guard、审批复核、safeStorage、多供应商 / 实时语音、浏览器沙箱、跨三 OS 测试。

界面保持 v0.4.4（全中文，品牌名 Reskydive 除外）。v0.5.1 的改动继续在后端 / 功能以及 Electron 主进程（配置字段透传、托盘语音播报、WebSocket token、自动更新、打包版退出修复等连接与稳定性改动），`src/` 未改动。

## 1. 进程与窗口

- **Electron 主进程** (`electron/main.ts`)：单实例锁；启动 / 守护 Python brain（打包版 `reskydive-brain.exe`，开发版 `python -m app.server`）；每次启动生成随机 WebSocket token，通过 `RESKYDIVE_WS_TOKEN` 传给 brain，`/health` 与 WebSocket 都携带 token；托盘、全局快捷键 `Alt+Space`、快捷方式自检、自动更新（`electron-updater`，仅打包版且非 smoke）、IPC 白名单。
- **引导窗口 onboarding** (`#/onboarding`)：首次启动 / 版本升级后（`onboardingDone=false` 或 `onboardingVersion !== PRODUCT_VERSION`）打开独立圆角窗口（默认 640×620，按主显示器工作区收缩，最小 480×540），6 步：欢迎 → 连接你的 AI → 语音 → 快捷键 → 安全保障 → 全部就绪。接口地址 / 模型 / API Key 默认留空；每步过渡带淡入上浮；设置 → 更多 →「重新进入首次启动引导」可重放。必填引导未完成时关闭窗口退出应用。
- **浮条窗口 bar** (`#/`)：无边框透明窗口，置顶、在任务栏显示；收起态是有边距的玻璃药丸，展开后在同一窗口向下长出玻璃 sheet（最大高 660）；回复、设置、历史、审批都在浮条内。窗口尺寸变化通过 `ui:resize` 通知主进程；高度变化带缓动。电源按钮、关闭窗口、`Alt+F4` 都会真正退出。
- **覆盖层窗口 overlay** (`#/overlay`)：透明全屏、置顶、不可聚焦、鼠标穿透；`setContentProtection(true)`（WDA_EXCLUDEFROMCAPTURE，不被截图）；只显示 overlay 内容（pen / marker / circle / ellipse / label / caption / AI 光标 / 点击涟漪），不接收输入。**浮条本身不被排除在截图之外。**
- **托盘**：左键显示 / 隐藏浮条；右键含显示/隐藏、聆听、停止当前任务、语音播报（关闭/本地 SAPI/远程 `/audio/speech`）、打开设置、打开历史记录、打开项目主页、退出 Reskydive。
- **快捷方式**：启动时修复桌面与开始菜单 `Reskydive.lnk`，指向当前 exe（`RESKYDIVE_SHORTCUT_ROOT` 可重定向用于测试）；`app.setAppUserModelId('com.reskydive.desktop')` 与 electron-builder appId 一致。
- **数据目录**：`%LOCALAPPDATA%\Reskydive`（`RESKYDIVE_DATA_DIR` 可覆盖）：`config.json`、`secrets.enc`、`reskydive.db`、`screenshots/`、`models/`、`browser/`、`logs/`。Electron userData（`%APPDATA%\Reskydive`）保存 `settings.json`（外观、位置、onboardingDone / onboardingVersion）与缓存。

## 2. Python Brain（`backend/app/`）

入口：`python -m app.server --port N [--host 127.0.0.1] [--parent-pid PID]`。依赖见 `backend/requirements.txt`：fastapi, uvicorn, websockets, httpx, numpy, pillow, mss, sounddevice, sherpa-onnx, onnxruntime。

### 模块

- `server.py`：FastAPI `/health` + WebSocket `/v1/session`（`/ws` 别名）。所有连接要求 token（`X-Reskydive-Token` / `Authorization: Bearer` / `?token=`）并校验 `Host` 与 `Origin`；单 Agent 实例 + 广播；客户端队列 256，慢客户端被丢弃。`/health` 与 `hello` 返回同一版本源（`app.__init__.VERSION`）。`test_llm` 只能使用与已保存 base URL 完全一致的地址且未显式提供 Key，或必须带显式 Key；不会把已保存 Key 发往其他地址。
- `config.py` + `secrets.py`：配置模型与校验、默认值、环境变量覆盖；密钥（`llm.apiKey`、`voice.asrKey`、`voice.realtimeKey`、`voice.ttsKey`）通过 Windows DPAPI 加密存入 `secrets.enc`（非 Windows 开发环境退化为 0600 权限文件中的 base64 编码，不加密），`config.json` / `public()` 不返回明文。`public()` 额外隐藏 `maxTokens*`、`reasoningEffort`；密钥仅暴露 `*Set`。旧明文配置启动时自动迁移并重写。
- `llm.py`：三种协议 —— OpenAI 兼容 `chat/completions`、OpenAI `responses`、Gemini `generateContent` / `streamGenerateContent`；自动协议检测、供应商预设地址、`tools` / `tool_choice` / `response_format`、图像 data URL、SSE 流式与非流回退、重试、错误脱敏、`FakeBackend` 与显式参数的 `test_connection`；`opencode.ai` / `oc_sk_` 自动加会话头；不记录密钥。`Ollama`/`LM Studio`/loopback 端点允许空 API Key（remote 仍必须提供）；本地视觉模型经这些 OpenAI 兼容端点接入。
- `guard.py`：确定性审批策略（`POLICY_VERSION`）。`GuardItem` 带 `kind/verb/args/raw/tool_call_id/effect` → `GuardDecision(outcome=allow|approval|deny, category, reason, effect)`；`evaluate(items, review_mode=...)` 支持 `guard.reviewMode=matters|all|never`；`effect` 只能提升风险（none<move<send<agree<pay<delete<run），非法 effect 直接 deny；未知动作 / 工具 / 浏览器动作默认拒绝（fail closed）。每步最多 8 个可执行项（Agent 强制执行）；`approval_detail` 完整展示全部项（默认不截断）。
- `input_guard.py`：审批前 `capture_target()` 取前台目标快照；审批后 `begin_batch(snapshot, physical_actions)` 复核目标、检查 UIPI 完整性、恢复焦点并建立输入基线；每个物理动作 `before_action(action, frame=frame)` → 执行 → `after_action(action)`，检测目标切换、鼠标/键盘接管与持续不稳定；异常 `TargetChanged/UserTookOver/IntegrityBlocked/OwnWindowError` 都会取消批次剩余动作。真实模式无法确认目标时 Agent 对物理动作 fail-closed；只覆盖 `type/press/hotkey`（键盘）与指针动作，`open_app/open_url/wait` 不在此列。
- `context.py`：有界对话窗口（默认 131072 tokens，reserve 4096，高水位 90%，rollover 阈值 85%，目标 50%）。消息是标准 OpenAI 角色（system / user / assistant / tool）格式；CJK 1 token/字、Latin 4 字符/token、图片 900 tokens/张。超限时把较早消息压缩为摘要（摘要按预算裁剪并保留工具结果/截图标记），保留以 user 为起点的最近尾部，不会拆开 assistant `tool_calls` 与 `tool` 结果；空闲 rollover 后标记 `needs_prefill` 并记录 `prefix_epoch/prefill_count`。
- `proactive.py`：`ProactiveWatcher` 空闲主动看屏（opt-in `brain.proactiveScreenWatch`，默认关闭）；比较 160×96 灰度签名变化像素比例，超过阈值且空闲/非审批时向 Agent 触发内部查看任务；忙或关闭时重置基线。
- `prompts.py`：`ACTION_DSL` 回退语法；原生工具声明 `TOOL_DEFINITIONS`（`desktop / plan / run_bash / recall_history / recall / remember / browser`）；`REFLECTION_TOOL_DEFINITIONS`（`run_bash / recall_history / recall / remember / browser`）；`FAST_SYSTEM`、`REFLECTION_SYSTEM`（严格三键 JSON：`task_completed / should_continue / next_action_plan`）、`MEMORY_EXTRACTION_SYSTEM`；`build_step_user_text`、`build_reflection_user_text`、`build_memory_user_text`。
- `agent.py`：核心循环。每步：消费 steering → 截主屏 → 把「步骤说明 + 截图」作为 user 消息追加到上下文 → 压缩检查 → `LLMClient.stream(..., tools=TOOL_DEFINITIONS)` → 解析原生 tool_calls（无则用文本 DSL 回退）→ 步骤上限检查（>8 项整步拒绝）→ Guard 评估全部项目（按 `reviewMode`）、在审批卡出现前捕获输入目标、必要时弹一次审批 → 用 InputGuard 逐动作复核/恢复焦点后执行允许项 → 把 assistant `tool_calls` 与对应 `tool` 结果写入上下文（DSL 回退改用下一步注入文本）→ 若出现 `done / noop / escalate` 且本轮没有 UI/阻塞工具，则调用 `_reflect`；否则继续。`_reflect` 是独立严格 JSON 验证器，带最新截图 + 上下文，可调用验证工具（最多 4 次工具调用、2 次修正）。`maxSteps` 硬上限 20；连续失败 5 次暂停；审批超时默认 120s；`stop` 取消审批/工具/输入批次；`inactivityLockS` 可设 0。结束时若上下文 ≥85% 做 rollover 并在后台 `max_tokens=1` 预热（`prefillOnRollover`）；`clear_history` 调用 `agent.cancel_current("clear_history")` 后 `clear_conversation()`。TTS 播放前 `attach_voice()` 注入的 VoiceService 被静音门暂停，`stop`/新指令 `await TTSClient.stop()`。`publish_user_partial()` 在 `voice.earlyPartial` 开启且空闲时以 ≥8 字部分识别启动猜测回合并由最终文本 steer；`Server` 按 `voice.wakeWord` 在 ASR partial/final 上做文本级前缀过滤。
- `actions.py`：DSL 解析器、叠加层操作构建与 Windows 执行器（SendInput、剪贴板粘贴、Unicode 兜底、热键、打开应用 / URL、`run_bash`）。`stroke` 为鼠标拖拽绘制；`circle / ellipse` 带 `color=` 才是 overlay，不带则是鼠标拖拽图形。坐标是最近截图（frame）像素，执行器换算为主屏物理像素。`DryRunInput` / `SyntheticScreen` 供测试。
- `screen.py`：Per-Monitor DPI v2；`mss` 只抓主屏（`monitors[1]`）；缩放到 `brain.screenMaxEdge`，JPEG q`jpegQuality`；`frame_to_screen` 映射并钳制；`SyntheticScreen` 供测试。
- `audio.py`：三线程流水线（capture / VAD / ASR），VAD 使用 Silero 或 Energy，本地识别 SenseVoice-Small int8，HTTP 远端 ASR，实时协议由 `realtime.py` 提供；采集错误上报并退避重试；`_prepare_local_sync` 成功后设置 `_asr_ready` 并启动 pipeline（修复旧版本地模式不启动采集的根因）。`voice_event()` 字段：`type, enabled, asrReady, mode, provider, downloading, error`。
- `realtime.py`：`RealtimeConfig` / `resolve_realtime_config` / `realtime_requested` / `normalize_realtime_provider` / `validate_ws_url` / `redact_url`；`StreamCodec`、`OpenAIRealtimeCodec`、`GeminiLiveCodec`；`RealtimeConnection` 握手、指数退避、VAD 分段、最终兜底、错误与 URL 脱敏。协议以本地 mock WebSocket 测试，未做真实服务 live 验证。`audio.implicit_realtime_provider()` 使现有设置页的「在线识别」在 `asrModel` 含 live/realtime 或 `asrEndpoint` 为 ws(s) 时自动走实时转写（共享 asrEndpoint/asrModel/asrKey，实时字段优先），普通模型名仍走 HTTP ASR。
- `mcp_server.py`：stdio MCP（JSON-RPC 2.0，工具 `reskydive_screenshot` / `reskydive_action` / `reskydive_status` / `reskydive_history`），默认只读，`--allow-actions`/env 才允许 Guard 分类后的副作用动作（approval 项视为显式授权，deny 始终拒绝）；入口 `backend/mcp_server_entry.py`，文档 `docs/MCP.md`。
- `tts.py`：可选语音播报。`local` 通过 PowerShell System.Speech 朗读（仅 Windows），`remote` POST OpenAI 兼容 `/audio/speech`（WAV），用系统 / sounddevice 播放；`stop()` 为 async，终止本地进程树（Windows `taskkill /T /F`，必要时 terminate/kill）并中断 winsound/sounddevice 播放；`request_stop()` 作为同步信号；`Agent._publish_assistant_final` 触发并在新指令 / 停止时等待停止。`audio.py` 的 `set_external_playback(active, reason="tts")` 在播放期间丢弃采集帧/VAD/ASR，并在恢复时重置状态。
- `browser.py`：`BrowserSandbox` 独立 Chromium/Edge 无头进程与一次性 profile；CDP 客户端、URL / 选择器 / 输入校验、动作 `open / snapshot / click / type / press / screenshot / wait / close`；不读写用户浏览器数据；某些宿主机无法启用 Chromium 沙箱时会降级为 `--no-sandbox`（仍为独立进程与 profile），`uses_no_sandbox` 可观测。
- `history.py`：SQLite（WAL）表 sessions / messages / actions / screenshots / memory；截图存 960px JPEG q70；启动 / 每小时清理 > 7 天或 > 1GB 的截图；自动 / 手动记忆去重；`recall_history` 与 `search_memory` 使用 LIKE（转义 `%`/`_`）；`get_detail` 不返回截图。

## 3. WebSocket 协议（`/v1/session`，兼容 `/ws`）

连接需要 `?token=` 或 header token；服务器校验 Host/Origin 后才 `accept`。JSON 文本帧，时间戳毫秒。

### 服务器 → 客户端

- `hello`：`{type, service, version, pid, time, state, config(public), voice, platform, shortcut}`。
- `config`：`{type:"config", config:{...public...}}`（hello 后与每次 set_config 后）。
- `voice`：`{type:"voice", enabled, asrReady, mode:"local"|"remote", provider:"local"|"http"|"stream"|"openai-realtime"|"gemini-live", downloading, error}`。
- `state`：`{type:"state", state:"idle"|"listening"|"working"|"approval"|"error"|"locked", detail, since}`。
- `transcript`：`{type, id:"u1"|"a1", role:"user"|"assistant", text, partial, ts}`；user partial 由语音服务刷新，final 后 `partial:false`；assistant 的 `say` 文本先 partial 后 final。
- `action`：`{type, id:"act1", command, verb, status:"running"|"done"|"failed"|"skipped", detail, ts}`。
- `overlay`：`{type:"overlay", op:{...}}`，坐标为主屏物理像素；op 为 pen / marker / circle / ellipse / label / caption / clear / cursor。
- `approval`：`{type, id:"ap1", title:"需要你确认", message, detail, ts}`。`detail` 是编号的待确认项列表；批准后所有允许项按顺序执行。
- `history` / `history_detail` / `memory` / `test_result` / `notice` / `error` / `pong` 形状保持兼容。

### 客户端 → 服务器

- `user_text`：空闲时开始新任务；运行中 = 追加指令（立即显示 / 记账，下一步边界进入上下文）。
- `stop`：取消当前回合 / 审批 / 播放，返回 idle。
- `approval_response`：`{type, id, allow:true|false}`（也接受 `decision` / `approved`）。
- `set_config`：部分更新；敏感字段空串 = 不改，`__clear__` = 清除；更新后回 `config` 与 `voice`。provider / protocol / realtime* / tts* 可通过此接口或配置文件设置。
- `get_config`、`get_history{limit}`、`get_history_detail{id}`、`clear_history`、`get_memory`、`clear_memory`、`delete_memory{id}`、`test_llm{baseUrl?,model?,apiKey?,provider?,protocol?}`、`ping`、`shutdown`。**所有消息都要求连接已通过 token 鉴权。**

### 关键行为变化（v0.5.0）

- 审批不再由模型 `ask` 决定；即使模型不调用 `ask`，Guard 也会对副作用动作弹审批。模型单独调用 `ask` 只显示为提示，不阻塞。
- 一轮模型响应可以包含多个原生工具调用；允许项按顺序执行；不再限制「每步只执行第一个 UI 动作」。
- 原生工具结果通过带 `tool_call_id` 的 `tool` 消息回到上下文；DSL 回退的 run_bash / recall / remember 结果在下一步注入。
- 审批事件不新增清卡消息（前端保持不变）；超时 / 停止后旧卡片不会自动收起，迟到点击不会执行。

## 4. 原生工具与回退 DSL

工具 schema 在 `backend/app/prompts.py`：

- `desktop`：`{action, ...}`，一次一个动作；动作列表：`say, done, noop, escalate, ask, open_app, open_url, move, click, double_click, right_click, drag, scroll, type, press, hotkey, wait, pen, marker, circle, ellipse, label, caption, clear, stroke`。坐标使用截图像素；`circle / ellipse` 带 `color` 为 overlay，否则为拖拽图形。
- `plan`：`{plan}` 更新计划；`run_bash`：`{command}`（审批）；`recall_history` / `recall`：`{query, limit}`；`remember`：`{text, kind}`（审批）；`browser`：`{action, url?, selector?, text?, key?, ms?, path?}`（open/click/type/press 需审批，snapshot/screenshot/wait/close 只读）。

回退 DSL（模型不支持工具调用时，`FAST_SYSTEM` 末尾给出；解析器在 `actions.py`）：

```
say "…" | done "…" | ask "…" | escalate "…" | noop
open_app "…" | open_url "https://…" | wait 500
move X Y | click X Y [left|right|middle] | double_click X Y | right_click X Y
drag X1 Y1 X2 Y2 | scroll X Y DX DY | type "…" | press KEY | hotkey ctrl+c
stroke X1 Y1 X2 Y2 ... | run_bash "…" | recall_history "…" | remember "…" | recall "…"
pen/marker X1 Y1 X2 Y2 ... [color=…] [width=N] [ttl=MS]
circle CX CY R color=sky [width=N] [ttl=MS] | ellipse CX CY RX RY [angle=0] color=sky
label X Y "…" [color=…] [bg=on|off] | caption "…" [ttl=MS] | clear
```

颜色：`coral, rose, amber, gold, sky, mint, violet, white, ink`。`pen` 默认 coral、`marker` amber、`circle/ellipse` sky、`label` ink。

## 5. 轮次语义

- 收到 `user_text`（WS）或语音 final：若空闲 → 新建会话 / 回合（标题取用户文本前 60 字，历史保存用户消息），把用户请求加入上下文；若运行中 → 追加指令：立即 emit transcript 并写入历史，在下一步安全边界加入上下文，绝不丢弃。
- Fast loop：每次调用携带 system + 真实消息历史 + 当前截图 + 工具声明；`LLMClient.stream` 输出 tool_calls（或 DSL）。上下文每步追加一条带截图的 user 消息；超过高水位时压缩。
- 审批：Guard 评估本步全部项目；需要审批时合并为一张卡片，全部允许项在同意后执行；模型 / 文本中的拒绝会作为工具结果或注入文本告知下一轮；超时 120s 默认拒绝。
- `done / noop / escalate` 仅在无 UI 动作 / 阻塞工具结果的本步触发验证；验证器可调用工具并可要求继续（写入计划并继续 fast loop）；20 步硬上限；连续 5 次失败暂停。
- 结束后保存历史、异步记忆提取（真实模式，最多 3 条）、提示音；state → idle。
- 错误处理：LLM 超时 / 网络错误 → 重试 1 次后发 error + notice；屏幕采集失败 / 模型错误 → failed；审批/停止后迟到输出忽略。

## 6. 界面

v0.4.4 的界面与交互不变：8 项纯列表设置、10 个平台图标、玻璃浮条、回复 / 审批 / 设置 / 历史 sheet、引导页 6 步、240ms/280ms 过渡、顶部 / 底部位置、跟随系统 / 深色 / 浅色主题、无外阴影。历史详情显示消息与动作，不显示截图。

## 7. 测试、CI 与发布

- 后端测试：`backend/tests/`（pytest）；包含 Guard/配置/LLM 协议/上下文/动作/语音/实时/浏览器/历史/TTS/服务端安全/Agent 原生工具等套件；本机测试数量与结果以最终交付说明与 CI 日志为准。
- 前端：`pnpm run typecheck`、`pnpm run build`、`pnpm run smoke`（9 个状态）、`pnpm run e2e`（fake，原生键鼠）、`pnpm run e2e:real`（真实模型）。
- CI：`.github/workflows/ci.yml` 三 OS 后端矩阵（同一套 pytest 用例，不整文件忽略；JUnit XML 作为失败诊断 artifact）+ 前端 typecheck / build / 生产依赖审计；`ruff check` 与 `ruff format --check`。工作流已配置，但尚未在 GitHub 上实际运行。
- 发布：`pnpm run backend:bundle` + `electron-builder --win nsis zip`；`electron-builder.yml` 配置 GitHub publish（仅生成更新元数据；上传需显式发布）；签名需 `CSC_LINK` / `CSC_KEY_PASSWORD`；`electron-updater` 在打包版启动时检查更新。
- 不得把密钥、证书或用户数据写入仓库；测试使用临时数据目录与合成屏幕 / 输入 / LLM。
