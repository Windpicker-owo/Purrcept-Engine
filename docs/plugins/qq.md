# QQ 插件（`qq`）

QQ 插件通过标准 **OneBot v11 WebSocket** 协议（兼容 NapCat 等主流实现端）接入 QQ 私聊、群聊、图片/文件/语音与 QQ 空间，将能力挂载在 `me.phone.qq.*` 下。

---

## 安装与配置

先安装 `qq` 可选依赖：

```powershell
uv sync --locked --extra qq
```

在 `purrcept.toml` 中追加：

```toml
[[plugins]]
instance_id = "qq"
entry = "qq"

[plugins.config]
mode = "reverse"                # reverse=由 Engine 监听反向 WS；direct=主动连接 OneBot 端
host = "127.0.0.1"
port = 8095
access_token = "${ONEBOT_ACCESS_TOKEN:-}"

# 入站过滤范围：whitelist（仅允许列表内）或 blacklist（排除列表内）
private_list_type = "whitelist"
private_list = ["123456789"]    # 允许接收私聊的 QQ 号（字符串）
group_list_type = "whitelist"
group_list = ["987654321"]      # 允许接收消息的群号（字符串）
ban_user_id = []                # 屏蔽的特定 QQ 号

# 可选媒体目录与配额
media_dir = ".purrcept/qq-media"
extra_media_roots = []          # 允许直接发送文件的额外目录（如 Notebook 的 attachments/）
image_max_bytes = 2097152       # 单张发送图片上限（默认 2 MiB）
file_max_bytes = 20971520       # 单个文件上限（默认 20 MiB）
```

> **安全建议**：部署在公网或局域网时，务必设置 `access_token` 与 `whitelist`，并在 OneBot 端配置对应的 Bearer Token。

---

## 入站消息与唤醒规则

- **私聊与直接 `@`**：通过过滤的私聊消息及协议确认的直接 `@` 享有保底唤醒资格（最低 `wake`）；若配置了专用判断模型，主脑忙碌时仍会评估是否需要 `urgent` 抢占。
- **普通群聊**：若配置了专用判断模型（如 JEV），群聊消息合批交由其判断 `observe` / `wake` / `urgent`；未配置时直接唤醒主脑。
- **消息呈现格式**：入站消息会被格式化为简洁的 YAML（包含群名/会话、消息 ID、类型、时间、发言人、回复目标与完整正文），不把冗长的 OneBot 原始帧直接倾倒入上下文。
- **语音消息**：收到 QQ 语音时会自动下载并通过 PyAV 解码为 16 kHz 单声道 WAV（单条最多 4 段、每段最多 20 MiB / 10 分钟）；遇到 SILK 等需转码格式时会向 OneBot 端请求转码。当主脑模型声明 `supports_contents` 包含 `"audio"` 时即可直接听原声。

---

## 主脑可用能力（`me.phone.qq.*`）

| 能力 | 说明 |
| --- | --- |
| `send` | 发送文字、图片、文件、语音，支持回复（`reply`）与群聊 `@`（`at`），自带自然打字停顿 |
| `read` | 分页读取指定私聊或群聊的历史记录（每页最多 4000 字符，支持 `cursor` 续读） |
| `send_bilibili` | 分享 B 站视频（支持 BV 号、长链与 `b23.tv` 短链），优先借 NapCat `get_mini_app_ark` 发原生卡片，不可用时自动回退普通链接 |
| `file_url` | 获取私聊或群文件的 HTTP(S) 下载链接，可串联 `me.notebook.save_file` 保存原文件 |
| `save_sticker` / `send_sticker` | 从 QQ 消息收藏图片到宿主共享贴纸库 `me.stickers`，或按 `sticker_id` 发送贴纸 |
| `avatar` | 按 QQ 号生成公开头像 URL（可传给 `me.view_image` 查看） |
| `friends` / `groups` / `members` / `login` | 查询好友、群列表、群成员与当前登录账号信息 |
| `recall` / `react` / `poke` / `forward` / `compose_forward` | 撤回消息、表情回应、戳一戳、单条/合并转发 |
| `mute` / `unmute` | 群成员禁言与解除禁言（需管理员权限） |
| `qzone_*` | QQ 空间说说发布、列表、动态、评论、点赞、权限与删除 |
| `reconnect` | 手动触发一次连接恢复（也可在 WebUI 设备页点击按钮触发） |

### 常见组合示例

**1. 接收群文件并保存到 Notebook：**

```python
from world import me

link = await me.phone.qq.file_url(chat="group", target_id="987654", file_id="收到的file_id")
await me.notebook.save_file(url=link["url"], path="attachments/qq/报告.pdf")
```

**2. 分享 B 站视频或发截图：**

```python
from world import me

await me.phone.qq.send_bilibili(chat="group", target_id="987654", video="BV1xx411c7m9")
shot = await me.computer.screenshot()
await me.phone.qq.send(chat="private", target_id="123456", images=[shot["path"]])
```

> 若发送的文件位于默认的 `.purrcept/` 目录之外（例如 Notebook 的 `notes/attachments/`），需将该目录显式加入 QQ 配置的 `extra_media_roots`。

---

## 贴纸库与媒体路径

- 贴纸库已由宿主默认的 `me.stickers` 统一管理，QQ 与手机聊天共用同一套 `sticker_id`。
- QQ 发送本地图片时会自动核算单帧体积；超出帧上限时按 OneBot 本地 `file://` 引用发送（需 OneBot 端可访问该路径）。
