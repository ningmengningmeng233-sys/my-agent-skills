# 中文字体（烧字幕避免方块字）

FFmpeg 烧字幕（`ass`/`subtitles` 滤镜，libass）需要一份真实中文字体，否则中文会渲染成
方块/豆腐块。`renderplan/ffmpeg_pipeline.py::resolve_cjk_font()` 按以下顺序自动解析字体：

1. 命令行 `--subtitle-font <path>`（显式指定）；
2. 环境变量 `SUBTITLE_FONT_PATH`；
3. **本目录** `skills/media-assembly/assets/fonts/`（`*.ttc/*.ttf/*.otf`，放入即优先使用）；
4. Windows 常见中文字体：`C:/Windows/Fonts/msyh.ttc`（微软雅黑）、`simhei.ttf`（黑体）、`simsun.ttc`（宋体）；
5. Linux 开源中文字体：`/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc`、
   `/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc`、`/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc` 等。

找不到任何中文字体时 `resolve_cjk_font()` 返回 `None`，烧入的中文会变方块——此时请自行放入开源字体。

## 放置方法

- **自行放入**：把任意开源中文字体（思源黑体 Source Han Sans / Noto Sans CJK / 文泉驿）文件
  直接拷进本目录（`assets/fonts/`），运行 `resolve_cjk_font()` 会优先命中。
- **Windows**：系统自带微软雅黑/黑体，通常无需额外操作；本目录放字体用于固定风格。
- **Linux（Ubuntu/Debian）**：

  ```bash
  sudo apt-get update
  sudo apt-get install -y fonts-noto-cjk        # 思源黑体 / Noto Sans CJK
  # 或文泉驿：sudo apt-get install -y fonts-wqy-zenhei
  ```

## 许可提示

本目录**不随包分发字体二进制**（开源中文字体体积大且各自有独立许可）。请按你所用字体的
许可条款（如 SIL Open Font License）自行获取与放置；本包自有内容仍为 MIT。
