# 本机语音链路性能实测（v0.5.0，2027-01-01）

本文件记录对本地语音链路的真实模型测量，用于验证 v0.5.0 修复（本地模式采集/识别流水线）并给出性能基线。测试只读取本机已有模型与临时合成音频，不修改配置或仓库数据。

## 方法

1. 用 Windows SAPI 中文语音（Microsoft Huihui Desktop）合成：
   「帮我把桌面上的会议纪要整理成三条要点」（22.05 kHz 单声道 16-bit WAV，约 6.2 s；重采样到 16 kHz 后 4.803 s）。
2. 直接加载真实 `SileroVad`（`backend/resources/models/silero_vad.onnx`）与 `LocalRecognizer`（SenseVoice-Small int8，`D:/MiniSkydive-Windows/models/sensevoice`，仅用于本机基准；安装版会使用 `%LOCALAPPDATA%/Reskydive/models/sensevoice` 或自动下载）。
3. 对整段 16 kHz PCM 跑 VAD 分帧和完整识别，重复两次识别；测加载、识别与实时率（RTF = 耗时 / 音频时长）。
4. 另用英文语音（Microsoft Zira Desktop）做对照，确认不是单语言偶然；以及 voice 服务测试中的合成音频流水线基准。

## 结果（中文，真实模型）

| 指标 | 结果 |
| --- | --- |
| 音频时长 | 4.803 s（16 kHz mono） |
| Silero VAD 加载 | 0.250 s |
| Silero VAD 分帧推理 | 0.042 s（RTF 0.009；150 窗口中 121 个判为语音） |
| SenseVoice-Small 加载 | 3.349 s（一次加载，之后常驻） |
| SenseVoice 完整识别（首次） | 0.631 s（RTF 0.131） |
| SenseVoice 完整识别（第二次） | 0.587 s（RTF 0.122） |
| 识别文本 | 「帮我把桌面上的会议纪要整理成三条要点。」（两次一致，与合成原文一致） |

说明：这段语音是 **4.8 s 音频**，识别约 **0.59–0.63 s**，在本机 CPU 上约为 **8 倍实时**。首次使用会有约 3.3 s 的一次性模型加载；之后每句识别不会重复加载。测试环境为 Windows 11 x64 开发机（未单独记录 CPU 型号）。

## 结果（英文对照）

- Zira 合成 4.784 s 英文：「Hello, please open the notepad application and type hello world.」
- `language=auto` 识别约 0.63 s；输出为 “Hello, please open the Noteepad application and type Hello World.”（“Notepad”被识别为 “Noteepad”，其余正确）。说明多语言路径工作正常；中英文的真实口音/噪声场景仍需用户实际使用验证。

## 流水线基准（`tests/test_audio_service.py`，假 VAD/识别器的合成音频）

- 5 s 合成音频：采集→VAD→ASR 全链路 0.094 s（约 53× 实时），5 次 partial、4 次 final。
- 5 s 音频 + 每次 partial 50 ms 慢推理：总计 0.062 s，最多 1 个并发推理；采集线程不阻塞、不重叠。

## 结论与边界

- 修复后的本地链路在真实模型上能正确识别中文，VAD 开销很低，识别约为实时的 1/8 耗时，加载后响应足够；`_prepare_local_sync` 设置 `_asr_ready` 并启动采集中断的问题不再出现。
- 基准使用合成语音和本地已有模型，不是用户麦克风的真实录音；真实夜间的低音量、远场噪声、设备切换仍需实际环境验证（流水线已加入采集错误提示、退避重试与恢复通知）。
- 复现脚本保存在 `.e2e-tmp/voice_bench.py`（临时目录，不随发布/提交）。
