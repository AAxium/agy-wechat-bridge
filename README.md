# agy-wechat-bridge

Windows 本地 Python 双向交互插件，让 **Antigravity** 能够通过个人微信号（默认使用「文件传输助手 `filehelper`」）推送任务进度与决策选项，并接收你在手机/PC 微信中的回复指令。

## 架构概览

```text
+-------------------+      stdio (MCP)      +-----------------------------+
|    Antigravity    | <===================> |  Agy Connector (:9001)      |
|  (IDE / Agent)    |  UI 注入 (异步新指令)  |  - FastMCP 工具集            |
+-------------------+ <-------------------- |  - FastAPI 回调接收 (:9001)  |
                                            +--------------+--------------+
                                                           |
                                          HTTP 127.0.0.1   |  POST /api/push
                                          POST /api/wechat_command
                                                           |
                                            +--------------v--------------+
                                            |  WeChat Bridge (:8080)      |
                                            |  - StateManager 状态机/解析  |
                                            |  - WeChatAdapter (wcferry)  |
                                            |    监听 + 限流队列发送       |
                                            +--------------+--------------+
                                                           |
                                            +--------------v--------------+
                                            |  Windows PC 微信 (文件传输助手)|
                                            +-----------------------------+
```

## 目录结构

```text
agy-wechat-bridge/
├── bridge/
│   ├── access_manager.py   # 接入管理：多账号 Profile、动态连接/断开、会话列表与切换、配置持久化
│   ├── state_manager.py    # 任务状态机与微信文本指令解析
│   ├── wechat_adapter.py   # WeChatFerry 封装（运行时连接/断开、联系人、动态 target、限流发送、防回环）
│   └── main.py             # FastAPI 入口 (:8080)，可独立运行或由桌面端后台线程拉起
├── connector/
│   └── agy_connector.py    # FastMCP 工具 + 回调服务 (:9001) + Windows UI 注入
├── ui/
│   ├── controller.py       # Qt 主线程 <-> Bridge 后台线程的控制器（线程池 + 信号）
│   ├── main_window.py      # 主窗口（状态、一键连接、账号/会话切换、任务与日志面板）
│   ├── tray_icon.py        # 系统托盘（最小化驻留、右键快捷菜单、状态图标、气泡通知）
│   └── styles.qss          # 暗色 / 浅色主题样式表
├── app.py                  # 桌面客户端主入口
├── config.example.json     # 配置模板（含 profiles 多账号预设与 auto_connect）
├── mcp_config.example.json # Antigravity MCP 注册配置示例
├── rules_snippet.txt       # 写入 .antigravityrules 的自动触发规则
├── requirements.txt        # Python 依赖清单
├── start_bridge.bat        # 一键启动 Bridge（命令行版）
├── start_app.bat           # 一键启动桌面客户端（pythonw，无黑框）
├── build_exe.bat           # PyInstaller 一键打包为 exe
└── README.md
```

> 桌面客户端与 `start_bridge.bat` **二选一**即可：两者都会占用 `:8080`，桌面端内置了 Bridge。

---

## 🖥️ 桌面客户端（推荐）

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\start_app.bat          # 或调试时: .\.venv\Scripts\python.exe app.py
```

| 功能 | 说明 |
| :--- | :--- |
| 一键连接 / 断开 | 按当前账号 Profile 连接 PC 微信（本机注入 / 远程 RPC / Mock），连接成功后自动加载会话列表 |
| 账号切换 | 下拉框切换 Profile；已连接时自动断开并重连新账号；支持新建 / 编辑 / 删除 |
| 会话切换 | 搜索好友 / 群聊，双击即切换推送与监听目标（自动记入「最近会话」，并写回 `config.json`） |
| 状态指示 | 顶部胶囊实时显示 微信 / Bridge :8080 / Connector :9001（是否已被 Antigravity 加载） |
| 当前任务 | 显示 Antigravity 推送的任务、选项与最近一次微信回复 |
| 联调工具 | 「发送测试推送」「模拟回复」无需手机即可验证整条链路 |
| 系统托盘 | 关闭窗口最小化到托盘；右键菜单可连接 / 断开、切换账号 / 最近会话、退出；后台收到微信指令时弹出气泡 |
| 其他 | 暗色 / 浅色主题、启动时自动连接、单实例（重复启动会唤起已有窗口）、日志写入 `logs/app.log` |

> [!NOTE]
> 群聊作为目标会话时，默认只接受**你自己**在群里发出的指令；如需允许其他成员，请把对方 wxid 加入 `bridge.allowed_senders`。
>
> wcferry 注入 PC 微信可能需要以**管理员身份**运行，并要求微信版本与 wcferry 版本匹配。

### 打包为独立 exe

```powershell
.\build_exe.bat
# 产物: dist\AgyWeChatBridge\AgyWeChatBridge.exe（复制整个目录即可分发）
```

---

## 一、环境准备与安装

### 1. 前置要求
- **操作系统**：Windows 10 / 11
- **Python**：3.10 及以上
- **PC 版微信**：需安装与当前 `wcferry` 版本匹配的 Windows PC 微信客户端并保持登录状态（若仅做联调测试，可开启 `WECHAT_MOCK_MODE=1` 无需启动微信）。

### 2. 创建虚拟环境并安装依赖

在项目根目录打开 PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. 生成配置文件

```powershell
Copy-Item config.example.json config.json
```

按需编辑 `config.json`：
- `profiles` / `active_profile`：多账号预设。`wcf_host` 留空为本机注入；填写 `host` + `wcf_port` 则连接远程 / 多开实例的 WeChatFerry RPC（每个实例占用 `port` 与 `port+1`）；`mock_mode: true` 为免微信联调账号。
- `bridge.auto_connect`：Bridge 启动后是否自动连接当前账号（桌面端可勾选「启动时自动连接」）。
- `bridge.target_wxid`：未配置 profiles 时的默认目标，默认为 `"filehelper"`（文件传输助手）。
- `bridge.require_prefix_when_idle`：默认为 `true`，空闲状态下只有以 `#agy` / `agy:` / `/run` / `/cmd` 开头的消息才会转发给 Antigravity，避免你平时在文件传输助手里记备忘误触发。
- `connector.ui_inject`：当没有 MCP 工具处于阻塞等待（`wechat_ask_decision` / `wechat_wait_reply`）时，自动将异步微信指令通过剪贴板粘贴并发送到 Antigravity 对话框。若不需要自动操作键鼠，可将 `enabled` 设为 `false`。

---

## 二、部署步骤

### 1. 启动 WeChat Bridge (`:8080`)
- 确保 PC 微信已登录（或仅联调时设置 `$env:WECHAT_MOCK_MODE="1"`）。
- 双击运行 `start_bridge.bat`，或在终端执行：
  ```powershell
  .\.venv\Scripts\python.exe -m bridge.main
  ```

### 2. 在 Antigravity 注册 MCP 服务
参考 `mcp_config.example.json`，将 `agy-wechat-bridge` 配置添加到 Antigravity 的 MCP 配置文件中（确保 `command`、`args` 和 `AGY_WECHAT_CONFIG` 为你的实际绝对路径）：

```json
{
  "mcpServers": {
    "agy-wechat-bridge": {
      "command": "C:\\path\\to\\agy-wechat-bridge\\.venv\\Scripts\\python.exe",
      "args": [
        "C:\\path\\to\\agy-wechat-bridge\\connector\\agy_connector.py"
      ],
      "env": {
        "AGY_WECHAT_CONFIG": "C:\\path\\to\\agy-wechat-bridge\\config.json",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 3. 配置自动触发规则
将 `rules_snippet.txt` 中的内容追加到你工作区的 `.antigravityrules` 文件中，Antigravity 便会在长耗时任务节点和需要决策时自动调用微信 MCP 工具。

---

## 三、微信端交互指令说明

| 场景 | 微信回复示例 | 说明 |
| :--- | :--- | :--- |
| 等待选择方案 (`waiting_input`) | `1` / `2` | 匹配对应编号选项并回传完整选项内容 |
| 等待确认 (`waiting_input`) | `同意` / `ok` / `拒绝` | 快捷审批或拒绝 |
| 等待回复时补充说明 | `先只改后端，前端暂不动` | 直接作为自定义指令回传给 Antigravity |
| 任意时刻查状态 | `/status` 或 `状态` | Bridge 直接在微信回复当前任务进度 |
| 任意时刻取消任务 | `/cancel` 或 `取消` | 转发取消指令给 Connector |
| 空闲时发起新任务 | `#agy 帮我跑一下单元测试` | 通过 Connector 回调 / UI 注入触发新指令 |
| 查看帮助 | `/help` 或 `帮助` | 回复指令说明 |

---

## 四、本地 `curl` 联调测试（无需登录微信即可验证全链路）

### 步骤 1：以 Mock 模式启动 Bridge (`:8080`)
终端 1（PowerShell）：
```powershell
$env:WECHAT_MOCK_MODE = "1"
.\.venv\Scripts\python.exe -m bridge.main
```

### 步骤 2：以独立回调模式启动 Connector (`:9001`)
终端 2（PowerShell）：
```powershell
.\.venv\Scripts\python.exe connector\agy_connector.py --callback-only
```

### 步骤 3：执行 `curl.exe` 联调命令
> 注：Windows PowerShell 中请使用 `curl.exe`（避免触发 `Invoke-WebRequest` 别名）。

1. **检查 Bridge 与 Connector 健康状态**：
```powershell
curl.exe -s http://127.0.0.1:8080/health
curl.exe -s http://127.0.0.1:9001/health
```

2. **模拟 Antigravity 推送带选项的决策请求**：
```powershell
curl.exe -s -X POST http://127.0.0.1:8080/api/push `
  -H "Content-Type: application/json" `
  -d "{\"title\":\"数据库迁移确认\",\"message\":\"检测到需要新增索引，请选择执行策略：\",\"status\":\"waiting_input\",\"options\":[\"立即执行迁移\",\"仅生成 SQL 脚本\",\"跳过迁移\"]}"
```
此时终端 1 日志会打印 `[MOCK SEND -> filehelper]` 的格式化消息，并显示任务状态已进入 `waiting_input`。

3. **模拟用户在微信文件传输助手回复选项 `2`**：
```powershell
curl.exe -s -X POST http://127.0.0.1:8080/api/simulate_wechat `
  -H "Content-Type: application/json" `
  -d "{\"text\":\"2\"}"
```
预期结果：
- Bridge 将 `2` 解析为选项 `仅生成 SQL 脚本`，并转发至 `http://127.0.0.1:9001/api/wechat_command`。
- 终端 2 打印收到微信指令日志；`GET http://127.0.0.1:9001/health` 中 `pending_commands` 变为 `1`。

4. **模拟在空闲状态下发送 `/status` 与 `#agy` 新指令**：
```powershell
curl.exe -s -X POST http://127.0.0.1:8080/api/simulate_wechat `
  -H "Content-Type: application/json" `
  -d "{\"text\":\"/status\"}"

curl.exe -s -X POST http://127.0.0.1:8080/api/simulate_wechat `
  -H "Content-Type: application/json" `
  -d "{\"text\":\"#agy 总结刚才的改动\"}"
```

5. **查看 Bridge 当前状态机快照**：
```powershell
curl.exe -s http://127.0.0.1:8080/api/state
```

---

## 五、接入管理 API（`:8080`，桌面端与命令行版均可用）

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/access/status` | 当前连接状态、账号、会话、最近会话 |
| GET | `/api/access/profiles` | 账号 Profile 列表 |
| POST | `/api/access/profiles` | 新建 / 更新 Profile（JSON 对象，带 `id` 为更新） |
| DELETE | `/api/access/profiles/{id}` | 删除 Profile |
| POST | `/api/access/profile/switch` | 切换账号 `{"profile_id": "...", "reconnect": null}` |
| POST | `/api/access/connect` | 连接 `{"profile_id": null, "wait": true}` |
| POST | `/api/access/disconnect` | 断开 |
| GET | `/api/access/sessions?refresh=true&keyword=&session_type=` | 会话列表（`friend` / `room`） |
| POST | `/api/access/session` | 切换会话 `{"wxid": "...", "name": "..."}` |

```powershell
# 切换到 Mock 账号并连接
curl.exe -s -X POST http://127.0.0.1:8080/api/access/profile/switch -H "Content-Type: application/json" -d "{\"profile_id\":\"mock\",\"reconnect\":true}"

# 查询状态
curl.exe -s http://127.0.0.1:8080/api/access/status

# 拉取会话列表并切换到某个好友
curl.exe -s "http://127.0.0.1:8080/api/access/sessions?refresh=true"
curl.exe -s -X POST http://127.0.0.1:8080/api/access/session -H "Content-Type: application/json" -d "{\"wxid\":\"wxid_mock_alice\",\"name\":\"Alice (Mock)\"}"

# 断开
curl.exe -s -X POST http://127.0.0.1:8080/api/access/disconnect
```

> [!TIP]
> 命令行版 `start_bridge.bat` 保持旧版行为：启动后立即按当前账号连接微信（设置 `WECHAT_MOCK_MODE=1` 则强制 Mock）。桌面客户端则仅在勾选「启动时自动连接」（`bridge.auto_connect`）时自动连接。
