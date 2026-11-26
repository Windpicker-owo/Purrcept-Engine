# 安卓手机插件（`phone`）

`phone` 插件将 **Purrcept Go** 安卓客户端作为远程手机设备接入 Engine：聊天消息作为刺激进入主体世界，主体通过 `me.phone.chat.send` 主动回复或发起对话，同时支持双向媒体/贴纸/语音、头像同步以及显式授权后的屏幕读取与手势操作。

安卓端不运行 Engine，也不持有任何模型 API Key；通信全程采用带证书指纹校验的 TLS / WSS。

---

## 方式一：通过 Web 管理后台一键配置与扫码配对（推荐）

安装 `web` 与 `phone` 依赖（`uv sync --locked --extra web --extra phone`）并启用 WebUI：

1. 启动 Engine 并打开本机 Web 管理后台，进入 **设备 → 连接安卓手机**。
2. 首次使用时展开 **设置手机连接**，选择手机在局域网中可访问的电脑 IP 与端口（默认 `8766`），预览并保存（自动生成自签名 TLS 证书并备份原 `purrcept.toml`）。
3. 正常重启 Engine 让 Phone 监听器生效。
4. 回到设备页点击 **显示配对二维码**，在手机上打开 Purrcept Go 扫码核对电脑指纹后即可完成配对。

- 配对邀请默认有效 **2 分钟**，过期后点击按钮即可生成新二维码，无需重启 Engine；点击 **刷新配对二维码** 会立即作废旧码。
- 重装 App 或更换手机时，点击 **重新配对** 撤销旧设备凭据并生成新码（Engine 中的历史聊天记录会保留）。

---

## 方式二：命令行初始化与手动配置

```powershell
uv sync --locked --extra phone
uv run purrcept-phone init --address 192.168.1.10
```

命令会在 `.purrcept/phone/` 下生成证书和私钥。在 `purrcept.toml` 中追加：

```toml
[[plugins]]
instance_id = "phone"
entry = "phone"

[plugins.config]
listen_host = "0.0.0.0"
port = 8766
public_url = "https://192.168.1.10:8766"
certificate = ".purrcept/phone/phone-cert.pem"
private_key = ".purrcept/phone/phone-key.pem"
pairing_enabled = true
invitation_file = ".purrcept/phone-invitation.json"
```

确认 Windows 防火墙放行 TCP 8766 端口后启动 Engine。配对完成后建议将 `pairing_enabled` 设为 `false`。

**命令行撤销配对**（需先停止 Engine）：

```powershell
uv run purrcept-phone revoke --data-dir .purrcept-engine --instance-id phone
```

---

## 主脑可用能力（`me.phone.*`）

### 聊天、贴纸与头像（无需开启无障碍权限）

- `me.phone.chat.send(text=..., sticker_id=..., sticker=..., voice_base64=..., reply_to=...)`：发送文字、共享贴纸库图片（与 QQ 共用 `me.stickers`）、内置陪伴贴纸或语音波形气泡。手机离线时消息会先持久排队（返回 `queued`），上线后自动按序号补送。
- `me.phone.chat.history(...)`：查询手机聊天历史。
- `me.phone.chat.set_avatar(media_id=...)`：设置主体在 App 中的头像（传入已通过 `me.view_image` 接管的图片 `media_id`；不传参数则恢复默认头像）。

### 远程设备操作（需手机端显式开启设备操控权限）

```python
from world import me

await me.phone.connect()
screen = await me.phone.screen()
tap = await me.phone.tap(
    frame_id=screen["data"]["frame_id"],
    element_id=1,
    snapshot=True,
)
await me.phone.disconnect()
```

支持的能力包括：`connect`、`disconnect`、`screen`、`screenshot`、`apps`、`open_app`、`foreground`、`tap`、`swipe`、`input_text`、`key`。

- `screen` 返回的 `element_id` 仅在当前 `frame_id` 有效；若操作前界面已变化导致返回 `stale_frame`，需重新调用 `screen()` 读取最新界面再决策。
- `tap` 和 `swipe` 支持传入 `snapshot=True`，操作后自动附带更新后的屏幕快照。
- 网络重连会自动补送聊天记录并同步实时运行状态（如当前思考进度、Bot 头像），但不会自动恢复操控会话或重发未确认的设备操作。
