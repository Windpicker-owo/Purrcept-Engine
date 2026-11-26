# B 站只读插件（`local/bilibili:factory`）

B 站插件位于仓库根目录的 `plugins/bilibili/`（随 Git 仓库提供，不随 wheel 分发），提供只读的推荐流、搜索、分 P 观影（分镜截图 + 字幕/转写）与评论阅读能力，挂载在 `me.phone.bilibili.*` 下。

---

## 启用方式

在 `purrcept.toml` 中追加以下配置，并确保前台模型声明了图片支持（`supports_contents = ["text", "image"]`）：

```toml
[[plugins]]
instance_id = "bilibili"
entry = "local/bilibili:factory"

[plugins.config]
adapter = "web"

[plugins.config.adapter_config]
cookie = "${PURRCEPT_BILIBILI_COOKIE:-}"
# proxy = "http://127.0.0.1:10808"          # 可选 HTTP(S) 代理
# asr_model = "models/ggml-base.bin"        # 可选：为无字幕视频启用本地 ffmpeg whisper 转写
```

配置完成后运行 `uv run purrcept-engine catalog` 确认 `me.phone.bilibili.*` 已就绪。

---

## 两种内置数据源

### 1. `web`（实时网页接口）

- `cookie` 可选，建议通过环境变量注入；仅发往 B 站 API，不附带到外部 CDN 请求。
- 字幕优先读取对应分 P（CID）的中文网页字幕轨；视频读取优先选用低码率完整 AVC 轨（单次上限 64 MiB）。
- 配置 `asr_model` 后，对缺少字幕的视频片段可借助带 `whisper` 滤镜的本机 `ffmpeg` 与 [Whisper.cpp 模型](https://huggingface.co/ggerganov/whisper.cpp) 按请求窗口自动转写台词。缺少字幕和转写时仍会返回对应窗口的分镜截图。
- 遇到站点限流（HTTP 412 / 429）时直接返回明确错误，不会死循环重试。

### 2. `manifest`（本地离线快照）

适合离线演示或自定义素材库。将 `adapter` 改为 `"manifest"` 并指向本地 JSON 清单：

```toml
[plugins.config]
adapter = "manifest"

[plugins.config.adapter_config]
path = "bilibili/manifest.json"
```

清单示例（媒体路径相对清单所在目录）：

```json
{
  "videos": [
    {
      "bvid": "BV1xx411c7m9",
      "title": "相机操作示例",
      "uploader": "演示账号",
      "parts": [
        {"page": 1, "cid": 11, "title": "原理", "duration": 30},
        {"page": 2, "cid": 22, "title": "操作", "duration": 60}
      ]
    }
  ],
  "recommend": ["BV1xx411c7m9"],
  "comments": {
    "BV1xx411c7m9": [
      {"rpid": "1", "author": "观众甲", "text": "第 12 秒开始演示。", "likes": 8},
      {"rpid": "2", "author": "观众乙", "text": "第 20 秒能看到结果。", "root_rpid": "1"}
    ]
  },
  "materials": {
    "BV1xx411c7m9": {
      "11": {"file": "part-1.mp4"},
      "22": {
        "file": "part-2.mp4",
        "transcript": {
          "cid": 22,
          "source": "asr",
          "lines": [{"start": 12.3, "end": 15.4, "text": "现在按下红色按钮。"}]
        }
      }
    }
  }
}
```

---

## 主脑可用能力（`me.phone.bilibili.*`）

| 能力 | 调用示例 | 说明 |
| --- | --- | --- |
| `feed` | `await me.phone.bilibili.feed(kind="recommend", limit=5)` | 读取推荐（`recommend`）、热门（`hot`）或相关视频（`related`，需传 `video`） |
| `search` | `await me.phone.bilibili.search(query="相机")` | 搜索稿件，支持 `cursor` 翻页 |
| `watch` | `await me.phone.bilibili.watch(video="BV1xx411c7m9", page=2, start=12, end=28)` | 按时间窗口观看视频（默认最多 120 秒），返回最多 6 格分镜图、对应字幕及 `next_start` |
| `inspect` | `await me.phone.bilibili.inspect(video="BV1xx411c7m9", page=2, start=12, end=16)` | 精细查看最多 30 秒片段，单格分镜更清晰 |
| `comments` | `await me.phone.bilibili.comments(video="BV1xx411c7m9", order="hot", root_rpid=None)` | 读取热门/最新顶层评论或指定评论的楼中楼回复 |

`video` 参数同时接受 BV 号、完整 B 站视频链接及包含链接的分享文本。

---

## 替换自定义数据源

可将 `adapter` 指向已安装包中的异步工厂 `your_package:build_source`（签名 `async def build_source(base_dir: Path, config: JsonObject) -> BilibiliSource`），具体协议定义见 [`plugins/bilibili/source.py`](../../plugins/bilibili/source.py)。
