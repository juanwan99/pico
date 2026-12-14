# Contract: Desk Bridge (`desk-bridge`)

```
STATUS: BINDING for Pico (`services/api/app/desk_bridge.py`) and desktop client (`desk`)
VERSION: 1.0 (#1666)
OWNER_PICO: juanwan99/pico
```

## 0. 定位

桌面端是 Pico 的另一只「手」，由侧边栏和工作台共用：

- 桌面端只执行动作、汇报结果与本机确认弹框，不放提示词、不放业务规则、不调模型。
- 服务端 `desk-bridge` 只负责一次票验身、握手定尺寸、按本人隔离登记与双向原样转发，不解析、不改写业务帧。

## 1. 端点、认证与隔离

### 1.1 桌面端 WebSocket 端点

- 地址：`wss://<service>/v1/desk-bridge/ws?ticket=<ticket>`
- 一次性票（`aud = "pico-desk"`）：
  - 由学校 SSO 签发（HS256），受众必须为精确单值 `"pico-desk"`，`leeway = 0`，签发默认 60 秒、服务端校验上限 180 秒，经 `EduSsoJtiRow` 一次性核销。
  - 跨受众一律拒（关闭码 `4401`，`auth.aud_mismatch`）：`pico-web` 票、API 票（如 `pico-api` 或无 `aud`）、`pico-browser` 票、多受众票拿来连 `desk-bridge` 一律拒；反之，`pico-desk` 票拿去 `/v1/edu-sso/consume` 或 `/v1/browser-bridge/ws` 也一律拒。
  - 缺票 → `4401`（`auth.missing: ticket required`）；过期票 → `4401`（`auth.expired: ticket expired`）；重复使用同一张票 → `4401`（`auth.invalid: ticket already used`）。
- **不核 Origin**：桌面端没有可信浏览器来源，只认一次性 `pico-desk` 票。入口立即清空 ASGI `query_string`，避免日志落票。
- **票过期只管握手**：握手通过并建立连接后，不因票过期断开。

### 1.2 连接登记与 `kind` 隔离

- 与 `browser-bridge` 共用同一进程内连接登记表，索引键为 `(school_id, membership_id, kind)`。
- `kind` 只由已验票受众决定（`pico-browser` → `"browser"`，`pico-desk` → `"desk"`），绝不读取客户端自报字段。
- 同人替换规则（同一人 + 同一 `kind`）：
  - 同一位老师的浏览器插件（`browser`）与桌面端（`desk`）可以同时在线，互不顶替、互不阻塞。
  - 同一位老师再连一条新的 `desk` 且通过 `hello` 握手后，旧 `desk` 连接及占用它的内部连接以关闭码 `4001`（`replaced by new connection`）关闭，并触发一次断开回调（原因 `"replaced"`）；该老师的 `browser` 连接及其他老师的连接不受影响。
  - 验票失败或 `hello` 握手失败不会顶替该老师现有健康的 `desk` 连接。

### 1.3 内部调用方 WebSocket 端点

- 地址：`/internal/desk-bridge/ops/{connection_id}`
- 守门条件：
  1. 仅限本机回环连接，且请求头 `x-pico-runner-token` 匹配内部令牌（否则 `4401` `auth.denied`）。
  2. 请求头必填 `x-pico-school-id`、`x-pico-membership-id`（缺失则 `4403` `auth.principal_required`）。
  3. 必须与登记连接归属本人一致（否则 `4403` `auth.principal_mismatch`）。
  4. `kind` 隔离：本端点只认 `kind == "desk"`（拿 `browser` 连接号回 `4403` `bridge.kind_mismatch`）；反之 `/internal/browser-bridge/cdp/{connection_id}` 只认 `kind == "browser"`（拿 `desk` 连接号回 `4403` `bridge.kind_mismatch`）。
  5. 同一条连接同时只允许一个内部调用方占用（第二个连接回 `4403` `bridge.engine_busy`）。
- 配对成功后，服务端先给内部调用方发一帧摘要：

```json
{"t": "hello", "caps": ["computer"], "screen": {"w": 1280, "h": 720}}
```

- 之后两头所有文本帧与二进制帧逐帧原样转发，不解析、不改写。

## 2. 握手（`hello` / `hello_ok`）与截屏尺寸缩放

### 2.1 握手流程

验票通过并 `accept` 后，桌面端必须在 **10 秒** 内（`HELLO_TIMEOUT_SECONDS = 10.0`）发送首帧文本 JSON：

```json
{
  "t": "hello",
  "proto": 1,
  "app": "0.1.0",
  "os": "win11",
  "caps": ["computer"],
  "screen": {"w": 1920, "h": 1080}
}
```

校验与拒绝规则：

| 情况 | 服务端动作 |
|---|---|
| 10 秒内未收到首帧 | 关闭 `4408`（`desk.hello_timeout: hello timed out`） |
| 断开 / 非文本帧 / 非法 JSON / 非对象 | 关闭 `4400`（`desk.hello_invalid: invalid hello`） |
| `t != "hello"` | 关闭 `4400`（`desk.hello_required: first frame must be hello`） |
| `proto` 不是整数 `1`（含 `2`、`0`、`true`、字符串、缺失） | 先发 `{"t":"error","code":"proto_unsupported","msg":"桌面端版本太旧，请更新"}`，再关闭 `4400`（`desk.proto_unsupported: unsupported protocol`），不降级 |
| `app` / `os` 非非空字符串，`caps` 非字符串列表，`screen` 非含正整数 `w`/`h` 的对象 | 关闭 `4400`（`desk.hello_invalid: missing or invalid hello fields`） |

握手通过后，服务端完成登记（记录 `kind="desk"`、`caps` 与缩放后的 `screen`），并回：

```json
{"t": "hello_ok", "proto": 1, "conn": "<connection_id>", "screen": {"w": 1280, "h": 720}}
```

### 2.2 截屏缩放公式（`1280 × 800` 框）

按主屏原始宽高 `w × h` 等比缩进 `1280 × 800`，**不放大**，四舍五入取整：

```text
s = min(1, 1280 / w, 800 / h)
W = round(w * s)
H = round(h * s)
```

5 组标准算例：

| 主屏原始尺寸 `w × h` | 缩放系数 `s` | 协商截屏与坐标空间 `W × H` |
|---|---|---|
| `1920 × 1080` | `1280 / 1920` | `1280 × 720` |
| `1920 × 1200` | `1280 / 1920` | `1280 × 800` |
| `1366 × 768` | `1280 / 1366` | `1280 × 720` |
| `1024 × 768` | `1` | `1024 × 768` |
| `3840 × 2160` | `1280 / 3840` | `1280 × 720` |

## 3. 文本帧协议（JSON）

所有控制与结果消息均使用 UTF-8 JSON 文本帧，按 `t` 区分：

| `t` | 方向 | 形状与说明 |
|---|---|---|
| `op` | Pico → 桌面端 | `{"t":"op","id":"<op_id>","task":"<task_id>","task_title":"<要办的事>","op":"<op_name>","args":{...}}` |
| `result` | 桌面端 → Pico | 成功：`{"t":"result","id":"<op_id>","ok":true,"data":{...}}`；失败：`{"t":"result","id":"<op_id>","ok":false,"code":"<错误码>","msg":"<说明>"}` |
| `wait_user` | 桌面端 → Pico | `{"t":"wait_user","id":"<op_id>","ask":"<本机弹框提示文案>"}`（弹框等待老师点击期间先回） |
| `event` | 桌面端 → Pico | `{"t":"event","kind":"user_interrupted\|settings_changed\|logout",...}` |
| `cancel` | Pico → 桌面端 | `{"t":"cancel","id":"<op_id>"}`（取消指定进行中的动作） |
| `stop` | 桥 / Pico → 桌面端 | `{"t":"stop"}`（停下当前动作并清理执行态，不断开桌面端连接） |

### 3.1 `op` 帧 `task_title` 约定

- `op` 帧**每帧都必填** `task_title`。
- `task_title` 是老师看得懂的一句话，长度 **≤ 40 字**，同一 `task` 内保持不变。
- `task_title` 由 Pico 发帧方填写；`desk-bridge` 逐帧原样转发，不补全、不改写。

### 3.2 桌面端本机确认弹框规则（桌面端实现）

1. 同一 `task` 收到第一个动作时，桌面端先弹出本机确认框：
   `助手要操作你的电脑：<task_title> [允许] [不]`
2. 弹框等待老师点击期间，桌面端先向 Pico 回 `wait_user`。
3. 老师点「不」→ 回 `result`：`{"t":"result","id":"...","ok":false,"code":"user_denied","msg":"..."}`。
4. 弹框等待老师点击期间，如又收到其它 `op`，一律立即回 `result`：`ok: false, code: "busy"`。
5. 老师点「允许」后，本次 `task` 内后续动作直接执行，不再逐个弹框询问。
6. 若老师主动打断（桌面端发出 `{"t":"event","kind":"user_interrupted"}`），此后同一 `task` 再来动作时**必须重新弹框询问**。

## 4. 二进制帧格式

用于传输截屏 PNG 等二进制负载，帧结构固定为：

```text
+------------------+----------------------------+------------------+
| 4 bytes uint32BE | N bytes UTF-8 JSON header  | payload bytes    |
| (N = header len) | {"id":"…","seq":0,"last":…}| (raw chunk data) |
+------------------+----------------------------+------------------+
```

- 前 4 字节为无符号大端整数 `N`，表示紧随其后的 UTF-8 JSON 头字节长度。
- JSON 头形如 `{"id": "<op_id>", "seq": 0, "last": true}`：`seq` 从 `0` 递增，最后一块 `"last": true`。
- 截屏返回顺序：桌面端先发文本帧 `result`（`ok: true`，`data: {"w": W, "h": H, "format": "png", "bytes": <总字节数>}`），随后发送一个或多个二进制帧传输 PNG 字节，最后一块标记 `"last": true`。
- 桥对二进制帧逐帧原样转发，不拆包、不改写。

## 5. 鼠标键盘动作表（`op: "computer"`，v1 共 13 项）

`op` 为 `"computer"` 时，`args` 沿用 Claude computer use 入参原样（`args.action` 区分动作），Pico 原样转发不改字段名。

| `action` | 参数（`args` 内字段） | 返回 |
|---|---|---|
| `screenshot` | — | 文本 `result`（`data: {w, h, format: "png", bytes}`）+ 二进制 PNG，尺寸 `W × H` |
| `left_click` | `coordinate: [x, y]`；可选 `text`（按住的修饰键，如 `shift`） | `ok` |
| `right_click` | `coordinate: [x, y]`；可选 `text`（按住的修饰键，如 `shift`） | `ok` |
| `double_click` | `coordinate: [x, y]`；可选 `text`（按住的修饰键，如 `shift`） | `ok` |
| `triple_click` | `coordinate: [x, y]`；可选 `text`（按住的修饰键，如 `shift`） | `ok` |
| `mouse_move` | `coordinate: [x, y]` | `ok` |
| `left_click_drag` | `start_coordinate: [x, y]`、`coordinate: [x, y]` | `ok` |
| `scroll` | `coordinate: [x, y]`、`scroll_direction`（`up`/`down`/`left`/`right`）、`scroll_amount`（≥ 1 的整数）；可选 `text` | `ok` |
| `type` | `text` | `ok` |
| `key` | `text`（xdotool 写法，如 `ctrl+s`、`Return`） | `ok` |
| `hold_key` | `text`、`duration`（秒） | `ok` |
| `wait` | `duration`（秒） | `ok` |
| `cursor_position` | — | `data: {"x": x, "y": y}` |

坐标与边界规则：

- 所有坐标均处于握手协商的 `W × H` 缩放空间；桌面端按比例换算回主屏真实像素坐标执行；多屏环境 v1 只管主屏。
- 坐标越界或参数不合法时回 `ok: false, code: "bad_args"`。
- 上表 13 项之外的动作（如 `middle_click`、`left_mouse_down`、`left_mouse_up`、`zoom` 等）一律回 `ok: false, code: "not_supported"`。

## 6. 错误码表

| 错误码 | 含义 |
|---|---|
| `user_denied` | 老师在确认弹框中点击了「不」，拒绝本次操作 |
| `not_allowed` | 动作或目标不在本机允许策略/目录范围内 |
| `not_found` | 目标文件、应用或句柄不存在 |
| `too_large` | 返回内容或待上传文件超过大小上限 |
| `busy` | 当前正在等待老师确认弹框或已有互斥动作执行中 |
| `interrupted` | 执行过程中被老师打断或收到 `cancel` / `stop` |
| `bad_args` | 参数缺失、类型不对或坐标超出 `W × H` 范围 |
| `not_supported` | 当前桌面端版本或平台不支持该动作 |

## 7. 文件与应用类动作约定（协议预留，本步不写服务端代码）

后续扩展预留以下动作名，统一复用本通道的文本帧信封与错误码：

- 文件操作：`fs.list`、`fs.search`、`fs.read`、`fs.pick`
- 应用与系统：`app.list`、`app.open`、`screen.capture`、`print.file`

隐私与传输红线：

- **绝对路径不出本机**：目录与文件引用只能使用逻辑根目录加相对路径 `{"root": "<root_id>", "rel": "<relative_path>"}`，或使用老师通过 `fs.pick` 本机文件选择器选出的临时句柄 `pick_id`。
- **`fs.read` 不经 Pico 传文件字节**：桌面端直接走校务文件上传接口上传文件，`result` 只回文件号、文件名与字节大小（`file_id`、`name`、`size`）。

## 8. 断开语义

- **桌面端断开**：服务端关闭占用该连接的内部 WebSocket（关闭码 `4000`），登记记录标为 `disconnected` 并移出活跃表，触发断开回调且**只触发一次**。
- **内部调用方断开**：服务端解除内部调用方绑定、清空回调与待发队列，保留桌面端连接（状态仍为 `connected`），并向桌面端发送 `{"t": "stop"}`；之后可再接下一个内部调用方。若发送 `{"t": "stop"}` 失败（桌面端已断），转入桌面端断开流程并标记 `disconnected`。
- **票过期**：仅在初始握手阶段校验，已建立的连接不会因票过期被断开。
