# 安全策略

## 报告安全问题

请不要在公开 issue 中粘贴 API Key、屏幕截图或完整日志。请通过 GitHub 仓库的 Security 页面私下报告，或直接联系仓库维护者（dwdpwp）。

## 当前安全模型（v0.5.1）

- **仅本机通信**：Python brain 只绑定 `127.0.0.1`，Electron 每次启动生成随机 WebSocket token，经环境变量交给 brain；`/health` 与 WebSocket 都要求该 token，并校验 `Host` / `Origin`。
- **确定性 Guard**：所有桌面动作与工具调用由 `backend/app/guard.py` 的固定策略分类；点击、输入、打开、滚动、拖拽、浏览器写入、`run_bash`、`remember` 等副作用默认需要用户在确认卡片上点击「允许」；未知动作/工具默认拒绝。`ask` 只是模型可选的提问，不再决定是否需要审批。`guard.reviewMode` 支持 `matters`（默认）、`all`（所有可执行动作）、`never`（不弹审批但仍拒绝未知项）；模型可声明的 `effect`（none/move/send/pay/delete/run/agree）只能提高风险，非法 effect 一律拒绝。每步最多 8 个可执行项，超过整步拒绝；审批详情完整展示命令与 `browser.type` 文本，不做 120 字符静默截断。
- **密钥绑定**：LLM API Key 绑定 `provider/protocol/baseUrl`，语音 Key 绑定各自连接参数；连接变化且没有显式提供新 Key 时会清除旧 Key，避免把旧凭据带到新端点；`test_llm` 的已保存 Key 复用限制仍然有效。
- **密钥保护**：保存的 API Key / 语音 Key 在 Windows 上使用 Windows DPAPI 加密写入数据目录的 `secrets.enc`，`config.json` 与发给渲染层的公开配置不含明文密钥。非 Windows 开发/测试环境退化为 0600 权限文件中的 base64 编码（不是加密，不绑定 Windows 账户，只用于开发/测试）。
- **浏览器隔离**：`browser` 工具使用独立的无头 Chromium/Edge 进程与一次性 profile，只允许 `http(s)` 页面，不读取用户自己的浏览器 profile、书签、Cookie 或历史。只读动作（`snapshot` / `screenshot` / `wait` / `close`）不需要审批；写入/导航动作（`open` / `click` / `type` / `press`）与其他副作用一样由 Guard 要求用户在确认卡片上点击「允许」后执行。部分宿主无法启用 Chromium 自带沙箱时会降级为 `--no-sandbox`（仍是独立进程与一次性 profile），此时隔离强度低于完整浏览器沙箱。
- **渲染层隔离**：CSP、`contextIsolation`、关闭 `nodeIntegration`、sandbox 与 preload 白名单 IPC；模型看到的屏幕截图中不包含 overlay 标注（`WDA_EXCLUDEFROMCAPTURE`）。
- **输入与目标安全**（`input_guard.py`）：在审批卡出现前捕获前台目标窗口；审批通过后执行物理键鼠动作前恢复并复核焦点、确认目标未切换、检测鼠标/键盘接管（`GetLastInputInfo` + 光标位置），并拦截完整性级别高于本进程的目标（UIPI），不自动提权；真实模式下无法确认目标时 fail-closed，要求用户先聚焦目标窗口。仅保护键盘/指针物理动作，`open_app/open_url/wait` 不在此列。审批卡/托盘等自身窗口不被当作目标窗口。
- **语音回声防护**：TTS 播放前设置 `VoiceService` 外部播放静音门，采集帧、VAD、本地/HTTP/实时 ASR 均丢弃播放期间音频；`stop`/新指令等待 TTS 真正停止（本地 PowerShell 进程树 terminate/kill；远程播放 winsound/sounddevice 中断）。这是半双工回声防护，不是全双工声学回声消除（AEC）。
- **对话上下文**：每步真实对话和工具结果进入上下文窗口（默认 131072 tokens），超过约 90% 时压缩更早的消息（摘要按预算裁剪并保留工具结果/截图标记）；空闲置达到 85% 会 rollover 压缩并可做一次 `max_tokens=1` 前缀预热（尽力而为）；图片估算为 900 tokens/张，截图超时/清理策略保持原样。`clear_history` 先取消当前回合并清空 Agent 内存上下文再清库。
- **可选语音与主动能力**：`voice.earlyPartial`（部分识别提前开跑）、`voice.wakeWord`（文本级唤醒词前缀）、`brain.proactiveScreenWatch`（空闲主动看屏）均为默认关闭的 opt-in 项，开启后仍受 Guard/审批约束；旧版 `proactiveWatch` 配置不会自动启用新字段。

## 已知边界

- 审批卡片在前端超时/后端停止后不会自动关闭（前端按钮仍可收起卡片，但迟到的点击不会执行动作）；本轮按要求不改前端。
- `config.json`、`secrets.enc` 与历史数据库 / 截图位于同一数据目录，依赖 Windows 账户隔离（同一 Windows 账户下运行的其他进程可以读取）；非 Windows 开发环境没有等价的密钥保护。请勿在共享账户或不受信任的机器上保存密钥。
- 历史消息、截图与记忆以本地明文形式保存在数据目录（`reskydive.db`、`screenshots/`），只依赖本机文件权限与 Windows 账户隔离，不做额外加密。
- 系统级代码签名需要项目维护者提供 Windows 代码签名证书（`CSC_LINK` / `CSC_KEY_PASSWORD`）；未配置证书的构建产物仍会显示为未签名。
- 模型本身可能被屏幕上的提示注入影响；Guard 会在执行副作用前要求人工批准，但不要点击「允许」来执行你不理解的命令。
- `run_bash` 在执行前获得批准后仍以当前用户权限运行，不在沙箱内；请只允许你理解的命令。
- 真实 Realtime（OpenAI Realtime / Gemini Live）与真实远端 HTTP ASR / TTS 端点未做 live 网络验证，相关协议目前只由本地 mock WebSocket / 本地 HTTP 测试覆盖；真实服务需自备 Key。本地语音基准只覆盖合成语音与真实 SenseVoice 模型，未覆盖真实麦克风/噪声/远场环境。
- 实时转写/TTS 的入口限制：设置页现有「在线识别」在模型名含 live/realtime 或 ws(s) 地址时自动走实时转写；TTS 通过托盘菜单切换 off/local/remote；`earlyPartial`、`wakeWord`、`proactiveScreenWatch` 仍只通过 config/API 配置（按要求不改前端界面）。没有真正的全双工 AEC；手动启用 TTS 后采用半双工静音防护。
- 尚未实现：Codex 订阅/CLI 接入、前端界面多语言 i18n（`src/` 未改）。CI 工作流只存在于本地提交，当前 GitHub OAuth token 缺 `workflow` scope，未在 GitHub 运行；代码签名证书仍未提供。
- 浏览器 live 测试依赖本机存在可解析到的 Chromium/Edge，缺失时自动跳过；`browser` 工具同样只支持本机可解析到的 Chromium/Edge。
- CI 工作流已配置但尚未在 GitHub 上实际运行过，测试与构建结果以本地实际运行及之后的 CI 日志为准。
