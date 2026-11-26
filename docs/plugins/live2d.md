# Live2D 身体表达（`live2d`）

`live2d` 插件通过 VTube Studio（VTS）公开 WebSocket API 驱动 Live2D 模型的表情、注视、待机呼吸、眨眼、语音韵律点头/摇头与口型同步。

---

## 1. 安装依赖与配置

```powershell
uv sync --locked --extra live2d
```

先在 VTube Studio 中开启插件 API（默认端口 `8001`），再在 `purrcept.toml` 中追加：

```toml
[[plugins]]
instance_id = "live2d"
entry = "live2d"

[plugins.config]
vts_url = "ws://127.0.0.1:8001"
profile_path = ".purrcept/live2d/profile.json"
token_path = ".purrcept/live2d/token"
sample_rate = 32000
reaction_seconds = 4.0
frame_hz = 30.0
# ovr_library = "C:/path/to/OVRLipSync.dll"    # 可选：启用 OVR 15 通道视素分析（独立子进程加载）
```

首次连接时 VTube Studio 会弹出原生插件授权确认框，同意后令牌会自动保存在 `token_path`。

---

## 2. 模型校准文件（`profile.json`）

在 `profile_path` 创建校准 JSON，填入当前 VTS 模型的真实 `model_id` 以及自定义输入参数绑定（并在 VTS 模型设置中将这些输入绑定到对应 Live2D 参数）：

```json
{
  "model_id": "替换为实际VTS模型ID",
  "bindings": [
    {"parameter": "PurrceptMouth", "sources": {"mouth_open": 1.0}, "minimum": 0.0},
    {"parameter": "PurrceptSmile", "sources": {"smile": 1.0}},
    {"parameter": "PurrceptHeadX", "sources": {"head_x": 1.0}},
    {"parameter": "PurrceptHeadY", "sources": {"head_y": 1.0}}
  ],
  "lip_sync_offset_ms": 0.0,
  "gaze": {"head_x": 0.8, "head_y": 0.8, "body_x": 0.3, "body_y": 0.3},
  "focus": {
    "audience": [0.0, 0.0],
    "chat": [-0.65, -0.1],
    "game": [0.5, 0.0],
    "work": [0.25, -0.45],
    "speaker": [0.0, 0.08],
    "away": [-0.35, 0.25]
  }
}
```

---

## 3. 表达驱动方式

### 主动姿态调用（`me.live2d.apply`）

```python
from world import me

await me.live2d.apply(intent={"valence": 0.4, "gesture": "nod", "effort": 0.3})
```

- 情绪与注视支持局部更新：省略或传 `None` 保持原状态不变，显式传 `0` 回归中性，`gesture="none"` 取消当前动作。
- `effort` 控制动作力度（`0.0` 柔和放松，`1.0` 明显强调）。

### 语音韵律与口型同步

配合 `microphone` 插件调用 `me.microphone.speak(text=..., body={"delivery": "explain", "effort": 0.2})` 时：
- 本地 `prosody.py` 对调音后的 PCM 做能量与停顿分析，按媒体时钟驱动柔和的交流动作（`neutral` / `explain` / `question` / `deny` / `emphasize`）。
- 口型控制器对能量或可选 OVR 视素施加开合惯性与短间隙保持，跟随实际播放器进度同步；语音中断时会立即平稳闭口。

### 语境情绪与注视联动（配合专用判断模型）

当同时配置了 `[subject].attention`（`kind = "decision"`，如 JEV）时，同一次注意判断请求会自动附带 `emotion`（中性、友好、关切、好奇、兴奋、不悦）与 `focus`（观众、聊天、游戏、工作、发言者、移开）选项，高置信度结果会作为自然基线同步推送给 Live2D，不额外增加模型调用次数；显式 `apply` 或语音表演始终优先于语境基线。

---

## 4. 动作风格调校与实时预览

可在 `[plugins.config.style]` 中调整动作节奏（如 `default_effort`、`head_turn_seconds`、`body_response_seconds`、`mouth_open_scale`、`blink_interval_seconds`、`motion_scale`、`idle_motion_scale` 等）。

更推荐通过图形界面实时微调并热更新偏好文件（默认保存为 `<profile>.preferences.json`，运行期间约每秒自动热加载，无需重启 Engine）：

- **主 Web 管理后台**（`--extra web`）：进入 **设备 → Live2D 表演**，直接调节空闲自然微动（开关、间隔、视线与姿态幅度）、头/身/视线三轴基准偏移、默认睁眼程度，以及完整的口型同步参数（`Mouth Gain`、`Gamma`、`Mouth Form`、`Form Gain`、`Viseme Scale`、`Attack`、`Release`、`Gap Hold`）并保存热更新。
- **独立表演调节室**（避免与正式 Bot 同时连接同一模型）：

```powershell
uv run python -m purrcept_engine.app.live2d_studio --config purrcept.toml --port 8767 --audio sample.mp3
```
