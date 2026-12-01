# 3 镜零费演练（`examples/3-shot-demo/`）

一个**零费用、断网可跑通**的端到端短剧合成样片演练：完全用真实 FFmpeg 拼出可播放的
`final.mp4`，全程不触达任何付费接口。

## 文件

| 文件 | 用途 |
|---|---|
| `storyboard.json` | 3 个真实短剧镜头分镜（严格符合 `vendor/schemas/storyboard.schema.json`） |
| `dubbing.json` | 配音对齐单（3 句台词 + 计划秒数） |
| `asset_ledger.json` | 资产总账（人物/场景/道具条目） |
| `run_rehearsal.py` | 一键演练脚本：plan → 演练镜头 → 配音 → lip-sync=off → FFmpeg 拼片 → ffprobe 验证 |

## 一条命令跑通

在技能根目录（`skills/media-assembly/`）执行：

```bash
# 默认 synthetic 配音（FFmpeg 合成真 48kHz WAV，零费、断网可跑）
python examples/3-shot-demo/run_rehearsal.py --tts synthetic --out .lemon/3shot

# 用 Edge-TTS 真配音（需 pip install "edge-tts>=7.3.0"，且本机可联网）
python examples/3-shot-demo/run_rehearsal.py --tts edge --out .lemon/3shot
```

产出（`--out` 目录内）：

- `final.mp4`：1080×1920 30fps yuv420p H.264 + AAC 48kHz 立体声，含剧本原文字幕、-14 LUFS 响度归一；
- `subtitles.srt`：标准字幕（按各规范化分段真实累计时间轴）；
- `delivery_manifest.json`：交付件相对路径、字节数、SHA-256、ffprobe 规格摘要与实测 LUFS。

脚本最后会打印 ffprobe 验证报告（分辨率/帧率/像素格式/时长/音轨/响度）。

## 演练镜头是怎么来的

- 视频：`RehearsalVideoAdapter` 用真实 `ffmpeg -f lavfi color=…` 生成 1080×1920 纯色 H.264 MP4（真 MP4，不是占位桩）；
- 配音：`SyntheticTtsAdapter` 用 `ffmpeg -f lavfi sine=…` 生成真 48kHz 立体声 WAV；
- 拼片：`assemble --assemble-mode ffmpeg` 逐镜规范化 → 拼接 → 烧字幕 → 响度归一 → 交付清单。

## 换成真实海螺（MiniMax）接口：先预览确认，再付费

零费演练验证链路后，切真实海螺异步视频接口时，**必须先预览估价并人工确认**才发付费请求
（防重复扣费，5 元硬上限）：

```bash
# 1) 只算估价、打印中文预览表，不发出任何付费请求
python -m renderplan preview --plan .lemon/3shot/render_plan.json \
  --budget-cap 5.0 --unit-cost-cny 0.8 --out .lemon/3shot/preview.json

# 2) 设置海螺凭据（缺凭据/仍为 REPLACE 时构造即抛 BLOCKED-CRED）
#    set MINIMAX_API_KEY=<你的 key>   （PowerShell: $env:MINIMAX_API_KEY="<key>"）

# 3) 审阅预览、确认费用后，带 --confirm-spend 才真正提交；超预算需显式 --allow-over-budget
python -m renderplan run --plan .lemon/3shot/render_plan.json --stage video \
  --video-provider minimax --confirm-spend --budget-cap 5.0 --out .lemon/3shot

# 4) 真实配音与拼片
python -m renderplan run --plan .lemon/3shot/render_plan.json --stage tts --tts-provider edge --out .lemon/3shot
python -m renderplan run --plan .lemon/3shot/render_plan.json --stage assemble --assemble-mode ffmpeg --out .lemon/3shot
```

> 海螺任务台账落在 `<out_dir>/minimax_tasks.json`：断点续跑只轮询既有 `task_id`、**绝不重复提交扣费**；
> 超过 7 天的未完成任务标记 `EXPIRED` 并停下，不静默重提。
