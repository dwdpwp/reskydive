# Reskydive

Reskydive 是一款运行在本机的 Windows 桌面 AI 操作助手：用自然语言描述任务，由本地大脑理解并代为操作电脑。界面简洁克制，数据与执行保持在本地。

当前版本：**v0.1.0（阶段一）**

## 当前进度

| 阶段 | 内容 | 状态 |
| --- | --- | --- |
| 阶段一 | 项目结构、Electron 主悬浮窗、Python 本地服务与进程清理 | 已完成 |
| 阶段二 | Windows 执行层（DPI 截屏、UIA、虚拟光标、剪贴板输入、System 0） | 计划中 |
| 阶段三 | 本地语音管线、性能浮标、模型接入、安全锁与熔断 | 计划中 |
| 阶段四 | 点击截图回看、首启引导、Windows 安装包与 zip 打包 | 计划中 |

## 阶段一功能

- 无边框主悬浮窗，石墨黑底（`#111315`）配翡翠绿 / 薄荷青（`#10B981` / `#2DD4BF`），支持深色 / 浅色主题切换
- 全局呼出快捷键，默认 `Alt + Space`，可在设置页直接录制改键
- 系统托盘：单击显示 / 隐藏窗口，右键菜单支持显示主窗口、打开设置、彻底退出
- 关闭按钮收起到托盘；任务栏图标可正常最小化 / 恢复；退出时终止本地服务进程，避免残留
- 截图隐身：主窗口启用 `setContentProtection(true)`（`WDA_EXCLUDEFROMCAPTURE`）
- Python 本地服务：仅监听 `127.0.0.1`，自动绑定空闲端口；HTTP `/health` 与 WebSocket `/ws` 心跳（ping / pong），主进程实时显示连接状态与延迟
- 主界面输入框支持 Enter 发送、Shift + Enter 换行、IME 组合输入保护；任务由本地服务确认接收并显示在「任务记录」中（执行引擎在阶段二接入）
- 设置页：主题、全局呼出快捷键、窗口置顶、本地服务状态（连接状态 / 心跳延迟 / 端口）、版本
- 输入框与设置控件保留完整的复制、剪切、粘贴、全选、撤销快捷键

## 界面预览

![首页 · 深色](docs/screenshots/home-dark.png)

![设置 · 浅色](docs/screenshots/settings-light.png)

## 技术栈

- 桌面壳：Electron 43 + React 19 + TypeScript + Vite
- 本地服务：Python 3.12 + FastAPI + Uvicorn + WebSocket
- 通信：`127.0.0.1` 随机空闲端口，HTTP `/health` + WebSocket `/ws`
- 主进程与渲染层隔离：`contextIsolation`、`sandbox`、禁用 `nodeIntegration`，仅通过 preload 暴露白名单 IPC

## 环境要求

- Windows 10 / 11 x64
- Node.js 22+ 与 pnpm 10+（实测 Node 26 / pnpm 12）
- Python 3.12 与 uv（仅搭建本地服务环境时需要）

## 快速开始

```bash
pnpm install
pnpm run backend:setup
pnpm run dev
```

`pnpm run dev` 会启动 Vite 开发服务器与 Electron 窗口，并自动启动本地 Python 服务。

### 常用命令

| 命令 | 说明 |
| --- | --- |
| `pnpm run dev` | 开发模式（Vite + Electron + 本地服务） |
| `pnpm run build` | 构建渲染层与 Electron 主进程 |
| `pnpm run start` | 构建后启动应用 |
| `pnpm run smoke` | 自动冒烟：首页 / 设置 × 深色 / 浅色，校验服务连接、子进程清理并输出截图到 `docs/screenshots/` |
| `pnpm run backend:setup` | 使用 uv 创建 `backend/.venv` 并安装依赖 |
| `pnpm run backend:bundle` | 使用 PyInstaller 打包本地服务，产物 `backend/dist/reskydive-brain.exe` |
| `pnpm run dist:dir` / `pnpm run dist:zip` | 使用 electron-builder 输出目录版 / zip 到 `release/`（v0.1.0 预览包约 154 MB） |

### 阶段一预览包

```bash
pnpm run backend:bundle
pnpm run dist:zip
```

产物为 `release/Reskydive-0.1.0-win-x64.zip`（免安装，解压后双击 `Reskydive.exe` 即可运行，内置本地服务）。正式安装包、签名与体积优化在阶段四完成。

### Windows 运行提示

如果项目所在的目录被系统标记为「低完整性级别」（例如在沙箱终端里创建或解压的项目），Windows 会以低完整性运行该目录内的可执行文件，Electron 因此无法写入 `%APPDATA%` 下的用户数据而启动失败。`pnpm run dev`、`pnpm run start`、`pnpm run smoke` 会自动检测这种情况，把 Electron 运行时复制到 `%LOCALAPPDATA%\reskydive-electron\<版本>\` 后再启动，普通目录下则不做任何处理。手动执行 `pnpm exec electron .`，或直接运行 `release/` 里的 exe / zip 产物时，请先把产物复制到普通目录（如桌面或下载文件夹）再运行。

另外，打包后的 `Reskydive.exe` 请从资源管理器双击或快捷方式启动；如果从受限的自动化终端（如某些沙箱 / CI shell）直接 spawn，Electron 可能在启动阶段以 `0x80000003` 崩溃，这不是应用本身的问题，改用 `Start-Process` 或资源管理器打开即可。

## 目录结构

```
backend/            Python 本地服务（FastAPI + WebSocket：/health、/ws）
electron/           Electron 主进程与 preload
src/                React 渲染层（首页、任务记录、设置）
scripts/            开发、构建、冒烟与打包脚本
assets/             应用与托盘图标
docs/screenshots/   冒烟测试生成的界面截图
```

## 安全与隐私

- 本地服务只监听 `127.0.0.1`，端口随机分配，并带父进程看门狗，主进程退出后自动结束
- 渲染层不启用 Node.js，所有能力经由 preload 白名单 IPC 调用
- 页面启用内容安全策略（CSP），仅允许 `https://` 外链交由系统浏览器打开
- 模型 API Key 将使用 Electron `safeStorage` 加密保存（阶段三接入）

## 下载

- 源码：`git clone https://github.com/dwdpwp/reskydive.git`
- 阶段一预览 zip：本地 `release/Reskydive-0.1.0-win-x64.zip`（约 154 MB，未发布 GitHub Release）
- 正式安装包与免安装 zip：阶段四完成后发布到 GitHub Releases（Windows x64，目标体积 150–400 MB）

## 许可证

MIT，见 [LICENSE](LICENSE)。
