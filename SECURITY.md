# 安全策略

## 报告安全问题

请不要在公开 issue 中粘贴 API Key、屏幕截图或完整日志。请通过 GitHub 仓库的 Security 页面私下报告，或直接联系仓库维护者（dwdpwp）。

## 当前安全模型（v0.5.0）

- **仅本机通信**：Python brain 只绑定 `127.0.0.1`，Electron 每次启动生成随机 WebSocket token，经环境变量交给 brain；`/health` 与 WebSocket 都要求该 token，并校验 `Host` / `Origin`。
- **确定性 Guard**：所有桌面动作与工具调用由 `backend/app/guard.py` 的固定策略分类；点击、输入、打开、滚动、拖拽、浏览器写入、`run_bash`、`remember` 等副作用默认需要用户在确认卡片上点击「允许」；未知动作/工具默认拒绝。`ask` 只是模型可选的提问，不再决定是否需要审批。
- **密钥保护**：保存的 API Key / 语音 Key 使用 Windows DPAPI 加密到数据目录的 `secrets.enc`，`config.json` 与发给渲染层的公开配置不含明文密钥。非 Windows 开发环境退化为 0600 权限文件的 base64 编码（只用于开发）。
- **浏览器隔离**：`browser` 工具使用独立的无头 Chromium/Edge 进程与一次性 profile，只允许 `http(s)` 与只读页面交互；不接触用户自己的浏览器 profile。
- **渲染层隔离**：CSP、`contextIsolation`、关闭 `nodeIntegration`、sandbox 与 preload 白名单 IPC；模型看到的屏幕截图中不包含 overlay 标注（`WDA_EXCLUDEFROMCAPTURE`）。
- **对话上下文**：每步真实对话和工具结果进入上下文窗口（默认 131072 tokens），超过约 90% 时压缩更早的消息；图片估算为 900 tokens/张，截图超时/清理策略保持原样。

## 已知边界

- 审批卡片在前端超时/后端停止后不会自动关闭（前端按钮仍可收起卡片，但迟到的点击不会执行动作）；本轮按要求不改前端。
- 系统级代码签名需要项目维护者提供 Windows 代码签名证书（`CSC_LINK` / `CSC_KEY_PASSWORD`）；未配置证书的构建产物仍会显示为未签名。
- 模型本身可能被屏幕上的提示注入影响；Guard 会在执行副作用前要求人工批准，但不要点击「允许」来执行你不理解的命令。
- `run_bash` 在执行前获得批准后仍以当前用户权限运行，不在沙箱内；请只允许你理解的命令。
