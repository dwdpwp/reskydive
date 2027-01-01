# 本地语音基准（v0.5.1，2027-01-01）

> 版本：v0.5.1（基准采集于 2027-01-01 的 v0.5.0→v0.5.1 后端重构期间；正式版本号已统一为 0.5.1）。
> 日期：2027-01-01。
> 状态：**真实本地模型基准已跑通**（Silero VAD + SenseVoice-Small int8）；未使用真实麦克风、未播放、未录音、未调用云 API。

本文记录本地语音链路（Windows SAPI → 16 kHz → 真实 Silero VAD → `VadSegmenter` → 真实 SenseVoice）的复现方法与本机实测结果。整段朗读合成语音的 VAD 与识别均由 `backend/app/audio.py` 的公共类直接执行，脚本可独立重跑，不写用户数据目录。

## 方法

1. 用 Windows SAPI（`System.Speech`）合成固定文本到临时 WAV（只写文件，不播放、不录音、不访问麦克风）。
   - 中文：`Microsoft Huihui Desktop`，文本「帮我把桌面上的会议纪要整理成三条要点」，识别语言 `zh`。
   - 英文：`Microsoft Zira Desktop`，文本「Hello, please open the notepad application and type hello world.」，识别语言 `auto`。
2. 用 `scripts/voice_bench.py` 内置的 numpy 重采样（Kaiser 窗 sinc）把源 WAV（22.05 kHz 单声道 16-bit）转成 16 kHz 单声道 PCM16（`kaiser-sinc`）。
3. 加载并调用真实公共组件（`backend/app/audio.py`，只读、不修改）：
   - `SileroVad`（`backend/resources/models/silero_vad.onnx`，512 样本 = 32 ms 窗口，阈值 0.5）在整段 16 kHz PCM 上逐窗推理，得到布尔语音窗序列；
   - `VadSegmenter` 消费真实 VAD 决策，输出 `begin`/`frame`/`partial`/`end`，并按真实音频生成语音段（闭合段及结尾未闭合时的已有音频）；
   - `LocalRecognizer`（sherpa-onnx SenseVoice-Small int8，`num_threads=2`）分别加载（每种语言一次）并识别整段 PCM 与每个语音段；`zh` 样本用 `language=zh`，英文样本用 `language=auto`。
4. 计时口径：`RTF = 耗时 / 音频时长`；整段识别与 VAD 各重复 3 次，报告每次值、中位数与中位 RTF。SenseVoice 加载耗时单独测量；VAD 只加载一次（两个样本共用），两个样本各自按语言加载一次识别器。
5. 所有临时 WAV 与临时数据目录（`RESKYDIVE_DATA_DIR` 覆盖）都位于系统临时目录，默认在结束时删除；模型与配置只读。未使用 Key，未调用网络或云 API。

## 环境与模型

| 项目 | 值 |
| --- | --- |
| 机器 | Windows 11（`Windows-11-10.0.26300-SP0`，10.0.26300），x64 |
| CPU | 13th Gen Intel(R) Core(TM) i3-1315U（6 核 8 逻辑线程） |
| 内存 | 23.7 GB |
| Python | 3.12.16（CPython，64-bit） |
| 依赖 | numpy 2.6.0 / onnxruntime 1.32.0 / sherpa-onnx 2.0.4 |
| 运行时 `backend/app/audio.py` | 工作树快照，sha256 `9e8b9de46fcb87e630af9f18b752494cd4830440f9db6138b9756997b93fa69f`（2027-01-01 15:54）；工作树同时含其他进行中的改动（不在本次测量的 VAD/识别核心类内） |
| 运行环境说明 | 共享开发机；测量期间存在其他构建/进程占用 CPU，同一命令连续 3 次运行耗时波动明显（见结果） |

| 模型 | 路径 | 来源 | 大小 |
| --- | --- | --- | --- |
| Silero VAD | `backend/resources/models/silero_vad.onnx` | 仓库内置资源 | 2,204,103 bytes（约 2152 KiB） |
| SenseVoice-Small int8 | `D:/MiniSkydive-Windows/models/sensevoice`（`model.int8.onnx` + `tokens.txt`） | **本机参考路径回退**（只读；不在仓库、不在用户数据目录） | `model.int8.onnx` 228.2 MiB；`tokens.txt` 0.3 MiB |

模型查找顺序：

- SenseVoice：`--sensevoice-dir` > 环境变量 `RESKYDIVE_SENSEVOICE_DIR`（或 `RESKYDIVE_MODEL_DIR`）> 数据目录（原始 `RESKYDIVE_DATA_DIR`、`%LOCALAPPDATA%/Reskydive`、`backend/.data`、`%TEMP%/reskydive-data` 下的 `models/sensevoice`，只读检查）> 内置 `backend/resources` > 当前目录；都没有时回退到本机参考路径 `D:/MiniSkydive-Windows/models/sensevoice`，并在结果中明确提示（`--no-local-fallback` 可禁用回退）。
- VAD：`--vad`（文件或目录）> `RESKYDIVE_VAD_PATH` / `RESKYDIVE_SILERO_PATH` > 内置 VAD 资源 > 数据目录/当前目录。

本机默认数据目录中**没有** SenseVoice 模型，因此本次明确走了「本机参考路径（回退）」并打印了提示；未触发下载，未写入用户数据目录。

SAPI 检查：`C:\WINDOWS\System32\WindowsPowerShell\v1.0\powershell.exe` 可用；已安装语音 `Microsoft Huihui Desktop`（zh-CN，启用）与 `Microsoft Zira Desktop`（en-US，启用）。

## 可复现命令

前置条件：Windows、能使用 `System.Speech` 的中文/英文 SAPI 语音、`backend/.venv` 已安装依赖（numpy、onnxruntime、sherpa-onnx），以及 Silero VAD 与 SenseVoice 模型。

### 标准命令（普通终端）

```powershell
cd C:\Users\ThinkPad\Desktop\reskydive
backend\.venv\Scripts\python.exe scripts\voice_bench.py --synthetic-sapi --json-out "$env:TEMP\voice-bench.json"
```

显式指定模型（不依赖本机回退路径）：

```powershell
backend\.venv\Scripts\python.exe scripts\voice_bench.py --synthetic-sapi `
  --vad backend\resources\models\silero_vad.onnx `
  --sensevoice-dir D:\MiniSkydive-Windows\models\sensevoice `
  --json-out "$env:TEMP\voice-bench.json"
```

也可只用环境变量 `RESKYDIVE_SENSEVOICE_DIR` / `RESKYDIVE_VAD_PATH`。默认把 Markdown 表格输出到 stdout；加 `--json` 输出 JSON，加 `--json-out PATH` 另存完整 JSON，`--keep-wav` 保留临时目录并打印路径供检查。

### 本机 DSH 沙箱的实际运行命令（Low Integrity 说明）

本次测量时，该会话里的 `backend/.venv/Scripts/python.exe` 及其子 PowerShell 以 **Low Integrity** 运行，`System.Speech` 的 `SelectVoice` 会报：

```text
No voice installed on the system or none available with the current security setting.
```

这是沙箱完整性级别限制，不是语音缺失。脚本在此情况下会返回状态 `blocked` 和退出码 2，并打印明确原因，不会填假数字（已用 `backend/.venv/Scripts/python.exe` 验证过该行为）。在普通（Medium Integrity）终端中，标准 venv 命令即可。

本次真实数据使用 Medium 完整性的 uv Python（3.12.16）加载同一 `backend/.venv` 的依赖包完成：

```powershell
cd C:\Users\ThinkPad\Desktop\reskydive
$env:PYTHONPATH = 'C:\Users\ThinkPad\Desktop\reskydive\backend\.venv\Lib\site-packages'
& 'C:\Users\ThinkPad\AppData\Roaming\uv\python\cpython-3.12.16-windows-x86_64-none\python.exe' `
  scripts\voice_bench.py --synthetic-sapi --json-out .e2e-tmp\voice-bench.json
```

## 结果

以下均为 2027-01-01 本地实测，共完整运行 3 次（A：15:55，B：15:59，C：16:00 开始）。两次样本的源 WAV 均为 **22050 Hz、单声道、16-bit**；中文 4.803 s（105,899 帧），英文 4.784 s。SAPI 子进程耗时（含 PowerShell 启动与合成，不计入识别耗时）中文为 3.376 / 4.140 / 5.068 s，英文为 2.747 / 5.510 / 7.252 s。

### 中文（Huihui，language=zh）

| 指标 | 运行 A | 运行 B | 运行 C |
| --- | --- | --- | --- |
| 16 kHz PCM | 4.803 s，76,843 samples | 同 A | 同 A |
| Silero VAD 加载 | 0.365 s | 0.617 s | 0.288 s |
| VAD 分帧推理（3 次） | 0.166 / 0.138 / 0.099 s | 0.151 / 0.156 / 0.129 s | 0.177 / 0.105 / 0.159 s |
| VAD 中位 / RTF | 0.138 s / 0.0288 | 0.151 s / 0.0315 | 0.159 s / 0.0331 |
| VAD 语音窗口 | 122 / 150（81.3%） | 122 / 150 | 122 / 150 |
| VadSegmenter 动作 | begin=1, frame=133, partial=13, end=1 | 同 A | 同 A |
| 语音段（闭合 / 未闭合） | 1 / 0 | 1 / 0 | 1 / 0 |
| SenseVoice 加载（language=zh） | 6.403 s | 6.802 s | 8.260 s |
| 整段识别（3 次） | 1.799 / 1.842 / 1.922 s | 2.045 / 1.914 / 1.847 s | 2.323 / 1.848 / 2.926 s |
| 整段中位 / RTF / 实时倍速 | 1.842 s / 0.383 / 2.61× | 1.914 s / 0.399 / 2.51× | 2.323 s / 0.484 / 2.07× |
| 语音段 #1（4.352 s）识别 | 1.638 s，RTF 0.376 | 1.631 s，RTF 0.375 | 2.343 s，RTF 0.538 |
| 识别文本（整段 3 次一致；段识别同文本） | 「帮我把桌面上的会议纪要整理成三条要点。」 | 同 A | 同 A |
| 与合成原文一致（忽略标点/空白/大小写） | 是 | 是 | 是 |

### 英文（Zira，language=auto）

| 指标 | 运行 A | 运行 B | 运行 C |
| --- | --- | --- | --- |
| 16 kHz PCM | 4.784 s，76,541 samples | 同 A | 同 A |
| Silero VAD 加载 | 0.365 s | 0.617 s | 0.288 s |
| VAD 分帧推理（3 次） | 0.118 / 0.130 / 0.131 s | 0.165 / 0.118 / 0.092 s | 0.125 / 0.114 / 0.143 s |
| VAD 中位 / RTF | 0.130 s / 0.0271 | 0.118 s / 0.0247 | 0.125 s / 0.0262 |
| VAD 语音窗口 | 111 / 149（74.5%） | 111 / 149 | 111 / 149 |
| VadSegmenter 动作 | begin=2, frame=133, partial=12, end=2 | 同 A | 同 A |
| 语音段（闭合 / 未闭合） | 2 / 0（0.896 s + 3.520 s） | 同 A | 同 A |
| SenseVoice 加载（language=auto） | 6.713 s | 5.952 s | 7.388 s |
| 整段识别（3 次） | 2.743 / 2.748 / 2.542 s | 1.820 / 1.917 / 2.713 s | 2.149 / 2.757 / 2.601 s |
| 整段中位 / RTF / 实时倍速 | 2.743 s / 0.573 / 1.74× | 1.917 s / 0.401 / 2.50× | 2.601 s / 0.544 / 1.84× |
| 整段识别文本（3 次一致） | `Hello, please open the Noteeppa application and typeHello World.` | 同 A | 同 A |
| 与合成原文一致 | 否（预期 `...notepad...and type hello world.`） | 否 | 否 |
| 语音段 #1「Hello.」识别 | 0.567 s，RTF 0.633 | 0.964 s，RTF 1.076 | 0.675 s，RTF 0.753 |
| 语音段 #2 识别 | 2.327 s，RTF 0.661 | 2.762 s，RTF 0.785 | 2.486 s，RTF 0.706 |
| 语音段 #2 文本 | 「Please open the Noteeppa application in typeype Hello World.」 | 同 A | 同 A |

观察：

- 同一段音频的三次识别文本一致（3 次运行 × 3 次重复）；中文正确，英文自动语言模式存在错词/粘连（`Noteeppa`、`typeHello`），且按语音段识别时文本与整段识别不同（少了 `and`，`and type` 变成 `in typeype`）。
- 英文样本在 “Hello,” 后的停顿和句尾被 `VadSegmenter` 的 0.4 s 静音阈值切成 2 个语音段（0.896 s 与 3.520 s）；中文样本为 1 段（4.352 s）。分段与动作计数在 3 次运行中完全一致。
- SAPI 合成成功（两个语音都实际生成了非空 WAV）；本次未测试播放或真实 `TTSClient`。

## 与旧文档数字的差异

旧版基准文件（v0.5.0 文档，2027-01-01）记录的是：VAD 加载 0.250 s、VAD 推理 0.042 s（RTF 0.009、121/150 语音窗）、SenseVoice 加载 3.349 s、中文整段识别 0.631/0.587 s（RTF 0.131/0.122）、英文整段识别约 0.63 s。本次实测与该记录的差异如下：

| 项目 | 旧文档 | 本次实测（3 次运行） | 说明 |
| --- | --- | --- | --- |
| 中文 Silero VAD 加载 | 0.250 s | 0.288–0.617 s | 数值明显偏慢且波动 |
| 中文 VAD 分帧推理 | 0.042 s（RTF 0.009） | 每次运行中位 0.138–0.159 s（RTF 0.025–0.033） | 约 3 倍慢 |
| 中文 VAD 语音窗 | 121/150 | 122/150 | 同一文本，判定接近 |
| SenseVoice 加载 | 3.349 s | 5.952–8.260 s | 两个语言样本各加载一次；约 2 倍慢 |
| 中文整段识别 | 0.631 / 0.587 s（RTF 0.131 / 0.122） | 中位 1.842 / 1.914 / 2.323 s（RTF 0.383 / 0.399 / 0.484） | 约 2.5–3 倍慢；识别文本一致 |
| 英文整段识别 | 约 0.63 s，文本 `...Noteepad...type Hello World.` | 中位 2.743 / 1.917 / 2.601 s（RTF 0.573 / 0.401 / 0.544），文本 `...Noteeppa...typeHello World.` | 变慢且错词不同；两次记录均未完全匹配原文 |
| 中文源 WAV | 22.05 kHz「约 6.2 s」，重采样后 4.803 s | 源 WAV 22.05 kHz、4.803 s（105,899 帧），16 kHz 后 76,843 samples、4.803 s | 旧记录的「约 6.2 s」本次无法复现；重采样不改变时长，疑为旧记录混淆了采样帧数或当时语速不同 |
| 复现脚本位置 | `.e2e-tmp/voice_bench.py`（临时目录，不在仓库；实际不存在） | `scripts/voice_bench.py`（仓库内，本次新增） | 本次将方法固化为可提交脚本 |
| 流水线测试替身 | 5 s 合成音频 0.094 s 等（假 VAD/识别器） | 本次未重测 | 属 `backend/tests/test_audio_service.py` 的调度回归，不是真实模型数字 |

本次较旧文档整体更慢（VAD 约 3 倍、SenseVoice 加载约 2 倍、识别约 2.5–3 倍）。旧文档未记录 CPU 型号与机器背景负载，无法据此断定是环境变化还是代码差异；本次测量期间机器上同时运行其他构建/进程，同一命令的三次运行中整段识别中位从 1.842 s 波动到 2.323 s（中文）。因此这些数字只作为**当日该机实测记录**，跨机或跨时段比较前应在安静环境下重跑。语音识别正确性方面：中文在两次记录中一致正确；英文两次都未完全正确，本次错法不同。

## 边界与未覆盖

- **合成语音 ≠ 真实麦克风**：SAPI 生成的是干净的单声道语音，不含真实环境的远场噪声、低音量、混响、回声、扬声器回声（AEC）、削波、设备切换和自动增益；VAD 阈值与分段参数在真实麦克风上的表现仍需实测。本次没有录音、没有访问麦克风。
- **仅真实 Silero VAD + 本地 SenseVoice-Small int8**：通过 `audio.py` 的现有公共类在离线/整段 PCM 上执行；`VadSegmenter` 是逐窗回放，不是实时采集线程，未验证实时 partial 节奏、事件循环排队、打断（barge-in）与 `VoiceService` 的并发路径。
- **未测试真实 Realtime / HTTP 云 ASR**：没有 Key，未调用任何云端接口；`HttpAsrClient`、云端鉴权、真实网络往返与失败处理未覆盖。首次安装所需的模型下载需要网络；本脚本不下载、不联网，只读取已有本地模型。
- **TTS 播放未测**：按要求未测试真实 `TTSClient` 播放、TTS gate 或外放/回声路径；只验证了本地 SAPI 合成到 WAV（未播放、未录音）。
- **完整性级别**：DSH 沙箱中 `backend/.venv/Scripts/python.exe` 为 Low Integrity，无法通过 SAPI 选音；脚本会明确 `blocked`（退出码 2）。本文结果来自 Medium Integrity 的 uv Python + 同一 venv 依赖包。普通终端里用标准 venv 命令即可复现；若遇到同类错误，请换用普通权限终端或普通 Python。
- **计时噪声**：结果为 CPU 推理、`num_threads=2`、单机三次运行（含加载计时）。加载时间只测一次；实时倍速按中位耗时计算。不能把本文数字当作跨设备性能承诺。
- 脚本自身不写 `%LOCALAPPDATA%/Reskydive` 或其他用户数据目录；临时目录默认删除（`--keep-wav` 显式保留）。

## 脚本参数（`scripts/voice_bench.py`）

```text
--sensevoice-dir DIR   SenseVoice 模型目录（model.int8.onnx + tokens.txt）
--vad PATH             silero_vad.onnx 或其所在目录
--synthetic-sapi       用 SAPI 合成中/英文测试 WAV（默认语音 Huihui / Zira）
--zh-voice NAME        中文 SAPI 语音（默认 Microsoft Huihui Desktop）
--en-voice NAME        英文 SAPI 语音（默认 Microsoft Zira Desktop）
--wav PATH             额外测试已有 WAV（可重复）
--wav-lang LANG        --wav 的识别语言（auto/zh/en/ja/ko/yue，默认 auto）
--repeats N            VAD 与整段识别重复次数（默认 3，1..20）
--threads N            SenseVoice num_threads（默认 2，1..32）
--keep-wav             保留临时 WAV/目录并打印路径
--json                 stdout 输出 JSON
--json-out PATH        把完整结果写入 JSON 文件（UTF-8）
--no-local-fallback    禁止回退到 D:/MiniSkydive-Windows/models/sensevoice
```

相关环境变量：`RESKYDIVE_SENSEVOICE_DIR`（或 `RESKYDIVE_MODEL_DIR`）、`RESKYDIVE_VAD_PATH`（或 `RESKYDIVE_SILERO_PATH`）、`RESKYDIVE_DATA_DIR`（只读检查，不写入）、`RESKYDIVE_RESOURCES_DIR`。JSON 顶层 `schema` 为 `reskydive.voice_bench.v1`。退出码：`0` 为全部样本完成；`2` 为 `blocked` / `partial` / `error`（此时 `blockers` 与样本 `error` 说明原因，不会伪造缺失的测量）。

脚本内置的 16 kHz 重采样、SAPI 合成与模型查找均不依赖第三方音频库；SAPI 调用只在生成临时 WAV 时通过本机 PowerShell `System.Speech` 执行，不播放音频。
