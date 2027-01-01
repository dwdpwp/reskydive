# Reskydive MCP 服务器（stdio）

Reskydive 后端提供一个本机 **MCP（Model Context Protocol）stdio 服务器**，让 Claude Desktop / Claude Code / Codex 等支持 MCP 的客户端把 Reskydive 当作一组本地工具调用：截取主屏、查询状态、读取历史会话，以及在显式开启后执行桌面动作。

- 传输：**stdin / stdout**，换行分隔的 JSON-RPC 2.0 消息（一行一条，UTF-8，无 `Content-Length` 头）。
- 协议版本：**2024-11-05** 基线。客户端请求 `2024-11-05` 时原样返回；请求服务器不支持的版本时回退到 `2024-11-05`。
- **stdout 只写协议消息**，日志只走 stderr（启动信息、`--allow-actions` 风险提醒等）。
- **默认只读**：不暴露 shell、键鼠注入或任何写入工具。副作用动作必须显式开启 `--allow-actions`。
- 不修改 `agent.py` / `server.py` / `config.py` / 前端 / Electron；MCP 服务不读取 API Key，也不启动或代替正在运行的 Brain 服务。

实现位置：

| 文件 | 作用 |
| --- | --- |
| `backend/app/mcp_server.py` | 协议分发、四个工具、stdio 传输、CLI |
| `backend/mcp_server_entry.py` | 按路径启动的入口（等价于 `python -m app.mcp_server`，不依赖工作目录） |
| `backend/tests/test_mcp_server.py` | 进程内协议 / 工具 / 安全门测试 |
| `backend/tests/test_mcp_stdio.py` | 真实子进程 stdio 测试（SyntheticScreen + DryRunInput） |

## 启动方式

在仓库根目录执行（推荐给客户端配置用绝对路径的入口脚本，不依赖工作目录）：

```powershell
backend\.venv\Scripts\python.exe backend\mcp_server_entry.py
```

或者在 `backend/` 目录下：

```powershell
.venv\Scripts\python.exe -m app.mcp_server
```

`python -m app.mcp_server` 要求工作目录是 `backend/`（或把 `backend/` 加入 `PYTHONPATH`）；`mcp_server_entry.py` 从任意目录启动都可以。

命令行参数：

| 参数 | 说明 |
| --- | --- |
| `--data-dir PATH` | Reskydive 数据目录（含 `reskydive.db`）。仅 `reskydive_history` 使用，只读快照；不传时沿用默认数据目录解析（`RESKYDIVE_DATA_DIR` → `%LOCALAPPDATA%\Reskydive` → ...，与 Brain 相同） |
| `--allow-actions` | 开启有副作用的桌面动作（**高风险**，见下文）。默认关闭 |
| `--help` | 打印用法后退出 |

环境变量：

| 变量 | 说明 |
| --- | --- |
| `RESKYDIVE_MCP_ALLOW_ACTIONS=1` | 等价于 `--allow-actions`，默认关闭（`0` / 未设置 = 只读） |
| `RESKYDIVE_DATA_DIR` | 未传 `--data-dir` 时的默认数据目录 |
| `RESKYDIVE_FAKE_SCREEN=1` | 测试 / 演示用：用 `SyntheticScreen` 代替真实截屏（不读取屏幕） |
| `RESKYDIVE_DRY_RUN=1` | 测试 / 安全用：用 `DryRunInput` 代替真实键鼠（`run_bash` 在此模式下会被拒绝，不会执行 shell） |

`--allow-actions` 与 `RESKYDIVE_MCP_ALLOW_ACTIONS=1` 是"或"的关系；想强制只读，就不要在客户端配置里设置环境变量（或在客户端 `env` 中显式写 `"RESKYDIVE_MCP_ALLOW_ACTIONS": "0"` 覆盖外部环境）。

手动验证（PowerShell，默认只读 + 合成屏幕）：

```powershell
$lines = @(
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}'
  '{"jsonrpc":"2.0","method":"notifications/initialized"}'
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
  '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"reskydive_status","arguments":{}}}'
  '{"jsonrpc":"2.0","id":4,"method":"ping"}'
)
$env:RESKYDIVE_FAKE_SCREEN = "1"
$env:RESKYDIVE_DRY_RUN = "1"
($lines -join "`n") + "`n" | backend\.venv\Scripts\python.exe backend\mcp_server_entry.py --data-dir backend\.data
```

## 客户端配置示例

以下示例假设仓库位于 `C:/Users/ThinkPad/Desktop/reskydive`，请按实际路径修改；Windows 下 JSON / TOML 中的路径用正斜杠或双反斜杠。

### Claude Desktop

编辑 `%APPDATA%\Claude\claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "reskydive": {
      "command": "C:/Users/ThinkPad/Desktop/reskydive/backend/.venv/Scripts/python.exe",
      "args": [
        "C:/Users/ThinkPad/Desktop/reskydive/backend/mcp_server_entry.py",
        "--data-dir",
        "C:/Users/ThinkPad/Desktop/reskydive/backend/.data"
      ],
      "env": {
        "RESKYDIVE_MCP_ALLOW_ACTIONS": "0"
      }
    }
  }
}
```

保存后重启 Claude Desktop。`--data-dir` 可省略（使用默认数据目录）；只读使用不要加 `--allow-actions`，也不要设置 `RESKYDIVE_MCP_ALLOW_ACTIONS=1`。

### Claude Code

```powershell
claude mcp add reskydive -- "C:/Users/ThinkPad/Desktop/reskydive/backend/.venv/Scripts/python.exe" "C:/Users/ThinkPad/Desktop/reskydive/backend/mcp_server_entry.py" --data-dir "C:/Users/ThinkPad/Desktop/reskydive/backend/.data"
```

或在项目根目录的 `.mcp.json` 中写与 Claude Desktop 相同的 `mcpServers` 结构。可加 `-s user` 让配置对所有项目生效。

### Codex

编辑 `~/.codex/config.toml`：

```toml
[mcp_servers.reskydive]
command = "C:/Users/ThinkPad/Desktop/reskydive/backend/.venv/Scripts/python.exe"
args = [
  "C:/Users/ThinkPad/Desktop/reskydive/backend/mcp_server_entry.py",
  "--data-dir",
  "C:/Users/ThinkPad/Desktop/reskydive/backend/.data",
]
```

如客户端支持 `cwd`，也可以使用 `command = "...python.exe"`、`args = ["-m", "app.mcp_server"]`、`cwd = "C:/Users/ThinkPad/Desktop/reskydive/backend"`。不支持 `cwd` 的客户端请使用上面的入口脚本绝对路径。

### 开启副作用动作（仅限可信环境）

在对应客户端配置的 `args` 中加 `--allow-actions`，或在 `env` 中设置 `"RESKYDIVE_MCP_ALLOW_ACTIONS": "1"`。**开启前请阅读下面的安全边界。** 例如 Claude Desktop：

```json
{
  "mcpServers": {
    "reskydive": {
      "command": "C:/Users/ThinkPad/Desktop/reskydive/backend/.venv/Scripts/python.exe",
      "args": [
        "C:/Users/ThinkPad/Desktop/reskydive/backend/mcp_server_entry.py",
        "--data-dir",
        "C:/Users/ThinkPad/Desktop/reskydive/backend/.data",
        "--allow-actions"
      ]
    }
  }
}
```

## 工具列表

### `reskydive_screenshot`（只读）

截取**主显示器**，返回 base64 JPEG 图像与精确像素尺寸。不写磁盘、不保存用户数据。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `max_edge` | integer，64..4096 | 长边上限，超出则等比缩小；默认 1280 |
| `jpeg_quality` | integer，20..95 | JPEG 质量；默认 72 |

返回内容：`content[0]` 为 JSON 文本，包含 `type: "screenshot"`、`width`、`height`（当前图像尺寸）、`screenWidth`、`screenHeight`（主屏物理尺寸）、`mimeType: "image/jpeg"`、`saved: false` 和坐标说明；`content[1]` 为 MCP image 内容（`data` 为 base64，`mimeType` 为 `image/jpeg`）。

**坐标约定**：`reskydive_action` 里的坐标使用**最近一次 `reskydive_screenshot` 返回图像的像素空间**。例如先请求 `max_edge: 640` 的截图，再调用 `click 100 50`，动作会按 640 宽图像换算到主屏物理坐标。如果从未截图，执行坐标类动作前会自动补拍一帧；之后再执行动作仍沿用同一坐标系，直到你请求新的截图。

### `reskydive_action`

执行 Reskydive 桌面 DSL 动作（与桌面端 Agent 相同的语法）。参数 `action` 可以是**单个 DSL 字符串**（可含换行分隔的多条命令）或**字符串数组**；不支持对象结构。

支持的 DSL 行：

| DSL | 说明 | 默认只读下 |
| --- | --- | --- |
| `wait MS` | 等待（上限 60000ms） | **允许执行** |
| `click X Y [left\|right\|middle]` / `double_click X Y` / `right_click X Y` | 鼠标点击 | 拒绝，需要 `--allow-actions` |
| `move X Y` / `drag X1 Y1 X2 Y2` / `scroll X Y DX DY` | 鼠标移动 / 拖拽 / 滚动 | 拒绝，需要 `--allow-actions` |
| `stroke X1 Y1 X2 Y2 ...` | 鼠标手绘折线 | 拒绝，需要 `--allow-actions` |
| `circle CX CY R` / `ellipse CX CY RX RY` | 鼠标拖拽画圆 / 椭圆（不带 `color=`） | 拒绝，需要 `--allow-actions` |
| `type "text"` / `press KEY` / `hotkey KEY+KEY` | 键盘输入 | 拒绝，需要 `--allow-actions` |
| `open_app "Name"` / `open_url "https://..."` | 打开应用 / 网页（仅 http/https） | 拒绝，需要 `--allow-actions` |
| `run_bash "command"` | 本机 shell 命令（默认 30s 超时） | 拒绝，需要 `--allow-actions`；`RESKYDIVE_DRY_RUN=1` 时始终拒绝 |

不出现在上表的 DSL（`pen` / `marker` / `label` / `caption` / `clear`、带 `color=` 的圆形叠加层、`say` / `done` / `ask` / `escalate` / `noop`、`recall*` / `remember`）在桌面端由前端绘制或由 Agent 自己处理，**MCP 侧没有对应执行器，一律拒绝**。

安全校验流程（每次调用都执行）：

1. 用 `app.actions.parse_script` 解析。**任何一行无法识别都会使整个请求被拒绝**，不会静默跳过。
2. 用 `app.guard` 对每个动作按与桌面 Agent 相同的分类规则求值：
   - `allow`（如 `wait`）：可执行；
   - `approval`（如 `click` / `type` / `open_*` / `run_bash` / `hotkey`）：**只在开启 allow-actions 后执行**，否则整批拒绝；
   - `deny`（未知动作）：始终拒绝，即使开启 allow-actions 也不会绕过 Guard。
3. **整批原子门禁**：只要有一条被拒绝或不可执行，整批都不执行（`executed` 为空，`isError: true`）。
4. 全部通过后按顺序执行；某条执行失败时立即停止并报告剩余未执行条数。
5. `RESKYDIVE_DRY_RUN=1` 或注入 `DryRunInput` 时，`run_bash` 也会被拒绝，因为 `Executor.run_bash` 不经过输入后端、仍会真正启动 shell。

返回 JSON 文本（`content[0].text`）：

```json
{
  "type": "action",
  "allowActions": false,
  "dryRun": false,
  "guardPolicy": "reskydive-guard/2026-12-31.1/fail-closed",
  "executed": [{"verb": "wait", "raw": "wait 5", "ok": true, "detail": "已等待 5 ms", "elapsedMs": 5.1}],
  "rejected": [],
  "message": ""
}
```

被拒绝时 `executed` 为空、`rejected` 里每项含 `verb` / `raw` / `outcome` / `reason`，`message` 说明未执行任何动作，`isError: true`。

### `reskydive_status`（只读）

无参数。返回 JSON 文本，包含：`server`、`version`、`protocolVersion`、`platform`、`platformRelease`、`python`、`dataDir`、`allowActions`、`dryRun`、`screen`（`width` / `height` / `screenWidth` / `screenHeight`，无显示器时为 `null` 并带 `screenError`）、`tools`（工具名列表）、`guardPolicy`。开启 allow-actions 时额外带 `warning` 字段。`dataDir` 未显式传 `--data-dir` 时按默认数据目录解析（与 Brain 一致，可能探测/创建默认目录）；显式传入的目录不会被创建。

### `reskydive_history`（只读）

读取会话历史（SQLite）。只覆盖 `sessions` / `messages` / `actions`，不暴露长期记忆 `memory`。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `limit` | integer，1..200 | 列出最近**已结束**会话的数量上限，默认 30 |
| `id` | string | 指定会话 id，返回该会话详情（`session` + `messages` + `actions`）；不传则列列表 |

只读实现：把 `--data-dir` 下的 `reskydive.db`（以及存在时的 `-wal` / `-shm`）复制到临时目录，再用 `HistoryStore` 读取副本，读取完删除临时目录。**原数据目录不会被修改**；目录或数据库不存在时返回空结果，**不会创建**目录或数据库。列表不包含进行中的会话（与桌面端历史一致）；用 `id` 查询进行中的会话时 `session.status` 保持 `"running"`（不会像 `HistoryStore` 构造时那样被副本上的恢复逻辑改成 `stopped`）。数据库热拷贝是尽力而为的一致快照，若 Brain 正在高频写入时恰好读取失败，工具返回 `isError: true` 而不是修改或损坏原库。

返回 JSON 文本示例（列表）：

```json
{
  "type": "history",
  "dataDir": "C:/Users/ThinkPad/Desktop/reskydive/backend/.data",
  "readOnly": true,
  "mode": "list",
  "limit": 30,
  "sessions": [],
  "count": 0,
  "note": "No reskydive.db in dataDir; nothing was created or modified."
}
```

`found` 只在详情模式出现：找到为 `true`，找不到为 `false`。该工具没有实现 `reskydive_delegate`（不会连接正在运行的 Brain，也不会转发自然语言任务）。

## MCP 协议细节

- 请求 / 响应为 JSON-RPC 2.0 对象，一行一条 JSON；空行忽略。
- 支持的方法：`initialize`、`notifications/initialized`（通知，无响应；即使误带 `id` 也只返回 `{}`）、`ping`、`tools/list`、`tools/call`。任何不带 `id` 的消息都按通知处理，不返回响应。
- 不支持 JSON-RPC 批量数组（返回 `-32600`）。
- 错误码：`-32700` Parse error（`id: null`）、`-32600` Invalid Request、`-32601` Method not found、`-32602` Invalid params（含未知工具、未知/缺失/类型错误的参数、`action` 为空）、`-32603` Internal error。
- 工具执行失败（截图失败、目录不可读、动作被拒绝/执行失败等）通过结果的 `isError: true` 报告，而不是 JSON-RPC 错误；参数结构错误（未知工具、参数类型/范围/多余字段）通过 `-32602` 报告。
- 单行输入上限 16 MiB。
- 处理消息期间，`sys.stdout` 被临时重定向到 stderr；即使某个依赖库 `print`，也不会污染协议输出（响应由保存的真实 stdout 句柄写出）。

## 安全边界

1. **仅本机 stdio 子进程**：MCP 服务器不监听端口、不访问网络、不自动启动 Brain；它的权限与启动它的用户进程相同。能启动这个进程的本地账号本来就能操作该用户的桌面与文件——这不是沙箱。
2. **MCP 客户端能看到工具输出**：`reskydive_screenshot` 会把你主屏上的内容（可能含密码、聊天记录、邮件等）返回给 MCP 客户端，`reskydive_history` 会返回历史会话文本。这些结果可能被发送到该客户端配置的模型供应商。只把 Reskydive MCP 接入你信任的客户端。
3. **默认只读**：默认不暴露任何键鼠、打开应用 / 网页或 shell 能力；`reskydive_action` 只执行 Guard 判为 `allow` 且 MCP 有执行器的动作（目前即 `wait`），其余一律整批拒绝。`pen` / `say` 等桌面端能力在 MCP 侧不可用。
4. **不读取、不打印密钥**：不构造 `ConfigStore`、不读取 `secrets.enc` / API Key；命令日志走 stderr 且不记录动作正文（可能含用户输入的敏感内容），动作文本只回传给发起调用的客户端。历史与截图不会写入磁盘。
5. **没有交互式审批**：MCP 协议没有审批弹窗，Reskydive 的浮条审批界面也不会参与。**开启 `--allow-actions` 就是对所有通过 Guard 的分类为 `approval` 的动作（点击、键盘输入、打开应用/网址、执行任意 shell 命令等）的一次性显式授权**，效果等同于在桌面端对每次 `approval` 都自动点了"允许"。Guard 仍会拒绝未知/`deny` 的动作，但不会阻止已识别的副作用动作，也不会区分动作内容是否危险（例如 `run_bash` 可以运行任意命令、`open_url` 可以打开任意 http/https 地址）。
6. **`run_bash` 的真实执行**：仅在 `--allow-actions`（或环境变量开启）且未处于 `RESKYDIVE_DRY_RUN` / `DryRunInput` 时执行；命令以当前用户权限、`Executor` 默认 30s 超时运行。只用 `RESKYDIVE_DRY_RUN=1` 而不加 `--allow-actions` 时它同样不会执行。
7. **不开 allow-actions 也仍然能截屏 / 读历史**：这是有意的只读面；若你连截屏或历史都不想暴露，请不要把该 MCP 服务器加入客户端配置。
8. **数据目录**：`reskydive_history` 不修改原目录；`reskydive_status` 在未显式传 `--data-dir` 时可能触发默认数据目录的探测/创建（与 Brain 启动逻辑一致）。`--data-dir` 传相对路径时相对于 MCP 进程的工作目录解析，建议在客户端配置中使用绝对路径。
9. **测试 / 演示隔离**：`RESKYDIVE_FAKE_SCREEN=1` + `RESKYDIVE_DRY_RUN=1` 时不会读取真实屏幕、不会移动真实鼠标键盘、不会执行 `run_bash`，适合在接入客户端前验证连通性。

## 测试

```powershell
backend\.venv\Scripts\python.exe -m pytest backend/tests/test_mcp*.py -q
```

- `backend/tests/test_mcp_server.py`：进程内测试——协议版本协商、initialized 无响应、tools/list、SyntheticScreen 截图（JPEG 头 / 尺寸 / 不写磁盘）、status、默认只读拒绝副作用、allow-actions + DryRunInput 执行、截图坐标系换算、整批原子拒绝、dry-run 下拒绝 `run_bash`、历史只读快照（原目录逐字节不变、不创建缺失目录、进行中会话语义）、未知方法 / 参数错误 / 非法请求 / 解析错误、stdout 防污染。
- `backend/tests/test_mcp_stdio.py`：真实子进程测试——`python -m app.mcp_server` 与 `backend/mcp_server_entry.py` 的握手、工具调用、`--allow-actions` / 环境变量开关、`--help`、协议错误、stdout 仅为协议消息、stderr 日志、历史只读读取。所有子进程都带 `RESKYDIVE_FAKE_SCREEN=1` 与 `RESKYDIVE_DRY_RUN=1`，不触碰真实屏幕/键鼠/shell。

## 限制与未实现

- 没有 `reskydive_delegate`：不会连接运行中的 Brain 的 WebSocket（`/v1/session`）或转发自然语言任务。
- 没有 MCP resources / prompts / sampling / 进度通知 / 取消通知；工具不支持流式输出与 `listChanged` 推送。
- 只截取主显示器（`ScreenProvider` 语义），不支持多显示器选择；不提供屏幕录制、音频、浏览器沙箱或长期记忆读写。
- `reskydive_action` 不绘制桌面叠加层（`pen` / `marker` / `label` / `caption` / 带颜色的圆形等），这些只在 Reskydive 桌面端可用。
- 历史读取是临时副本快照，极端并发写入时可能失败；不会自动重试或锁定原库。
