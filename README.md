# Reskydive

Skydive 风格的 Windows 语音桌面代理（开源复刻）：在屏幕上悬浮一条玻璃质感的语音条，**你说一句话，它看着屏幕、移动光标、点击、输入、画标注，把电脑上的事替你做掉**。语音、记忆与历史都在你的本机处理；模型由你配置，可接云端 OpenAI 兼容接口、Responses/Gemini 协议或本机 Ollama / LM Studio。

当前版本：**v0.5.1**（在 v0.5.0 后端基础上的安全/可靠性修订：TTS 停止与麦克风互斥、实时语音/TTS 可达性、审批纵深与输入目标防护、上下文 rollover/prefill、clear_history 修复、本地视觉模型支持、MCP 模式、语音基准与 CI 修复；界面保持 v0.4.4 不变）。

> 本轮继续遵循「只改后端与功能、不改前端界面」的原则：`src/` 未改动；Electron 主进程只改配置字段透传、WebSocket token、自动更新、退出修复与托盘「语音播报」开关等后端连接相关逻辑，设置/引导等界面视觉未变。

## 它是什么

- **语音优先**：点麦克风（或直接打字）说出任务，例如「把桌面上的会议纪要整理成三条要点」「帮我在浏览器里搜一下今天的新闻」「在屏幕上画一颗爱心」。
- **看着屏幕操作电脑**：每一步先截屏理解当前画面，再通过原生工具调用执行动作（点击、输入、拖动、滚动、快捷键、打开应用/网址等），最多 20 步。**只截取主显示器**，不是多显示器。
- **画在屏幕上**：模型可以调用叠加层，用笔 / 荧光笔在屏幕上画图、圈重点、写标注，文字提示条同步显示在屏幕底部；当前叠加动作是 `pen / marker / circle / ellipse / label / caption / clear`。
- **说人话，也记得住**：回答直接显示在浮条上；任务结束自动总结可长期保留的记忆，保存在本机 SQLite 中。
- **安全可控**：所有有副作用的动作（点击、输入、滚动、拖拽、打开应用/网址、写记忆、浏览器写入、执行 shell 命令等）都由**确定性 Guard** 判定并弹出确认卡片，必须由用户点击「允许」；不再依赖模型自觉调用 `ask`。随时可按 Esc 或点停止按钮中断。v0.5.1 增加 `guard.reviewMode` / `effect`、每步 8 项上限、完整审批展示、连接变更清除旧 Key、审批前后目标窗口复核/焦点恢复/用户接管与 UIPI 拦截（详见安全与隐私）
- **像一个正常的桌面应用**：任务栏显示 Reskydive 图标和窗口；浮条上的电源按钮、关闭窗口或 `Alt + F4` 都会真正退出；首次运行会自动创建 / 修复桌面与开始菜单快捷方式，指向当前运行的 exe。

## 界面预览

| 首次启动引导 | 待命 |
| --- | --- |
| ![首次启动引导](docs/screenshots/onboarding-welcome.png) | ![浮条 · 待命](docs/screenshots/bar-idle.png) |

| 聆听 | 执行中 |
| --- | --- |
| ![浮条 · 聆听](docs/screenshots/bar-listening.png) | ![浮条 · 执行中](docs/screenshots/bar-working.png) |

| 设置（精简列表） | 需要你确认 |
| --- | --- |
| ![设置](docs/screenshots/bar-settings.png) | ![确认](docs/screenshots/bar-approval.png) |

| 回答（真实模型） | 历史记录 |
| --- | --- |
| ![浮条 · 回答](docs/screenshots/bar-reply-real.png) | ![历史记录](docs/screenshots/bar-history.png) |

**真实模型 E2E 运行中在屏幕上画出的爱心**（叠加层透明、鼠标穿透，不会挡住下面的操作）：

![屏幕上画出的爱心](docs/screenshots/overlay-heart.png)

> 以上部分截图为界面演示数据，用于展示各状态外观；`bar-reply-real.png` 与 `overlay-heart.png` 来自真实模型端到端运行。

## 功能特性

### 首次启动引导
- 首次双击 `Reskydive.exe`（以及每个新版本首次启动）打开独立引导窗口（默认 640×620，按主显示器工作区收缩，最小 480×540；6 步）：欢迎 → 连接你的 AI 模型 → 语音 → 快捷键设置 → 安全保障 → 全部就绪；深蓝玻璃卡片 + 星点渐变 + 三层山脊背景，顶部步骤进度条，每步淡入上浮过渡；第二步接口地址 / 模型 / API Key 默认留空、不预填任何内容，输入框支持鼠标选区和右键菜单；完成状态按版本记录，版本升级后会再次展示引导
- 引导页与设置页的模型入口使用各平台官方图标（OpenAI、Gemini 星芒、Claude、DeepSeek 鲸鱼、Kimi、Qwen、GLM、OpenCode、OpenRouter、TrustedRouter），只显示模型名；点击前往对应平台获取 API Key，填写接口地址、模型名和 API Key 后可一键「测试连接」
- 完成引导时保存 AI 与语音配置，自动打开浮条；未完成引导关闭窗口即退出应用，不会留下后台残留进程

### 悬浮语音条
- 顶部居中的胶囊玻璃浮条，无边框、置顶、可拖动到任意位置（位置自动记忆），可在设置里切换顶部 / 底部
- 应用图标为蓝底五条白色竖线，应用、任务栏、托盘、快捷方式统一使用
- 任务栏显示 Reskydive 图标与窗口；浮条上的电源按钮、关闭窗口（`Alt + F4`）都会真正退出应用；托盘左键显示 / 隐藏浮条，右键菜单可打开设置或退出
- 首次运行会在桌面与开始菜单写入 / 修复 `Reskydive.lnk`（指向当前 exe，带图标与 AppUserModelID），旧版本残留的失效快捷方式会在启动时被自动纠正
- 全局快捷键 `Alt + Space` 显示 / 隐藏浮条
- 跟随系统（默认）/ 深色 / 浅色三套外观；浅色浮条带白色高光描边
- 点击输入框直接打字提问；`Enter` 发送，`Shift + Enter` 换行，输入法组合输入不误触发
- 回答在浮条内展开成可滚动的气泡面板，语音识别文字实时显示

### 语音输入与语音输出
- 语音服务采用「采集线程 → VAD 线程 → 串行 ASR 线程」流水线；**修复了本地模式下 `asr_ready` 未置位、采集线程永远不启动的问题**，采集与识别不再阻塞界面事件循环，支持连续说话、自动分段与自动恢复
- 本地模式：`sherpa-onnx` Silero VAD 切句 + **SenseVoice-Small int8** 离线识别（中英日韩粤），模型缺失时从 HF 镜像下载到 `%LOCALAPPDATA%\Reskydive\models\sensevoice`；VAD 模型随安装包内置（`resources/models/silero_vad.onnx`）
- 远端模式（`asrMode: remote`，旧值 `http` 兼容）：任意 OpenAI 风格 `/audio/transcriptions` 接口，最终识别结果串行提交，错误信息会自动脱敏
- 实时语音（`realtimeEnabled` + `realtimeProvider: openai | gemini | stream | off`，内部规范化为 `openai-realtime / gemini-live / stream`；`off` 表示关闭实时）：通过 WebSocket 流式转写，支持 VAD 分段与最终兜底结果；除了显式 `voice.realtime*` 配置外，**设置页现有的「在线识别」在模型名含 `live` / `realtime`（如 `gpt-live-1.2`、`gemini-live-1`）或地址为 `ws(s)://` 时会自动走实时转写**（普通模型名仍走 HTTP ASR）。仍属于转写，不是全双工语音对话
- 可选语音播报（TTS）：`voice.ttsMode: local | remote`（默认 `off`）。`local` 使用 Windows SAPI 系统语音（离线），`remote` 调用 OpenAI 兼容 `/audio/speech` 并播放 WAV；Electron **托盘菜单 →「语音播报」**可切换关闭 / 本地 / 远程，也可用 `config.json` / `set_config` 配置（设置页面本身未新增开关）。播放期间会静音麦克风采集，`stop` / 新指令会真正终止本地 PowerShell 进程或远程播放
- 可选语音能力（默认关闭，配置项启用）：`voice.earlyPartial=true` 允许 ≥8 字的部分识别提前开跑（最终识别结果作为追加指令）；`voice.wakeWord` 设置唤醒词前缀（文本级，需 ASR 识别出该前缀；例如 `hello reskydive`）；`brain.proactiveScreenWatch=true` 开启空闲主动看屏（变化率 ≥ `proactiveChangeRatioPct` 时触发内部查看，默认关闭）
- 语音识别失败、没有麦克风或未下载模型时，仍可完全用键盘打字使用；设置里会显示模型加载 / 下载进度；麦克风不可用时会提示并自动重试
- 语音识别文字实时显示在浮条与用户消息中
- 本机真实模型基准（2027-01-01 复测，中文 4.8 s 合成语音、SenseVoice-Small int8 + Silero VAD）：模型加载约 6–8 s（一次），VAD 推理 0.14–0.16 s，整段识别 1.84–2.32 s（约 2.1–2.6 倍实时），识别文本与合成原文一致；英文对照 1.92–2.74 s，存在分段/拼写差异。三次运行结果与可复现方法见 [`docs/VOICE_BENCHMARK.md`](docs/VOICE_BENCHMARK.md)，脚本为 [`scripts/voice_bench.py`](scripts/voice_bench.py)。该数据明显慢于脚本化流水线测得的旧数字，且来自共享开发机，需在安静环境复测；旧数字不再作为卖点

### 电脑操作与原生工具
- **原生工具调用**：每次模型请求都声明 `desktop / plan / run_bash / recall_history / recall / remember / browser` 工具，模型通过函数调用执行动作；保留文本 DSL 作为不支持工具调用时的回退
- `desktop` 工具一次执行一个动作，支持：`say / done / noop / escalate / ask / open_app / open_url / move / click / double_click / right_click / drag / scroll / type / press / hotkey / wait / pen / marker / circle / ellipse / label / caption / clear / stroke`
- 坐标是最近一张截图的像素坐标，执行器自动换算为主屏物理像素；**仅主显示器**；不会执行「聚焦窗口 / 直接点击 UI 元素」这类不存在的动作
- 输入：剪贴板粘贴保留中文 / Emoji（带 Unicode 兜底），支持常见快捷键（`hotkey`）；动作执行通过 `DryRunInput` 可在测试中完全隔离
- **本地视觉模型**：`llm.provider` 设为 `ollama` / `lmstudio` 或自定义 loopback 地址时允许空 API Key；本机实测 Ollama `qwen3.5:4b`（视觉能力）可识别图像。需要本机已安装对应视觉模型，不随安装包分发权重
- **MCP 模式**：`python backend/mcp_server_entry.py` 提供 stdio MCP 服务（screenshot/status/history/受控 action），默认只读，`--allow-actions` 才允许受 Guard 约束的副作用动作；详见 [`docs/MCP.md`](docs/MCP.md)
- **独立浏览器沙箱**：`browser` 工具启动独立的无头 Chromium/Edge 进程与一次性 profile，提供 `open / snapshot / click / type / press / screenshot / wait / close`；只允许 `http(s)`，URL / 选择器 / 输入均有校验，不接触用户自己的浏览器；其中 `open / click / type / press` 需经 Guard 审批，`snapshot / screenshot / wait / close` 为只读
- 叠加层动作：`pen / marker / circle / ellipse / label / caption / clear`，几秒后自动淡出；`say` 是对话回复，不是字幕（字幕用 `caption`）
- 结束前由独立 **严格 JSON 验证器**复核：看到最新截图和真实对话/工具结果，可调用验证工具；`done / noop / escalate` 或连续 3 次失败会触发，不再使用旧的慢系统提示
- 连续 5 次操作失败自动暂停

### 对话上下文、规划与记忆
- 真实对话历史：每步把用户消息、助手消息、工具调用、工具结果与当前截图加入上下文窗口；新任务延续此前对话
- 上下文窗口上限 `brain.contextWindowTokens`（默认 131072 tokens）；接近 90% 时自动把较早消息压缩为摘要并保留以用户消息为起点的最近尾部，**绝不会把 `tool_calls` 与其 `tool` 结果拆开**；图片按 900 tokens/张估算。摘要现在会在预算内保留更多工具结果与「含截图」标记；空闲且用量达到 85%（`contextRolloverPct`）时执行 rollover 压缩，并可在后台用同一系统/工具声明做一次 `max_tokens=1` 的前缀预热（`prefillOnRollover`，尽力而为，实际 KV 复用取决于服务商；可关闭）
- `clear_history` 现在会先取消运行中的回合并清空 Agent 内存上下文，再清 SQLite/截图，避免已清空的历史继续被发给模型或产生孤儿记录
- `plan` 工具可维护计划；规划器提示词与原生工具声明保持一致
- 任务进行中追加的指令会立即显示并记入历史，在下一步安全边界注入上下文，不再因回合结束竞态丢失
- 每次任务自动生成标题；完整保存用户 / 助手消息、每一步动作；截图保存在 `screenshots/YYYYMMDD/`（960px JPEG q70），**当前历史详情面板只展示消息与动作，不展示截图**；截图按 7 天 / 1GB 自动清理
- 自动记忆：任务完成后提取值得长期记住的事实、偏好、经验（最多 3 条，精确去重），可在设置中查看、逐条删除或全部清空；`remember / recall / recall_history` 也可主动使用

### 设置
- 设置页是接近 Opensky 的深蓝玻璃弹层：极简列表只有 8 个纯条目：**你的 AI、语音、思考、外观、快捷键、记忆、历史记录、更多**（无图标无副标题）；首页顶部是「问 Reskydive」输入条与品牌图标，子页顶部是圆角返回按钮与居中标题，页面切换带 240ms 上浮淡入，浮条高度变化带缓动
- 你的 AI：10 个平台快捷入口（GPT / Gemini / Claude / DeepSeek / Kimi / Qwen / GLM / OpenCode / OpenRouter / TrustedRouter）、接口地址、模型名、API Key、超时、测试连接、保存；后端还支持 `llm.provider` 与 `llm.protocol`（当前配置接受 `auto / chat / responses / gemini`；通过 config / API，界面暂未暴露）。Ollama / LM Studio / loopback 端点的 `apiKey` 可为空；连接参数变化后旧 Key 会被清除，需要重新填写
- 语音：设置页现有字段支持本地/在线识别；在线识别按模型名/地址自动升级为实时转写（见上）。`earlyPartial`、`wakeWord`、realtime*/tts* 等高级字段通过 `config.json`/`set_config` 配置；TTS 可通过托盘菜单切换，语音播报不提供试听按钮
- 语音 / 思考 / 外观 / 快捷键 / 记忆 / 历史 / 更多，均为浮条内滑出的中文面板
- 更多：本机数据目录、GitHub 仓库链接、查看版本、重新进入首次启动引导、退出
- API Key / 语音 Key / 实时语音 Key / TTS Key 均通过 **Windows DPAPI** 加密保存在 `secrets.enc`；前端只拿 `*Set` 布尔值，界面只显示「已保存」并提供显示 / 隐藏切换（旧版 README 曾误写为 Electron `safeStorage`，实际由 Python 后端用系统 DPAPI 实现；仅 Windows 正式支持，非 Windows 开发/测试环境退化为 0600 权限文件中的 base64 编码，不提供加密保护）

### 安全与隐私
- 本地服务只监听 `127.0.0.1` 随机端口；**WebSocket 与 `/health` 都需要 token**（每次启动由 Electron 生成随机 token，经环境变量交给 brain，或由 brain 写入 0600 权限的 `ws-token` 文件）；拒绝非本机 `Host` / `Origin`
- **确定性 Guard** (`backend/app/guard.py`)：在代码里固定策略，不读模型提示词。副作用动作与工具需要用户在确认卡片上点击「允许」；未知动作/工具、未知浏览器操作默认拒绝。模型发起的 `ask` 只是可选的提问，不能用来绕过审批
- 审批按批次合并显示所有需要确认的项目；审批超时（`brain.approvalTimeoutS`，默认 120 秒）或 `stop` 后自动拒绝且不执行；对已保存 API Key 的 `test_llm` 只允许在测试地址与已保存地址完全一致时复用，测试其他地址必须显式填写 Key，避免本地客户端把密钥发到别处
- **审批纵深（v0.5.1）**：`guard.reviewMode` 支持 `matters`（默认，仅副作用/风险动作审批）、`all`（所有可执行动作审批）、`never`（不弹审批但未知项仍拒绝，fail-closed）；模型可声明 `effect`（none/move/send/pay/delete/run/agree），只能提高风险等级，非法 effect 直接拒绝。每步最多 8 个可执行动作，超过整步拒绝；审批详情不再在 120 字符处截断，且包含 `browser.type` 的完整文本。**API Key 绑定到 provider/protocol/baseUrl，语音 Key 绑定到各自连接参数；连接参数变化且未显式提供新 Key 时会清除旧 Key**（旧配置升级后可能需要重新填写 Key）
- **输入与目标安全（v0.5.1）**：审批前捕获前台目标窗口；审批后执行物理动作前恢复并复核焦点、校验目标未被切换、检测鼠标/键盘接管（GetLastInputInfo + 光标位置），并拦截高完整性（管理员）窗口（UIPI）而不会自动提权；无法确认目标时对真实物理动作 fail-closed，要求先聚焦目标窗口后重试。仅覆盖 `type/press/hotkey` 与指针动作，`open_app/open_url/wait` 不在其列
- **TTS 回声防护**：TTS 播放前暂停/丢弃麦克风采集与 VAD/ASR（半双工静音门），播放结束后恢复；`stop`/新指令会等待本地进程终止。当前不是全双工声学回声消除（AEC）
- 单任务最多 20 步（硬上限，配置不可超过 20）；连续 5 次操作失败自动暂停；闲置 10 分钟自动锁定浮条，新的文字/语音任务会自动解锁（`stop`/`unlock` 消息也会解锁）
- 页面 CSP 严格限制外链，渲染层关闭 Node.js，所有能力经 preload 白名单 IPC
- 叠加层不进入给模型的画面（`WDA_EXCLUDEFROMCAPTURE`），避免模型看到自己画的标注；**浮条本身不被排除在截屏之外**
- 浏览器沙箱使用独立进程与隔离 profile；不读取用户书签、Cookie 或浏览器历史
- 数据目录：`%LOCALAPPDATA%\Reskydive`（`RESKYDIVE_DATA_DIR` 可覆盖），包含 `config.json`、`secrets.enc`、`reskydive.db`、`screenshots/`、`models/`、`browser/`；Electron userData（`%APPDATA%\Reskydive`）保存外观、位置与引导状态

### 工程化
- **CI**：`.github/workflows/ci.yml` — Windows / Ubuntu / macOS 三操作系统后端矩阵：`ruff check` / `ruff format --check`，三系统运行**同一套** pytest 用例（平台专属用例由测试内的运行时条件跳过，不再整文件忽略），结果写入 JUnit XML 并在失败时上传 artifact；设置 `timeout-minutes`、PR 并发取消与 `workflow_dispatch`；前端任务运行类型检查 / 构建 / 生产依赖审计。**该工作流目前尚未在 GitHub 上实际运行（未推送、无 CI 运行记录），本地验证见下方「开发与验证」**
- **代码质量**：Python 使用 `ruff check` 与 `ruff format --check`；TypeScript 使用 `tsc --noEmit`；依赖更新由 Dependabot 每周检查
- **自动更新**：打包后的应用在启动时通过 `electron-updater` 检查 GitHub Releases（`electron-builder.yml` 已配置 `publish` 为 `dwdpwp/reskydive`）；开发/测试（`RESKYDIVE_SMOKE_DIR` 或 `RESKYDIVE_DISABLE_AUTO_UPDATE=1`）不检查更新
- **签名**：electron-builder 在设置 `CSC_LINK` / `CSC_KEY_PASSWORD`（或传入 `win.certificateFile`）时自动签名；仓库不包含证书，**当前构建产物默认仍未签名**，正式签名需要维护者提供证书
- 后端测试目标约 3000 项：Guard、配置、LLM 三协议、上下文、动作/叠加层、语音/实时语音、浏览器沙箱、历史/记忆、TTS、服务端安全、Agent 原生工具循环等（确切数量见下方「开发与验证」）

## 环境要求

- Windows 10 / 11 x64（麦克风需要系统授权）
- 免安装使用：直接下载 zip / 安装包即可（内置 Python 大脑与 Silero VAD）
- 源码开发：Node.js 22+、pnpm 10+（实测 Node 26 / pnpm 12）、Python 3.12 + uv

## 下载与安装

当前 **v0.5.1** 在本机构建（按作者要求，最终版在评审通过后再上传 GitHub Release）：

- 安装版：`release/Reskydive-Setup-0.5.1-x64.exe`
- 免安装版：`release/Reskydive-0.5.1-win-x64.zip`
- 源码：`git clone https://github.com/dwdpwp/reskydive.git`

更早版本：GitHub Releases 上目前只有 **v0.2.0** 与 **v0.4.4** 两个版本（仓库 tags 也只有这两个）；v0.3.0 / v0.2.1 没有可下载的 GitHub Release，本机 `release/` 也不包含这两个版本（本机保留 v0.4.2 / v0.4.3 / v0.4.4 / v0.5.0 / v0.5.1 的安装包/zip 等构建物）：

- 发布说明：<https://github.com/dwdpwp/reskydive/releases>

**v0.5.1 更新（后端修订，界面不变）**

- 语音：TTS 停止会真正终止本地 PowerShell 进程树/中断远程播放；播放期间静音麦克风采集与 VAD/ASR（半双工回声防护，非全双工 AEC）；`stop`/新指令立即停止当前播报
- 语音可达性：设置页「在线识别」在模型名含 `live`/`realtime` 或地址为 `ws(s)://` 时自动切换为实时转写（gpt-live / gemini-live 的提示不再误导）；`voice.realtime*`、`voice.tts*` 字段不再被 Electron 丢弃；托盘新增「语音播报」开关（关闭/本地/远程）
- 审批纵深：`guard.reviewMode`（matters/all/never）、`effect` 分类（只能提升风险）、每步最多 8 个动作、完整审批详情（含 run_bash 全文与 browser.type 文本）、连接参数变更时自动清除旧密钥
- 输入安全：新增目标窗口快照/焦点恢复/目标复核/用户接管检测/UIPI 完整性拦截；真实模式无法确认目标时 fail-closed
- 上下文：85% 空闲 rollover 与 `max_tokens=1` 前缀预热（可配置关闭）；摘要预算化并保留更多工具/图片证据；`clear_history` 先取消回合、清内存上下文再清库
- 运行时能力（默认 opt-in）：`voice.earlyPartial` 提前开跑、`voice.wakeWord` 文本级唤醒词、`brain.proactiveScreenWatch` 空闲主动看屏（旧 `proactiveWatch` 配置被丢弃，默认关闭）、MCP stdio 服务（`docs/MCP.md`）
- 本地视觉：Ollama / LM Studio / loopback OpenAI 兼容端点允许空 API Key（remote 仍强制 Key）；本机实测 Ollama `qwen3.5:4b` 视觉调用成功
- 语音基准与文档：真实模型基准脚本入库（`scripts/voice_bench.py`），更新 `docs/VOICE_BENCHMARK.md`；修复 flaky history 测试；CI 改为三系统同一套 pytest、JUnit 诊断 artifact 真正可上传、超时/并发/手动触发；README/SECURITY/ARCHITECTURE 事实修正
- 仍需外部条件：GitHub workflow 推送（当前 token 缺 `workflow` scope）、代码签名证书、完整 AEC、Codex 集成、前端语言 i18n（受不改前端约束）、前端原生实时语音/TTS 字段（已用现有 UI 与托盘提供可用入口）
- 本版本没有改动 `src/`；设置/引导界面与 v0.4.4 一致

**v0.5.0 更新（后端与功能，界面不变）**

- 原生工具调用与真实上下文：fast 阶段每步携带完整对话/工具结果与 131K 上下文窗口，声明 `desktop / plan / run_bash / recall_history / recall / remember / browser` 工具；规划器提示与实现对齐
- 反射核验：独立严格 JSON 验证器，带最新截图和对话/工具结果，可调用验证工具；不再复用慢系统提示
- 确定性 Guard 与审批：所有副作用动作必须用户点击允许；`run_bash`、`remember`、浏览器写入不再绕过审批；`ask` 只用于提问；审批批次合并详情；超时/停止自动拒绝
- 安全：WebSocket 与 `/health` 都需要每次启动随机 token，并校验 Host/Origin；`test_llm` 禁止把已保存 Key 发往其他地址；API Key / 语音 Key 改为 Windows DPAPI 加密存储
- 语音：修复本地识别采集不启动问题；采集/VAD/ASR 线程化与自动恢复；新增远端 ASR、实时语音 WebSocket（OpenAI Realtime / Gemini Live / 通用流）与可选 TTS；旧 `asrMode: http` 兼容为 `remote`
- 浏览器沙箱：独立 Chromium/Edge 进程与一次性 profile，支持页面快照、点击、输入、按键、截图
- 会话稳定性：追加指令不再在回合结束竞态中丢失；达到 20 步硬上限；连续失败 5 次暂停；`inactivityLockS` 边界修复
- 工程化：版本常量统一为 0.5.0；三系统 CI 工作流配置（尚未在 GitHub 实际运行）、ruff lint/format、Dependabot、生产依赖审计、electron-updater 自动更新配置、可选签名配置；README 与架构文档按实现更新

**v0.4.4 更新**

- 彻底去掉浮条、设置弹层与提示条的外阴影，避免透明窗口把阴影裁切成方形虚影；保留边框与内高光
- 修复设置页底部裁切：浮条窗口高度计入上下留白，各设置页底部圆角、最后一行内容与上下留白完整对称显示
- 语音：启用语音说明改为「关闭后可打字输入」；离线识别状态直接显示模型名 SenseVoice-Small；远程识别改名「在线识别」；删除语音接口地址下的说明；语音模型示例改为「gpt-live-1.2和gemini-live-1」
- 外观：删除主题与浮条位置下的说明；底部「提示」改为「注」
- 快捷键：删除「显示 / 隐藏浮条」下的说明；底部 Esc 说明分两行显示并去掉「空闲时隐藏浮条」；修复快捷键页文字遮挡
- 记忆：说明改为「记住关于你和电脑的长期信息，比如常用命令、操作对象和习惯。这不会保存密码，密钥和验证码。」
- 历史记录：删除列表底部「清空后不可恢复。」；修复内容遮挡
- 更多：「打开数据目录」改为「本机数据目录」，副标题「语音助手浮条」改为「智能语音助手」，底部说明按指定文案更新；修复内容遮挡
- 本版本只包含以上改动，其他界面、文案与行为均未改动

**v0.4.3 更新**

- 欢迎页：删除标题下小字；应用图标下新增「我能为你做些什么？」；「听懂你」改为「理解指令」，两张说明改为「实时理解用户行为」「支持语音输入与打字」
- 连接页：标题改为「请连接你的 AI 模型」；接口地址 / 模型 / API Key 三个输入框默认留空、不预填任何内容；输入框支持鼠标选区与右键编辑菜单（撤销 / 重做 / 剪切 / 复制 / 粘贴 / 全选）
- 语音页说明改为「使用离线语音识别，仅在本机处理录音」；快捷键页标题改为「快捷键设置」
- 安全保障页：三张卡片间距加大，标题改为「可随时暂停运行」「敏感操作前先确认」「屏幕内容仅提供给配置模型」，说明文字与顺序按要求更新
- 全部就绪页说明改为「用户之后可在浮条右上角的齿轮中修改所有设置」
- 本版本只包含以上改动，其他界面、文案与行为均未改动

**v0.4.2 更新**

- 设置 → 更多 新增「重新进入首次启动引导」：随时重新打开 6 步引导（从欢迎页开始，表单预填当前配置）；引导完成后回到设置页，直接关闭引导窗口也回到设置页；首次启动或版本升级时未完成引导就关闭窗口仍会退出应用
- 引导页左下角在第一步之后显示带文字的「返回」按钮（与右下角「继续」同样式），可返回上一步；步骤 1 不显示返回按钮
- 本版本只包含以上两项改动，其他界面、文案与行为均未改动

**v0.4.1 更新**

- 修复 v0.4.0 升级后不显示首次启动引导的问题：引导完成状态按版本记录，每个新版本首次启动都会先展示引导，完成后再进入浮条
- 恢复 v0.4.0 误删的界面文案：主设置列表不再显示副标题；语音 / 思考 / 外观 / 快捷键 / 记忆 / 历史记录 / 更多恢复原有说明文字；AI 页去掉输入框占位符，仅保留超时说明
- AI 页平台入口补全为 10 个（新增 OpenRouter、TrustedRouter），均带官方 / 品牌图标；默认外观恢复为「跟随系统」
- 设置子页过渡与浮条高度动画进一步调顺（更柔和的缓动与位移），同一套过渡节奏应用到首次启动引导的每一步
- 重新构建安装版与免安装版；开发模式 fake 29/29（含升级后重放引导断言）、real 16/16，smoke 9/9，打包版与安装版验证通过

**v0.4.0 更新**

- 引导页按 Opensky 重做：夜间蓝玻璃卡片、星点 + 三层山脊背景、640×620 窗口、6 步进度条；安全页改名「安全保障」，文案去除 AI 味
- 模型入口改为各平台官方图标（DeepSeek 鲸鱼、Gemini 星芒、Qwen、Claude、GPT、Kimi、GLM、OpenCode），只显示模型名；小字改为「支持各类密钥，以下模型可点击前往对应平台获取。」
- 设置页按 Opensky 深蓝玻璃重做：极简 8 项纯列表、子页圆角返回与居中标题、AI 页账号卡风格（官方图标、Key 掩码、测试连接、保存）；修复提供方名称截断与 OpenAI/OpenCode 图标填充
- 默认外观改为深色；设置切换页面 240ms 上浮淡入、浮条高度 210ms 缓动；引导窗口去系统阴影；图标全部换成蓝底白五条竖线

**v0.3.0 更新**

- 首次启动新增 6 步引导窗口：欢迎 → 连接你的 AI → 语音 → 快捷键 → 安全说明 → 全部就绪，并在引导里提供 8 个模型平台快捷入口与连接测试
- 设置页改成 Opensky 风格的极简列表：你的 AI / 语音 / 思考 / 外观 / 快捷键 / 记忆 / 历史记录 / 更多，去除「首次设置」表单、长说明与「从本机导入」，不再读取 MiniSkydive / Opensky 的配置
- 移除主动监控（看屏幕）及其设置；默认接口地址与模型名留空，由引导或设置显式填写
- 引导流程中不会再用本地服务首次下发配置覆盖用户已填写的输入框内容
- 原有能力不变：语音输入、屏幕操作、叠加层标注、审批确认、历史与记忆、安全退出与快捷方式自检

**v0.2.1 更新**

- 全新应用图标：蓝底 + 五条白色声波竖线，应用、任务栏、托盘与快捷方式统一换新
- 修复主界面「点不动」：叠加层样式表的作用域泄漏导致浮条窗口整体 `pointer-events: none`，现在各窗口样式严格隔离
- 任务栏正常显示图标与窗口；浮条新增电源按钮，关闭窗口 / `Alt + F4` / 电源按钮都会真正退出，托盘仍可唤出浮条或退出
- 启动时自动写入并修复桌面 / 开始菜单快捷方式，目标始终是当前运行的 exe；旧安装遗留的失效快捷方式会被纠正，不再需要手动找 `Reskydive.exe`

首次使用：双击 `Reskydive.exe` 后按引导填写你的 AI 接口与 Key（也可以点平台按钮去获取），完成后浮条出现在屏幕顶部；按 `Alt + Space` 呼出浮条，点麦克风说话，或直接打字。

> **Windows 低完整性目录提示**：如果项目 / 解压目录被系统标记为低完整性级别（例如来自沙箱终端的产物），Windows 会以低完整性运行该目录下的 exe，Electron 无法写入 `%APPDATA%` 而无法启动。请把 zip 或安装包放到普通目录（下载、桌面）解压运行；`pnpm run dev/start/smoke` 脚本会自动检测并把 Electron 运行时复制到 `%LOCALAPPDATA%\reskydive-electron\<版本>\`。另外，打包后的 exe 请从资源管理器双击或快捷方式启动——在受限自动化终端里直接 spawn 可能在启动阶段触发 `0x80000003`，这与应用本身无关。

## 快速开始（源码）

```bash
pnpm install
pnpm run backend:setup
pnpm run dev
```

`pnpm run dev` 启动 Vite 开发服务器、Electron 浮条与本地 Python 大脑。

### 常用命令

| 命令 | 说明 |
| --- | --- |
| `pnpm run dev` | 开发模式（Vite + Electron + 本地服务） |
| `pnpm run build` | 构建渲染层与 Electron 主进程 |
| `pnpm run start` | 构建后启动应用 |
| `pnpm run typecheck` | TypeScript 全量类型检查 |
| `pnpm run smoke` | 自动冒烟：9 个界面状态（含首次引导）逐项校验服务连接与子进程清理，并生成 `docs/screenshots/` |
| `pnpm run backend:setup` | 用 uv 创建 `backend/.venv` 并安装依赖 |
| `pnpm run backend:bundle` | PyInstaller 打包本地大脑 → `backend/dist/reskydive-brain.exe` |
| `pnpm run e2e` | 端到端测试（假模型驱动；在本机使用原生鼠标 / 键盘、审批、历史、退出与引导流程） |
| `pnpm run e2e:real` | 真实模型端到端测试（需已配置 API Key） |
| `pnpm run dist:zip` / `dist:installer` | 免安装 zip / NSIS 安装包 → `release/` |
| `pnpm run dist:dir` | 目录版 → `release/win-unpacked/` |
| `pnpm run audit` | 前端生产依赖审计（pnpm audit，高危阻塞） |

后端单元测试与 lint：

```bash
backend/.venv/Scripts/python.exe -m pytest backend/tests -q
backend/.venv/Scripts/python.exe -m ruff check backend/app backend/tests
backend/.venv/Scripts/python.exe -m ruff format --check backend/app backend/tests
```

## 发布产物

```bash
pnpm run build
pnpm run backend:bundle
pnpm exec electron-builder --win nsis zip
```

输出到 `release/`：

| 文件 | 说明 |
| --- | --- |
| `Reskydive-Setup-0.5.0-x64.exe` | 安装版：可选安装目录，创建开始菜单 / 桌面快捷方式，带卸载器 |
| `Reskydive-0.5.0-win-x64.zip` | 免安装版：解压即可运行 |
| `win-unpacked/` | 未压缩目录版，调试用 |

安装包与 zip 内置 `reskydive-brain.exe` 与 `resources/models/silero_vad.onnx`；SenseVoice 识别模型按需下载，不随安装包分发。**默认未签名**：配置 `CSC_LINK` / `CSC_KEY_PASSWORD`（Windows 代码签名证书）后 electron-builder 会自动签名；仓库不包含证书。自动更新依赖 GitHub Releases 上的安装包与 `latest.yml`；当前 `electron-builder.yml` 已配置 publish 仓库，发布前不会自动上传。

> 本机项目目录位于带低完整性标签的路径时，electron-builder 生成 NSIS 安装器需要在普通目录（如 `%TEMP%`）执行一次自解压步骤；如遇 `ERR_ELECTRON_BUILDER_CANNOT_EXECUTE`，把输出目录指向普通目录即可：`pnpm exec electron-builder --win nsis -c.directories.output=C:/Users/<you>/AppData/Local/Temp/rd-out`。

## 配置项

配置文件存放在 `%LOCALAPPDATA%\Reskydive\config.json`（可用环境变量 `RESKYDIVE_DATA_DIR` 覆盖数据目录），也可通过设置面板或 `set_config` 修改：

| 分组 | 字段 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `llm` | `provider` / `protocol` | `custom` / `auto` | 供应商预设（openai / google / openrouter / trustedrouter / vercel / deepseek / ollama / lmstudio / custom）与协议（auto / chat / responses / gemini）；界面暂未暴露 |
| `llm` | `baseUrl` / `model` | 空 | 任意兼容接口；留空时可用供应商预设地址；Ollama/LM Studio/loopback 可留空 API Key |
| `llm` | `apiKey` | 空 | 用 Windows DPAPI 加密保存在 `secrets.enc`；provider/protocol/baseUrl 变化时旧 Key 自动清除 |
| `llm` | `timeoutS` / `maxTokensFast` / `maxTokensSlow` | 120 / 768 / 4096 | 请求超时与快/慢模型预算 |
| `voice` | `enabled` / `asrMode` | true / `local` | `local`（SenseVoice）或 `remote`（OpenAI 风格转写接口）；旧 `http` 兼容为 `remote` |
| `voice` | `language` / `asrEndpoint` / `asrModel` / `asrKey` | 空 / 空 / `FunAudioLLM/SenseVoiceSmall` / 空 | 语音语言、远端接口与 Key（DPAPI 加密） |
| `voice` | `realtimeEnabled` / `realtimeProvider` / `realtimeEndpoint` / `realtimeModel` / `realtimeKey` | false / `openai` / 空 / 空 / 空 | 实时语音 WebSocket（openai / gemini / stream / off）；在线识别的 live 模型/ws 地址会自动走实时；也可显式配置 |
| `voice` | `ttsMode` / `ttsEndpoint` / `ttsModel` / `ttsVoice` / `ttsKey` | off / 空 / 空 / 空 / 空 | 可选语音播报：local（Windows SAPI）或 remote（`/audio/speech` WAV）；托盘菜单可切换，配置仍可写入 |
| `voice` | `earlyPartial` / `wakeWord` | false / 空 | 提前开跑（部分识别 ≥8 字）与文本级唤醒词前缀（默认关闭；仅 config/API） |
| `brain` | `screenMaxEdge` / `jpegQuality` | 1280 / 72 | 模型看到的截图长边与压缩质量（仅主屏） |
| `brain` | `maxSteps` / `reflection` | 20 / true | 单任务步数上限（硬上限 20）与结束前核验 |
| `brain` | `inactivityLockS` / `approvalTimeoutS` | 600 / 120 | 闲置锁定秒数（0 关闭）与审批超时秒数 |
| `brain` | `contextWindowTokens` / `contextRolloverPct` | 131072 / 85 | 对话上下文预算与空闲 rollover 阈值（50–90%） |
| `brain` | `prefillOnRollover` | true | 空闲 rollover 后做一次同前缀的 `max_tokens=1` 预热（尽力而为，可关闭） |
| `brain` | `proactiveScreenWatch` / `proactiveIntervalS` / `proactiveChangeRatioPct` / `proactiveCooldownS` | false / 5 / 3 / 30 | 可选空闲主动看屏（旧 `proactiveWatch` 键已丢弃；默认关闭） |
| `guard` | `reviewMode` | `matters` | matters / all / never；LLM 连接参数变化时 never 自动重设为 matters |
| `browser` | `enabled` / `timeoutS` / `maxPages` | true / 20 / 1 | 独立浏览器沙箱 |
| `appearance` | `theme` / `position` | `auto` / `top` | 跟随系统 / 深色 / 浅色；顶部 / 底部 |
| `shortcut` | `toggle` | `Alt+Space` | 显隐浮条，可在设置中重新录制 |
| `overlay` | `ttl` | 60000 | 叠加层默认消失时间（毫秒） |

环境变量：`RESKYDIVE_LLM_API_KEY` / `RESKYDIVE_LLM_BASE_URL` / `RESKYDIVE_LLM_MODEL` / `RESKYDIVE_LLM_PROVIDER` / `RESKYDIVE_LLM_PROTOCOL`、`RESKYDIVE_DATA_DIR`、`RESKYDIVE_DISABLE_VOICE=1`、`RESKYDIVE_VAD_PATH`（旧 `RESKYDIVE_SILERO_PATH`）、`RESKYDIVE_RESOURCES_DIR`、`RESKYDIVE_SENSEVOICE_DIR`（旧 `RESKYDIVE_MODEL_DIR`）、`RESKYDIVE_BROWSER_PATH`、`RESKYDIVE_DISABLE_AUTO_UPDATE=1`。

## 目录结构

```
backend/            Python 本地大脑（FastAPI + WebSocket + 语音 + 动作执行 + SQLite 历史/记忆）
  app/              server / agent / context / prompts / guard / llm / audio / realtime / tts / browser / secrets / screen / actions / config / history / input_guard / proactive / mcp_server
  tests/            单元测试与协议测试（pytest）
  server_entry.py   PyInstaller 入口
  mcp_server_entry.py  MCP stdio 服务入口
electron/           Electron 主进程（浮条窗口、引导窗口、叠加层窗口、托盘、全局快捷键、IPC、自动更新）
src/                React 界面（Bar、Onboarding 引导、Settings 设置、Approval、历史、样式）
scripts/            开发、构建、冒烟、E2E、打包脚本
assets/             应用与托盘图标
docs/               架构文档（ARCHITECTURE.md）、语音基准（VOICE_BENCHMARK.md）、MCP（MCP.md）与界面截图
.github/            CI 工作流与 Dependabot 配置
```

## 开发与验证

- 后端测试：`backend/.venv/Scripts/python.exe -m pytest backend/tests -q` — v0.5.1 本机实测 **3337 收集、3336 passed / 1 skipped**（94 subtests，326.78 秒 ≈ 5 分 27 秒）；`ruff check` 与 `ruff format --check` 通过（52→64 个 Python 文件）；修复了 `test_history_matrix.py::test_cleanup_screenshots_age` 与配置测试 TEMP 泄漏造成的全量 flake，并稳定了 realtime 音频用例。**测试数量与耗时随后端改动和机器负载变化，确切结果以实际运行及 CI 日志为准**
- `pnpm run typecheck`：v0.5.1 本机实测通过；`pnpm run audit` 无已知漏洞（生产依赖）
- `pnpm run smoke`：9 个界面状态（含首次引导）逐一验证服务连接、token 鉴权、token 传递、截图与子进程清理 — v0.5.1 本机实测 **9/9 通过**（含 smoke 硬退出修复）
- `pnpm run e2e`：假 LLM 脚本驱动，设置分类、AI 设置、原生工具审批、历史、退出、首次启动引导与升级后重放引导 — v0.5.1 开发模式（原生鼠标/键盘）**36/36 通过**；最终打包产物（`E2E_EXE=...`）在可交互桌面上原生输入 **38/38 通过**（2027-01-01 实测；原生输入依赖可交互桌面与前台焦点，无人值守/前台被抢占时会偶发点击或末字丢失，本脚本已把原生按键改为逐字符 70ms 发送；`E2E_NO_NATIVE=1` 会跳过原生输入断言，但当前自动化环境对退出事件的等待不可靠，app 本身会被 taskkill 正常结束）
- `pnpm run e2e:real`：真实模型端到端 — 此前本机实测 **16/16 通过**（真实视觉模型在屏幕上画出爱心，设置/引导/退出链路同时验证；需自备可用 API Key，以实际运行结果为准）
- 驱动打包产物：`E2E_EXE="C:/path/Reskydive.exe" node scripts/e2e.mjs --mode real`（或 `--mode fake`）
- **CI**：`.github/workflows/ci.yml` 在 Windows / Ubuntu / macOS 上运行 lint、格式检查与同一套后端测试（不再整文件忽略；结果写入 JUnit XML，失败时上传 artifact），前端任务运行 typecheck、build 与生产依赖审计；**该工作流尚未在 GitHub 上实际运行过**（本地提交待推送，当前 token 缺 workflow scope），以上为工作流配置说明
- 新增覆盖（本机实测）：`scripts/voice_bench.py --synthetic-sapi` 真实模型基准可复现（3 次）；MCP `tests/test_mcp*.py` 31 passed；`tests/test_input_guard.py` 56 passed；`tests/test_proactive.py` 7 passed；`tests/test_local_models.py` 5 passed（含 Ollama 空 Key）；本机真实 Ollama `qwen3.5:4b` 视觉调用实测返回正确颜色
- **签名**：`CSC_LINK` / `CSC_KEY_PASSWORD` 或 electron-builder 的证书字段；未提供证书时构建产物为未签名
- **自动更新**：`electron-updater` 在打包版启动时检查 GitHub Releases（发布前不会上传任何内容）

## 已知限制

- 应用仅支持 Windows 10 / 11 x64；测试环境为 Windows 11，纯 CPU 机器语音识别会更慢但可用（后端 pytest 套件也可在 Linux / macOS 上运行，仅用于 CI 测试，不发布 Linux / macOS 应用）
- 仅截取主显示器；不支持多显示器拼接或「聚焦窗口 / 点击 UI 元素」等不存在的能力
- 语音输入依赖本机麦克风；真实硬件采集路径由自动化测试用假音频流覆盖，真实环境首次使用请在设置里确认模型加载与频谱跳动
- 实时语音（OpenAI Realtime / Gemini Live）与真实远端 HTTP ASR 端点未在本机做 live 网络验证，只通过本地 mock WebSocket / 本地 HTTP 测试协议；真实服务需自备 Key。本地 SenseVoice 基准为真实模型+合成语音（见 docs/VOICE_BENCHMARK.md），真实麦克风/噪声环境仍未验证
- 实时转写可通过设置页「在线识别」填写含 live/realtime 的模型或 ws(s) 地址使用；TTS 通过托盘菜单开关；`earlyPartial`、`wakeWord`、`proactiveScreenWatch`、`llm.provider/protocol` 等高级字段仍只通过 `config.json` / `set_config` 配置（按要求不改前端界面）
- 未实现全双工声学回声消除（AEC）；TTS 启用时为半双工静音防护（播放期间麦克风采集被丢弃）
- 未实现 Codex/ChatGPT 订阅接入与前端界面多语言 i18n（`src/` 未改）；本地视觉模型通过 Ollama / LM Studio / loopback 端点使用，不随安装包分发权重
- 模型必须是支持视觉（多模态）的 LLM；不要求支持原生工具调用（可用文本 DSL 回退），但工具调用能力越强体验越好
- 审批卡片在前端超时或后端停止后不会自动消失（前端已打开的卡片可点击任一按钮收起，但迟到响应会被后端忽略）；本轮按要求不改前端
- 安装包默认未签名，首次运行可能触发 SmartScreen 提示；正式签名需要维护者提供 Windows 代码签名证书
- 自动更新需要 GitHub Releases 发布 `latest.yml` 与安装包；当前仓库未创建 v0.5.1 Release（v0.5.0 也没有 Release；GitHub 当前最新 Release 仍为 v0.4.4）。CI 工作流仍未推送（token 缺 `workflow` scope），因此 GitHub 上仍无 CI 运行记录
- 本版本仍未获得 Windows 代码签名证书，安装包为未签名构建
- 当前构建使用 Android/其他平台未支持；`run_bash` 获得批准后仍以当前用户权限运行，不在沙箱内
- 历史详情面板不展示截图（截图仍按 7 天 / 1GB 清理）；`config.json`、`secrets.enc` 与历史数据库 / 截图在同一用户数据目录，依赖 Windows 账户隔离（同一 Windows 账户下的其他进程可读取；非 Windows 开发环境密钥仅 base64 编码，不提供加密保护）

## 许可证

MIT，见 [LICENSE](LICENSE)。
