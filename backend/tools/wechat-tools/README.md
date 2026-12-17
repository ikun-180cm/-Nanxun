# wechat-tools

> 一键清理截图脚本不在这里：它随 skill 发布，由采集脚本自动放到数据根目录，`<Root>\cleanup_screenshots.bat`。


微信聊天记录导出流程的配套工具。**独立目录**，不改动 DeepSeek Harness 的任何系统文件。

## 内容

```
wechat-tools\
  lib\                        依赖（RapidOCR + onnxruntime，约 120MB）
  ocr_batch.py                批量识别截图 -> TS/L/R/U 文本
  logs\                       安装日志
```

## 为什么要单独一个目录

OCR 依赖约 120MB，装在 DSH 的运行时里会污染共享环境、也会让 DSH 升级时更难判断依赖状态。这里用 `pip --target` 装到本地 `lib\`，脚本靠 `PYTHONPATH` 加载，互不干扰。

## OCR 怎么判左右

不是按文字位置，而是按**气泡底色**：

- 绿色气泡 → `R`（我）
- 灰色气泡 → `L`（对方）

按位置判会在长消息折行时出错：右气泡的第二行文字起点靠近中线左侧，会被误判成对方。底色不受折行影响。

## 用法

```powershell
$env:PYTHONPATH="$PWD\lib"   # 在 wechat-tools 目录下执行
python ocr_batch.py --shots "<数据根>\SUBJ\screenshots" --out "<数据根>\SUBJ\work\ocr"
```

可选参数：

| 参数 | 说明 |
|---|---|
| `--invert auto` | 深色主题自动反色重试（默认） |
| `--limit N` | 只处理前 N 张，用于试跑 |
| `--resume` | 跳过已存在的 .txt，中断后可续跑 |
| `--center-tol` | 时间戳居中判定容差 |

输出：每张图一个 `.txt`，`work\ocr_summary.json` 记录每张的识别字数、平均置信度、耗时。

## 已知限制

- **图片消息不产生文本行**（没有文字可识别），需要的话在校对页手补 `[图片]`
- **语音条**里的时长数字常被识别成 `"6 (c` 之类乱码，review 时改成 `[语音]`
- 深色主题的识别精度低于浅色，能切换就切浅色
