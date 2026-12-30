# Reskydive 架构与协议（v0.3，语音优先桌面代理）

Reskydive 是一个 **Skydive 风格**的 Windows 语音桌面代理：用户直接对着电脑说话（或打字），它在屏幕上方显示一条小巧的悬浮玻璃条，理解屏幕内容，用鼠标/键盘替用户完成事情，并可以在屏幕上直接画出笔迹、标注、字幕和 AI 光标。**不是一个带侧栏/主页的"工作台/Harness"界面。**

参考产品（仅供设计参照，代码不拷贝）：
- OpenAI Skydive：ChatGPT 桌面端里的 voice computer-use；实时视频+语音流、逐动作执行、随时打断、屏幕标注。
- MiniSkydive（`D:\MiniSkydive-Windows`，源码在 `src/skydive_agent/`）：Python 后端，SenseVoice 本地 ASR + Silero VAD，`fast action` / `slow reflect` 双模式，屏幕 overlay 笔迹（`pen/marker/circle/ellipse/label/caption`），动作文本 DSL（`click/type/press/...`）。
- Opensky（`C:\Users\ThinkPad\AppData\Local\Programs\opensky`，`app.asar` 可解包到 `%TEMP%\opensky-asar`）：一条 240px 的灵动玻璃 bar + 向下展开的 sheet；深蓝玻璃，克制文案，设置行。

界面全中文（品牌名 Reskydive 除外；技术值如模型名除外）。

## 1. 进程与窗口

- **Electron 主进程**（`electron/main.ts`）：单实例锁；启动/守护 Python brain（`reskydive-brain.exe` 打包版，或 `python -m app.server` 开发版）；通过 loopback WebSocket 连接 brain；托盘；全局快捷键 `Alt+Space` 切换浮条；把 brain 事件转发给浮条和 overlay。
- **引导窗口 onboarding**（`#/onboarding`）：首次启动或版本升级后（userData/settings.json 中 `onboardingDone` 为 false 或 `onboardingVersion` ≠ 当前版本）时打开独立 640×620 圆角窗口，6 步：欢迎 → 请连接你的 AI 模型 → 语音 → 快捷键设置 → 安全保障 → 全部就绪。接口地址 / 模型 / API Key 默认留空、不预填当前配置，输入框支持鼠标选区与右键编辑菜单（撤销 / 重做 / 剪切 / 复制 / 粘贴 / 全选）；也可点平台快捷入口并「测试连接」；完成后写回 userData/settings 与后端 config（`completeOnboarding`）。设置 → 更多 →「重新进入首次启动引导」可随时重放（表单同样默认留空，完成后或关闭窗口回到设置页）；必填的首次 / 升级引导未完成时关闭窗口则退出应用。
- **浮条窗口 bar**（`#/`）：无边框透明窗口，置顶、**在任务栏显示图标与窗口**；收起态是一条 ~400×64 的玻璃药丸（顶部居中、可拖动）；展开后在同一窗口向下长出玻璃 sheet（最大高 660），用于回复、设置、历史、审批。窗口尺寸变化通过 `ui:resize` IPC 通知主进程调整（窗口高度=内容高度，宽度 400 固定，位置左上角保持屏幕顶部居中）。浮条上的电源按钮、关闭窗口、`Alt+F4` 都会真正退出应用。
- **覆盖层窗口 overlay**（`#/overlay`）：透明全屏、置顶、不可聚焦、鼠标穿透（`setIgnoreMouseEvents(true, {forward:true})`）；`setContentProtection(true)`（WDA_EXCLUDEFROMCAPTURE，不被截图）；始终不抢焦点。Canvas 2D 绘制 pen/marker/circle/ellipse/label/caption/AI 光标/点击涟漪。**overlay 永远只用于显示，不接收指针。**
- **托盘**：左键显示/隐藏浮条；右键菜单「显示 Reskydive / 打开设置 / 打开历史记录 / 打开项目主页 / 退出 Reskydive」。
- **快捷方式自检**：启动时把桌面与开始菜单的 `Reskydive.lnk` 写到当前运行的 exe（`ensureAppShortcuts`，可用 `RESKYDIVE_SHORTCUT_ROOT` 重定向到测试目录），修复旧版本失效快捷方式；`app.setAppUserModelId('com.reskydive.desktop')` 与 electron-builder 的 appId 一致。
- **brain 数据目录**：`%LOCALAPPDATA%\Reskydive`（env `RESKYDIVE_DATA_DIR` 可覆盖）：`config.json`、`reskydive.db`、`screenshots/`、`models/`。Electron 自己的 userData（`%APPDATA%\Reskydive`）保存 `settings.json`（外观、位置、onboardingDone、onboardingVersion）与 Electron 缓存；设置页的 AI/语音配置经后端 config 读写。

## 2. Python Brain（`backend/app/`）

入口：`python -m app.server --port N [--host 127.0.0.1] [--parent-pid PID]`（现有 `--port/--parent-pid`，保持父进程看门狗）。依赖见 `backend/requirements.txt`：fastapi, uvicorn, websockets, httpx, numpy, pillow, mss, sounddevice, sherpa-onnx, onnxruntime。

模块划分（可调整命名，但必须职责清晰）：
- `config.py`：配置模型+读写 `config.json`；env 覆盖（`RESKYDIVE_LLM_API_KEY/BASE_URL/MODEL` 等，仅覆盖不落盘）；`public_config()` 返回给前端的脱敏配置（`apiKeySet`/`asrKeySet` 布尔，绝不回传密钥）；`secret()` 读取明文密钥。v0.3 移除了 `import_external()`，不再读取 MiniSkydive / Opensky 配置。
- `llm.py`：OpenAI 兼容 `/chat/completions` 客户端（httpx 异步，支持 `image_url` data URL、SSE 流式、`reasoning_effort` 可选参数、超时、`x-opencode-session` 会话头）。默认 `base_url`/`model` 为空（由引导或设置填写），缺配置时报错提示。
- `screen.py`：Windows DPI aware（per-monitor v2）下用 `mss` 抓**主屏**物理像素；缩放到 `screen_max_edge`（默认 1280），JPEG quality 72；返回 frame(w,h,scale,jpeg,png,origin)。提供 `frame_to_screen(x,y)`（模型坐标=frame 像素 → 屏幕物理像素：`screen = x / scale`；主屏原点按 mss monitor[1] 的 left/top 加回）。
- `actions.py`：DSL 解析器 + Windows 执行器（SendInput/mouse_event/键盘/剪贴板粘贴/`os.startfile`/`subprocess` 等）。返回结构化结果。所有坐标入参是 **frame 像素**，内部转屏幕物理像素；指针动作在执行前通过回调发出 overlay 光标事件。
- `audio.py`：麦克风 16kHz 单声道采集（sounddevice），Silero VAD（sherpa-onnx `VoiceActivityDetector` 或直接 onnx；模型 `silero_vad.onnx` 内置资源)+ 本地 SenseVoice-Small int8（sherpa-onnx OfflineRecognizer，模型查找顺序：env `RESKYDIVE_SENSEVOICE_DIR` → 打包资源 `models/sensevoice` → 本机 `%LOCALAPPDATA%\MiniSkydive\models`→ `D:\MiniSkydive-Windows\models\sensevoice` → `%LOCALAPPDATA%\Reskydive\models\sensevoice`（缺失时后台从 hf-mirror 下载并上报 progress））。说话时每 ~350ms 用 SenseVoice 重跑当前缓冲发 partial；静音 350ms 后发 final。远程 ASR 模式（OpenAI `/audio/transcriptions`，httpx multipart）仅 final。录音/模型不可用要优雅降级（上报 voice 状态，不崩溃）。
- `agent.py`：会话编排：`fast action` 循环（每步：截图→LLM→解析若干行→执行一个 UI 动作→新截图）+ `slow reflect`（完成/升级/失败后校验与规划，JSON `{task_completed, should_continue, next_action_plan}`，支持 `run_bash`、`recall_history`、`remember`、`recall` 工具）。步骤上限 50；连续失败 5 次暂停并告知；10 分钟无操作锁定（`inactivity_lock_s`，锁定时拒绝新任务，`user_text` 首次到达自动解锁）；用户说话/打字在运行中=**打断/转向**（新文本在下一步注入）；`stop` 立即取消（可打断 `wait` 与审批）；审批 `ask` 暂停等待前端点击（120s 超时=拒绝；语音不能批准，前端只接受点击）。v0.3 移除主动监控（watch/unwatch）与后台看屏循环。结束用 `winsound.MessageBeep` 轻提示。
- `history.py`：SQLite（sessions/messages/actions/screenshots/memory 表）；截图存 `screenshots/YYYYMMDD/`，每次动作前/后的关键帧存 960px JPEG；启动时和每小时清理：>7 天或总量 >1GB 从最旧开始删。记忆条目由 `remember` 与回合结束的自动提取产生，带时间与来源；供提示词注入（最近 12 条）与设置查看/清空。
- `prompts.py`：稳定不变的 system prompt（前缀缓存友好）：中文回复、1 个 UI 动作/步、坐标=最近截图 W×H 像素、先看最新截图、fast/slow 标记、overlay 规则（不打开画图软件，直接用 pen/marker/circle/ellipse/label/caption 画）、Windows 提示（open_app/open_url/hotkey ctrl+..）、`ask` 敏感动作确认规则（支付/发送/删除/提交/点击"发布"等前先 `ask "..."`）、工具规则。
- `server.py`：FastAPI `/health`（status ok, service, version, pid, uptimeMs）+ WS `/v1/session`（并保留 `/ws` 别名）；单 Agent 实例+广播给所有连接；断线不杀会话（重连后发当前 state/config）；`shutdown` 命令优雅退出。
- **内容安全**：数据目录与配置、密钥不得写入仓库；日志不打印密钥。

## 3. WebSocket 协议（`/v1/session`）

JSON 文本帧。所有时间戳 `ts` 为毫秒。

### 服务器 → 客户端

连接建立后立即发 `hello`：
```json
{"type":"hello","service":"reskydive-brain","version":"0.4.4","pid":123,"time":0,
 "state":"idle","config":{...},"voice":{"enabled":true,"asrReady":false,"error":null},
 "platform":"win32","shortcut":"Alt+Space"}
```
- `state`: `{"type":"state","state":"idle"|"listening"|"working"|"approval"|"error"|"locked","detail":"正在点击…","since":0}`。`idle` 下可能正在被动聆听；`listening` = 检测到说话/有 partial；`working` = 执行任务；`approval` = 等点击；`error` 可带 detail。
- `transcript`: `{"type":"transcript","id":"u1|a1","role":"user"|"assistant","text":"...","partial":true|false,"ts":0}`。user 的 partial 会随说话刷新，final 后 `partial:false`；assistant 的 `say` 文本流式 partial，最后 `partial:false`（同一个 id）。
- `action`: `{"type":"action","id":"act1","command":"click 640 360","verb":"click","status":"running"|"done"|"failed"|"skipped","detail":"...","ts":0}`。
- `overlay`: `{"type":"overlay","op":{...}}`，坐标=主屏物理像素。op：
  - `{"op":"pen"|"marker","points":[[x,y],...],"color":"coral|rose|amber|gold|sky|mint|violet|white|ink","width":4,"ttl":60000}`
  - `{"op":"circle","cx":..,"cy":..,"r":..,"color":"sky","width":5,"ttl":60000}`
  - `{"op":"ellipse","cx":..,"cy":..,"rx":..,"ry":..,"angle":0,"color":"sky","width":5,"ttl":60000}`
  - `{"op":"label","x":..,"y":..,"text":"...","color":"ink","bg":true,"ttl":60000}`
  - `{"op":"caption","text":"...","ttl":6000}`
  - `{"op":"clear"}`
  - `{"op":"cursor","x":..,"y":..,"kind":"move"|"click"|"double"|"right"|"drag","down":false}`（点击类在指针动作执行时发送）
- `approval`: `{"type":"approval","id":"ap1","title":"需要你确认","message":"向 某商户 支付 ¥95？","detail":"...","ts":0}`。
- `config`: `{"type":"config","config":{publicConfig}}`（`hello` 后与每次 set_config 后发送）。
- `history`: `{"type":"history","items":[{"id":"...","title":"...","createdAt":0,"updatedAt":0,"status":"done"|"stopped"|"failed","steps":3,"userText":"...","assistantText":"..."}]}`。
- `history_detail`: `{"type":"history_detail","session":{...},"messages":[{"role":"user"|"assistant","text":"...","ts":0}],"actions":[{"command":"...","status":"done","detail":"","ts":0}]}`。
- `memory`: `{"type":"memory","items":[{"id":1,"text":"...","kind":"fact","createdAt":0}]}`。
- `audio`: `{"type":"audio","level":0.0,"speaking":false}`（约 15Hz，仅语音开启时）。
- `voice`: `{"type":"voice","enabled":true,"asrReady":true,"mode":"local","downloading":null|{"file":"model.int8.onnx","progress":0.42},"error":null}`。
- `test_result`: `{"type":"test_result","ok":true,"message":"连接成功（1234 ms）"}`。
- `notice`: `{"type":"notice","level":"info"|"warn"|"error","message":"..."}`。
- `error`: `{"type":"error","message":"...","fatal":false}`。
- `pong`: `{"type":"pong","t":0}`。

### 客户端 → 服务器

- `{"type":"user_text","text":"帮我..."}`：发送用户指令（运行中=转向注入）。
- `{"type":"stop"}`：立即停止当前任务/审批（state→idle）。
- `{"type":"approval_response","id":"ap1","allow":true|false}`。
- `{"type":"set_config","patch":{"llm":{"baseUrl":"...","model":"...","apiKey":"..."},"voice":{...},"brain":{...},"appearance":{...},"shortcut":{...},"overlay":{...}}}`：部分更新；`apiKey` 空字符串/缺省=不改，`"__clear__"` 可清除。更新后回 `config` + `voice`；若正在运行，下一轮生效。
- `{"type":"get_config"}`、`{"type":"get_history","limit":30}`、`{"type":"get_history_detail","id":"..."}`、`{"type":"clear_history"}`、`{"type":"get_memory"}`、`{"type":"clear_memory"}`、`{"type":"delete_memory","id":1}`、`{"type":"test_llm","baseUrl?","model?","apiKey?"}`（未给值用当前配置）。
- `{"type":"ping","t":0}` → `pong`。
- `{"type":"shutdown"}`（测试/退出用）。

### publicConfig 结构

```json
{
  "llm": {"baseUrl":"...","model":"...","apiKeySet":true,"timeoutS":120},
  "voice": {"enabled":true,"asrMode":"local","language":"","asrEndpoint":"...","asrModel":"...","asrKeySet":false},
  "brain": {"screenMaxEdge":1280,"jpegQuality":72,"maxSteps":50,"reflection":true,
            "inactivityLockS":600},
  "appearance": {"theme":"auto","position":"top"},
  "shortcut": {"toggle":"Alt+Space"},
  "overlay": {"ttl":60000}
}
```
`theme`: auto|dark|light；`position`: top|bottom（浮条吸顶/吸底）。

## 4. 动作 DSL（模型输出，每行一个，纯文本）

```
say "简短中文回复…"                      # 显示在浮条/回复卡片
open_app "记事本"                          # ShellExecute / 已知别名
open_url "https://..."
move X Y | click X Y [left|right|middle] | double_click X Y | right_click X Y
drag X1 Y1 X2 Y2 | scroll X Y DX DY | type "文本" | press KEY | hotkey ctrl+c
wait 500 | done "简短总结" | noop | escalate "原因"
ask "需要用户点击允许的动作描述"           # 暂停等待前端点击；允许后执行下一行动作；拒绝则继续推理
run_bash "命令"                            # 仅 slow planner：在会话数据目录执行 cmd.exe
recall_history "关键词"                    # 仅 slow planner：检索历史
remember "事实" | recall "关键词"
pen X1 Y1 X2 Y2 ... [color=...] [width=N] [ttl=MS]
marker X1 Y1 X2 Y2 ... [color=...] [width=N] [ttl=MS]
circle CX CY R color=sky [width=N] [ttl=MS]       # 有 color= → overlay；无 → 鼠标拖拽
ellipse CX CY RX RY [ANGLE] color=sky [width=N] [ttl=MS]
label X Y "文字" [color=...] [bg=on|off] [ttl=MS]
caption "字幕" [ttl=MS]
clear
stroke X1 Y1 X2 Y2 X3 Y3 ...              # 应用内鼠标拖拽（无 color=）
```

坐标规则：模型给出的 X/Y 是**最近一张截图像素坐标**（`0..W, 0..H`，提示词里会附 `Screenshot: WxH`），执行器按缩放映射回主屏物理像素。overlay 的坐标由后端转换为主屏物理像素后再发。

颜色：`coral, rose, amber, gold, sky, mint, violet, white, ink`（coral 默认 pen，amber 默认 marker，sky 默认 circle/ellipse，ink 默认 label）。

## 5. 轮次语义

- 收到 `user_text` 或语音 final：若空闲 → 开始新会话/新回合（新 session 写入历史；标题取用户文本前 60 字）；若正在运行 → 作为转向输入在下一步注入（不取消当前动作）；`stop` 后忽略旧回合的迟到返回。
- Fast loop：每一步都是 `messages + 截图` → 模型输出若干行。允许 `say`/overlay/caption/`ask` 与**最多一个** UI 动作同批；有 UI 动作则执行并抓新截图进入下一步；`done`/`noop` → 进入 slow reflect（若 reflection 开启）否则结束；`escalate` → 直接 slow reflect。
- Slow reflect：用相同消息历史 + 最新截图，要求只输出 JSON。`task_completed=false, should_continue=true, next_action_plan="..."`：若 plan 以 `run_bash`/`recall_history`/`remember`/`recall` 开头 → 直接执行工具并把结果作为 `Planner tool result` 追加后再 reflect（最多 8 次）；否则把 plan 作为 `Planner next step:` 注入，回到 fast loop 继续（步数累计）。`should_continue=false` 则结束并在有 `say` 时发回复。
- 结束后：保存历史；自动记忆提取（异步一次 LLM 调用，最多 3 条，失败静默）；`winsound.MessageBeep`；state→idle。
- 错误处理：LLM 超时/网络错误 → 重试 1 次后发 `error` + 中文 `notice`，state→idle，历史状态 failed。连续动作失败 5 次 → 暂停并 `notice`。达到 max_steps → `notice` 并进入 reflect/结束。
- 审批：`ask` 之后的动作在用户点击"允许"后执行；拒绝则向模型注入 `User declined the action.`，模型继续/结束。审批时 `working` 暂停计时？不锁定；120s 超时 auto-deny。

## 6. 前端 UI 规格（全中文）

视觉（Opensky/MiniSkydive 风格，Dark-first）：
- 玻璃药丸：圆角 26px，宽 392，高 52；背景 `linear-gradient(180deg, rgba(34,54,95,.95), rgba(16,28,58,.96))`，1px 内描边 `rgba(140,180,255,.28)`，外投影 `0 12px 32px rgba(0,0,0,.35)`，文字 #eef4ff，次要 #9fb0cf，强调蓝 #3b9dff，冰蓝 #7fe3ff，停止红 #ff8d85。字体 `"Segoe UI Variable","Microsoft YaHei UI","PingFang SC",system-ui,sans-serif`。
- 左：品牌圆点（Reskydive 图标/蓝色发光球，工作/聆听时呼吸动画）；中：输入框（透明，占位文字 `问 Reskydive，或者直接说话…`）；右：当有内容时显示 麦克风按钮 / 停止按钮（红圈方块）/ 设置齿轮（hover 或 sheet 展开时）。**默认收起态只显示药丸，不显示侧栏/页面。**
- 聆听态：药丸内显示 5~7 根音频波形竖条（用 `audio.level` 实时驱动，静默时低幅呼吸）+ 实时 partial 文本（超出省略）或 `正在聆听…`；右侧停止按钮。
- 工作态：左侧小 spinner，中间显示动作中文描述（如 `正在点击…`、`正在输入…`、`正在思考…`、`正在打开应用…`、`正在截屏…`）+ 可隐藏的次级文字；右侧停止按钮。动作流式 `action` 事件可显示最近 1 条。
- 回复：收到 assistant final transcript 后自动展开 reply sheet（宽 392，顶行含 logo + `继续追问…` 输入 + 麦克风图标，正文显示回复，带 `×` 收起或 Esc 收起）。
- 审批：sheet 标题 `需要你确认`，正文 message（+ 可选 detail），两个按钮 `不允许`（次要灰）/ `允许`（白色主按钮），底部小字 `请点击“允许”继续。语音不能代替这个确认。`。必须鼠标点击按钮才发 `approval_response`；**不接受键盘 Enter/语音批准**。
- 设置 sheet（v0.4.2 Opensky 风格）：400px 深蓝玻璃弹层，主页面为 8 行纯列表（无图标无副标题：你的 AI / 语音 / 思考 / 外观 / 快捷键 / 记忆 / 历史记录 / 更多，文字 15px 为主、行高 50px、hover 填充、右侧 chevron，顶部有「问 Reskydive」输入条 + 品牌图标 + 收起按钮）；子页顶部为圆角返回按钮（drag 区域）、居中标题与收起按钮；页面切换 320ms 淡入上浮/位移，浮条高度随内容 280ms easeOutQuint 缓动；浮条窗口高度包含 `.rd-app` 上下留白，保证底部圆角与最后一行内容不被裁切；顶层浮条 / 弹层 / 提示条不使用外阴影（透明窗口会把外阴影裁切成方形虚影）。AI 页：10 个带官方 / 品牌图标的平台按钮（GPT / Gemini / Claude / DeepSeek / Kimi / Qwen / GLM / OpenCode / OpenRouter / TrustedRouter，只显示模型名）、接口地址/模型/超时（仅超时带说明）/API Key（无占位符，掩码显示，显隐切换）、测试连接、保存并生效。
  - `你的 AI`：Base URL、模型、API Key（password，无预设值与占位文字，已配置时留空保持不变）、`测试连接`（发 test_llm，显示结果）、`保存并生效`；10 个平台快捷入口按钮点按另开浏览器前往获取 API Key。
  - `语音`：开关 `启用语音`（说明：关闭后可打字输入）、识别方式 `离线识别`/`在线识别`（远程时显示语音接口地址 / 语音模型 / 语音 API Key / 超时）、识别语言 `自动（中文 / English）/ 中文 / English`、当前状态（语音已开启 / 已关闭 + 详情；离线识别直接显示模型名 SenseVoice-Small，在线识别就绪时显示“在线识别已就绪”、加载中显示“正在加载语音模型…”）。
  - `思考`：`结束前反思验证` 开关、`最多步数`、`屏幕边长`（每项带原有说明文字）。
  - `外观`：主题 `跟随系统/深色/浅色`、浮条位置 `顶部/底部`（两行均无说明；“提示”改为“注”）。
  - `快捷键`：`显示 / 隐藏浮条` 当前快捷键（被占用时额外显示 `原快捷键`），底部保留分两行的 Esc 说明（不含“空闲时隐藏浮条”）。
  - `记忆`：`Reskydive 记住的事` + 两行说明（记住关于你和电脑的长期信息，比如常用命令、操作对象和习惯。这不会保存密码，密钥和验证码。）+ 最近 5 条记忆（可逐条删除）+ `清空记忆`（清空后不可恢复）。
  - `历史记录` → 历史列表：条目显示标题/时间/状态（✓/⚠），点击看详情（消息+动作），`返回`、`清空历史`（列表底部无“清空后不可恢复”小字）。
  - `更多`：`本机数据目录`、`项目主页`、`重新进入首次启动引导`、`退出 Reskydive`、副标题 `智能语音助手`，版本 `0.4.4`。
- 首次启动（以及每个新版本首次启动）：先打开 6 步引导窗口（`#/onboarding`）；完成后打开浮条。未完成时关闭引导窗口即退出应用，不残留进程。引导页的 API Key 掩码/显示切换、测试连接与保存持久化到后端 config 与 userData settings（`onboardingDone` + `onboardingVersion` = 当前版本）；版本不一致时重新展示引导。
- 重新进入引导：设置 → 更多 → `重新进入首次启动引导` 隐藏浮条并打开 `#/onboarding`（表单默认留空，不预填当前配置）；完成后或关闭窗口回到设置页。引导页底部左侧在步骤 1 之后显示 `返回` 按钮（与右侧 `继续` 同样式），步骤 1 不显示；点击返回上一步并保留已填内容，返回后需重新测试连接。引导页三个输入框支持鼠标选区，右键弹出撤销 / 重做 / 剪切 / 复制 / 粘贴 / 全选菜单（仅引导窗口启用，不改动浮条输入框）。
- 托盘、窗口标题、所有提示/错误/状态文本均为中文。
- 主题：`auto`（默认，跟随 `prefers-color-scheme`）、`dark` 与 `light`（浅色玻璃，白/淡蓝）。后端 `appearance.theme` 改变时主进程通知 renderer。

Overlay 绘制：
- 全屏 canvas，大小=主屏物理像素（或 CSS px × dpr；坐标换算 `css = physical / window.devicePixelRatio`）；`position:fixed; inset:0; pointer-events:none`。
- pen：圆头折线（相邻点二次贝塞尔平滑），默认 width 6、颜色珊瑚红；marker：半透明宽笔（默认 width 18, alpha .32, amber）；circle/ellipse：描边（默认 width 5, sky；angle 度）；label：屏幕坐标处圆角小标签（背景浅色或深色胶囊）；caption：底部居中深色玻璃胶囊，超 6s 淡出；ttl 到期淡出；`clear` 立即清空全部并取消后续动画。
- cursor：AI 光标（发光圆点+白边）以 ~140ms 缓动移动到 (x,y)；`kind:click/double/right` 到达后产生涟漪；drag 时显示按下态。保持轻量 60fps requestAnimationFrame。
- 不显示任何可点击控件；`focusable:false`。

Electron IPC/预加载 API（`window.reskydive`）可自行设计但需覆盖：
`bootstrap()` → `{version, backend, shortcut, shortcutRegistered, smoke:{view,theme}|null, appearance, onboardingDone, dataDir?`；
事件订阅：`onState, onTranscript, onAction, onApproval, onOverlay, onConfig, onHistory, onHistoryDetail, onMemory, onAudio, onVoice, onError, onNotice, onTestResult, onOnboardingDone`（主进程收到 WS 后转发；overlay 窗口只收 `onOverlay`）；
命令：`sendUserText(text), stop(), respondApproval(id, allow), setConfig(patch), getConfig(), getHistory(limit?), getHistoryDetail(id), clearHistory(), getMemory(), clearMemory(), deleteMemory(id), testLlm(payload?), ping(), completeOnboarding(payload)`；窗口：`resizeBar(height), hideBar(), openDataDir(), openExternal(url), quitApp(), showOnboarding(), dismissOnboarding()`。
窗口拖动用 CSS `-webkit-app-region: drag`（按钮/输入框 `no-drag`）。Esc（浮条聚焦时）：有审批→不允许；sheet 展开→收起；任务中→stop；否则隐藏浮条。

## 7. 验收与交付

- `pnpm run typecheck`（新增脚本：`tsc --noEmit` + `tsc -p electron/tsconfig.json --noEmit`? 以现有方式为准）与 `pnpm run build` 通过。
- `pnpm run smoke`：重写 smoke 用例为浮条视图截图（`idle, listening, working, reply, approval, settings, history`；主题 dark，选项加 `idle-light`）；输出到 `docs/screenshots/`；payload 保持 `__SMOKE__` + `ok/connected/backendPid/shortcut/shortcutRegistered/file`，退出码 0、后端进程退出、connected 为 true。smoke 时设置 `RESKYDIVE_DISABLE_VOICE=1`、`RESKYDIVE_DATA_DIR=<smokeDir>/data` 隔离数据；smoke 视图通过 bootstrap 的 `smoke.view` 注入演示状态，不依赖真实 LLM。
- 后端：`backend/tests/` 单元测试覆盖 DSL 解析、坐标映射、agent 用假 LLM 的多步循环/审批/停止/反射；`uv pip install -r requirements.txt` 可装；`pnpm run backend:bundle` PyInstaller 打包成功（含 sherpa_onnx/sounddevice 等隐藏依赖）。
- 不得修改工作区外文件（除 brain 自身数据目录 `%LOCALAPPDATA%\Reskydive` 和 Electron userData）；不在桌面写文件；不把 key 写进仓库。
- 现有 `README.md`/`electron-builder.yml`/`scripts/build-backend.mjs` 等可在各自写范围内适配（ui 代理负责 scripts/smoke.mjs + electron + src + index.html；brain 代理负责 backend/** 与 scripts/build-backend.mjs；其他由 lead 整合）。
