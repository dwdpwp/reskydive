# Reskydive

Skydive 风格的 Windows 语音桌面代理（开源复刻）：在屏幕上悬浮一条玻璃质感的语音条，**你说一句话，它看着屏幕、移动光标、点击、输入、画标注，把电脑上的事替你做掉**。模型、语音、记忆与历史全部在你的本机进程里运行，界面只有一条浮条，没有侧边栏和聊天窗口。

当前版本：**v0.4.4**（语音优先电脑操作代理；在 v0.4.3 基础上仅修复外阴影、设置页底部裁切与文字遮挡，并更新语音 / 外观 / 快捷键 / 记忆 / 历史 / 更多页的指定文案，其余保持不变）

## 它是什么

- **语音优先**：按一下麦克风（或直接打字）说出任务，例如「把桌面上的会议纪要整理成三条要点」「帮我在浏览器里搜一下今天的新闻」「在屏幕上画一颗爱心」。
- **看着屏幕操作电脑**：每一步先截屏理解当前画面，再执行动作（点击、输入、拖动、滚动、快捷键、打开应用/网址），循环直到完成，最多 50 步。
- **画在屏幕上**：模型可以调用叠加层，用红笔 / 荧光笔在屏幕上画图、圈重点、写标注，文字提示条同步显示在屏幕底部。
- **说人话，也记得住**：回答直接显示在浮条上；任务结束自动总结可长期保留的记忆，系统设置与文件调整可跨任务复用。
- **安全可控**：模型在发送消息、提交表单、删除、支付等「对外或不可逆」动作前会先弹出确认卡片，只有点击按钮才算同意；随时可按 Esc 或点停止按钮中断。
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
- 首次双击 `Reskydive.exe`（以及每个新版本首次启动）打开 640×620 独立引导窗口（6 步）：欢迎 → 连接你的 AI 模型 → 语音 → 快捷键设置 → 安全保障 → 全部就绪；深蓝玻璃卡片 + 星点渐变 + 三层山脊背景，顶部步骤进度条，每步淡入上浮过渡；第二步接口地址 / 模型 / API Key 默认留空、不预填任何内容，输入框支持鼠标选区和右键撤销 / 重做 / 剪切 / 复制 / 粘贴 / 全选；完成状态按版本记录，版本升级后会再次展示引导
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

### 语音输入（本地优先）
- 点麦克风即开始连续聆听，浮条显示实时频谱与识别中的文字，说完停顿后自动提交
- 本地模式：`sherpa-onnx` Silero VAD 切句 + **SenseVoice-Small int8** 离线识别（中英日韩粤），模型首次使用时自动从 HF 镜像下载到 `%LOCALAPPDATA%\Reskydive\models\sensevoice`；本机已有 MiniSkydive 模型时也可直接复用
- 远端模式：兼容任意 OpenAI 风格 `/audio/transcriptions` 接口（默认 SiliconFlow `FunAudioLLM/SenseVoiceSmall`），填写接口与 Key 即可
- 语音识别失败、没有麦克风或未下载模型时，仍可完全用键盘打字使用；设置里会显示模型加载 / 下载进度

### 电脑操作
- 多显示器、DPI 感知的高质量截屏，发送给模型前缩放压缩，保护带宽
- 虚拟光标：缓动移动、点击、双击、右键、拖动（框选文字等）、滚轮、直接点击坐标或 UI 元素
- 输入：剪贴板粘贴保留中文 / Emoji（带 Unicode 兜底），支持常见快捷键（`hotkey`）
- 打开应用、网址、文件、文件夹；聚焦窗口（`focus`）
- 叠加层动作：`overlay pen / marker / circle / rect / arrow / label / underline / erase / clear`，几秒后自动淡出；`say` 显示底部字幕
- 结束前自检：模型在宣布完成前反思验证目标是否真的达成，必要时继续操作

### 记忆与历史
- 每次任务自动生成标题；完整保存用户 / 助手消息、每一步动作与截图，可在历史面板回看或清空
- 截图自动清理：总量超过 **1 GB** 或超过 **7 天** 自动删除最旧的
- 自动记忆：模型在任务完成后提取值得长期记住的事实、偏好、经验，可在设置中查看、逐条删除或全部清空

### 设置
- 设置页是接近 Opensky 的深蓝玻璃弹层：极简列表只有 8 个纯条目：**你的 AI、语音、思考、外观、快捷键、记忆、历史记录、更多**（无图标无副标题）；首页顶部是「问 Reskydive」输入条与品牌图标，子页顶部是圆角返回按钮与居中标题，页面切换带 240ms 上浮淡入，浮条高度变化带 210ms 缓动
- 你的 AI：OpenAI 兼容接口（8 个常见平台快捷按钮）、模型名、API Key（Electron `safeStorage` 加密保存，界面只显示「已保存」并提供显示/隐藏切换）、超时、测试连接
- 语音 / 思考 / 外观 / 快捷键 / 记忆 / 历史 / 更多，均为浮条内滑出的中文面板
- 更多：本机数据目录、GitHub 仓库链接、查看版本与退出

### 安全与隐私
- 本地服务只监听 `127.0.0.1` 随机端口，WebSocket 需要每次启动随机 token（`/health` 无需），带父进程看门狗
- 危险动作（发送、删除、支付、提交等）由模型按提示词规则先调用 `ask` 弹出确认卡片，语音与键盘无法替代点击；`Esc` 等同拒绝
- 连续 5 次操作失败自动暂停；单任务最多 50 步；闲置 10 分钟自动锁定浮条，点击浮条或按麦克风解锁
- 页面 CSP 严格限制外链，渲染层关闭 Node.js，所有能力经 preload 白名单 IPC
- 截屏中的浮条与叠加层不进入给模型的画面（`WDA_EXCLUDEFROMCAPTURE`），避免模型看到自己画的标注

## 环境要求

- Windows 10 / 11 x64（麦克风需要系统授权）
- 免安装使用：直接下载 zip / 安装包即可（内置 Python 大脑与 Silero VAD）
- 源码开发：Node.js 22+、pnpm 10+（实测 Node 26 / pnpm 12）、Python 3.12 + uv

## 下载与安装

当前 **v0.4.4** 已在本机构建（按作者要求，最终版在评审通过后再上传 GitHub Release）：

- 安装版：`release/Reskydive-Setup-0.4.4-x64.exe`
- 免安装版：`release/Reskydive-0.4.4-win-x64.zip`
- 源码：`git clone https://github.com/dwdpwp/reskydive.git`

更早版本（v0.3.0 / v0.2.1）仍可从 GitHub Releases 获取：

- 安装版：[Reskydive-Setup-0.3.0-x64.exe](https://github.com/dwdpwp/reskydive/releases/download/v0.3.0/Reskydive-Setup-0.3.0-x64.exe) / [Reskydive-Setup-0.2.1-x64.exe](https://github.com/dwdpwp/reskydive/releases/download/v0.2.1/Reskydive-Setup-0.2.1-x64.exe)
- 免安装版：[Reskydive-0.3.0-win-x64.zip](https://github.com/dwdpwp/reskydive/releases/download/v0.3.0/Reskydive-0.3.0-win-x64.zip) / [Reskydive-0.2.1-win-x64.zip](https://github.com/dwdpwp/reskydive/releases/download/v0.2.1/Reskydive-0.2.1-win-x64.zip)
- 发布说明：<https://github.com/dwdpwp/reskydive/releases>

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
| `pnpm run e2e` | 端到端测试（假模型脚本驱动，36 项断言：真实鼠标 / 键盘、设置分类、AI 设置、动作、审批、历史、退出、首次引导与升级后重放引导全流程） |
| `pnpm run e2e:real` | 真实模型端到端测试（需已配置 API Key；约 20 秒，16 项断言） |
| `pnpm run dist:zip` / `dist:installer` | 免安装 zip / NSIS 安装包 → `release/` |
| `pnpm run dist:dir` | 目录版 → `release/win-unpacked/` |

后端单元测试：

```bash
backend/.venv/Scripts/python.exe -m pip install pytest
backend/.venv/Scripts/python.exe -m pytest backend/tests -q
```

## 发布产物

```bash
pnpm run build
pnpm run backend:bundle
pnpm exec electron-builder --win nsis zip
```

输出到 `release/`：

| 文件 | 体积 | 说明 |
| --- | --- | --- |
| `Reskydive-Setup-0.4.4-x64.exe` | 约 183 MB | 安装版：可选安装目录，创建开始菜单 / 桌面快捷方式，带卸载器（未签名） |
| `Reskydive-0.4.4-win-x64.zip` | 约 215 MB | 免安装版：解压即可运行 |
| `win-unpacked/` | — | 未压缩目录版，调试用 |

安装包与 zip 内置 `reskydive-brain.exe`（约 75 MB）与 `resources/models/silero_vad.onnx`；SenseVoice 识别模型按需下载，不随安装包分发。构建所用命令：

```bash
pnpm exec electron-builder --win nsis zip
```

> 本机项目目录位于带低完整性标签的路径时，electron-builder 生成 NSIS 安装器需要在普通目录（如 `%TEMP%`）执行一次自解压步骤；如遇 `ERR_ELECTRON_BUILDER_CANNOT_EXECUTE`，把输出目录指向普通目录即可：`pnpm exec electron-builder --win nsis -c.directories.output=C:/Users/<you>/AppData/Local/Temp/rd-out`。

## 配置项

配置文件存放在 `%LOCALAPPDATA%\Reskydive\config.json`（可用环境变量 `RESKYDIVE_DATA_DIR` 覆盖数据目录），也可通过设置面板修改：

| 分组 | 字段 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `llm` | `baseUrl` / `model` | 空（引导或设置填写） | 任意 OpenAI 兼容接口；OpenCode Go 网关会自动带上会话头 |
| `llm` | `apiKey` / `timeoutS` | 空 / 120 | Key 使用 safeStorage 加密保存在数据目录 |
| `voice` | `enabled` / `asrMode` | true / `local` | `local`（SenseVoice）或 `remote`（OpenAI 风格转写接口） |
| `voice` | `language` / `asrEndpoint` / `asrKey` | 空（自动）/ 空 / 空 | 语音语言与远端语音配置 |
| `brain` | `screenMaxEdge` / `jpegQuality` | 1280 / 72 | 模型看到的截图长边与压缩质量 |
| `brain` | `maxSteps` / `reflection` | 50 / true | 单任务步数上限与结束前反思 |
| `brain` | `inactivityLockS` | 600 | 闲置自动锁定秒数 |
| `appearance` | `theme` / `position` | `dark` / `top` | 深色（默认）/ 浅色 / 跟随系统；顶部 / 底部 |
| `shortcut` | `toggle` | `Alt+Space` | 显隐浮条，可在设置中重新录制 |
| `overlay` | `ttl` | 60000 | 叠加层消失时间（毫秒） |

环境变量：`RESKYDIVE_LLM_API_KEY` / `RESKYDIVE_LLM_BASE_URL` / `RESKYDIVE_LLM_MODEL`、`RESKYDIVE_DATA_DIR`、`RESKYDIVE_DISABLE_VOICE=1`、`RESKYDIVE_SILERO_PATH`、`RESKYDIVE_SENSEVOICE_DIR`。

## 目录结构

```
backend/            Python 本地大脑（FastAPI + WebSocket + 语音 + 动作执行 + SQLite 历史/记忆）
  app/              server / agent / llm / audio / screen / actions / prompts / config / history
  tests/            单元测试（pytest）
  server_entry.py   PyInstaller 入口
electron/           Electron 主进程（浮条窗口、引导窗口、叠加层窗口、托盘、全局快捷键、IPC）
src/                React 界面（Bar、Onboarding 引导、Settings 设置、Approval、历史、样式）
scripts/            开发、构建、冒烟、E2E、打包脚本
assets/             应用与托盘图标
docs/               架构文档（ARCHITECTURE.md）与界面截图
```

## 开发与验证

- `pnpm run typecheck`：类型检查通过
- `pnpm run e2e`：假 LLM 脚本驱动，端到端验证真实鼠标点击聚焦输入框、真实键盘输入、设置命中与 8 个分类、AI 设置平台按钮与 Key 掩码、任务状态机 → 动作执行 → 审批 → 回复 → 历史 → 真实点击电源退出，以及独立进程的 6 步首次启动引导与升级后重放引导（36 项断言）
- `pnpm run e2e:real`：真实 `deepseek-v4.1-flash` 网关端到端，实测完成「在屏幕上画一颗红色爱心」：2 步完成，叠加层输出红色爱心，模型回复「已按要求在屏幕上用红色标注画出一个爱心，没有点击或输入任何内容。」（16 项断言；回复措辞由模型生成，每次可能略有不同）
- 驱动打包产物：`E2E_EXE="C:/path/Reskydive.exe" node scripts/e2e.mjs --mode real`（或 `--mode fake`），实际验证打包后的 `resources/brain/reskydive-brain.exe`、`silero_vad.onnx`、UI 全链路，以及 `RESKYDIVE_SHORTCUT_ROOT` 下自动写入的桌面 / 开始菜单快捷方式指向当前 exe
- 已实测（v0.4.4）：开发模式 fake 36/36（含引导页新版文案、空白输入框、升级后重放引导断言）、real 16/16；smoke 9/9；打包目录版 fake 38/38、real 18/18；发布 zip 解压到正常目录后 fake 38/38；安装包静默安装后 fake 38/38，桌面 / 开始菜单快捷方式正确指向安装目录中的 exe，卸载后快捷方式与安装目录已清理；后端单测 69/69；引导页输入框鼠标选区 / 右键菜单（复制、剪切、粘贴、撤销）经原生输入验证通过
- 单元测试：69 项后端测试全过（解析器、执行器、审批规则、语音分句、历史清理、服务协议等）

## 已知限制

- 仅支持 Windows 10 / 11 x64；测试环境为 Windows 11 + RTX 独显，纯 CPU 机器语音识别会更慢但可用
- 语音输入依赖本机麦克风；当前不提供语音播报（TTS），回答以文字显示
- 模型必须是支持视觉（多模态）的 OpenAI 兼容接口；默认推荐 `deepseek-v4.1-flash`
- 安装包未签名，首次运行可能触发 SmartScreen 提示；正式签名发布待后续版本
- 真实麦克风录音链路（Silero VAD + SenseVoice）未纳入自动化测试，首次使用请在设置里确认模型加载与频谱跳动

## 许可证

MIT，见 [LICENSE](LICENSE)。
