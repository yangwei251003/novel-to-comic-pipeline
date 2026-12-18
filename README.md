# 小说转漫剧全流程自动化

这是一个在 Codex 对话中工作的 Agent Skill。给它小说正文或故事大纲，Codex 会组织剧情、生成角色参考、写整页分镜、调用内置生图、逐字质检中文气泡，并在中断后继续。

<img src="examples/outputs/3x4/page_01_final.png" alt="原创样稿《回水声》的四格成页。维修师和调度员看到粉笔随水倒流。" width="420">

[查看《回水声》八张成页、逐字气泡报告和返修证据](examples/verification.md)

## 安装与第一次使用

把仓库克隆到个人的 `.agents/skills` 目录，或者把整个仓库文件夹拷贝到同一位置。有效路径以 `novel-to-comic-pipeline/SKILL.md` 结尾。安装 Python 3.10 以上版本及依赖后，用 `$novel-to-comic-pipeline` 调用。

Windows PowerShell

```powershell
$destination = Join-Path $env:USERPROFILE '.agents/skills/novel-to-comic-pipeline'
git clone https://github.com/yangwei251003/novel-to-comic-pipeline.git $destination
python -m pip install -r (Join-Path $destination 'requirements.txt')
```

macOS 或 Linux

```sh
git clone https://github.com/yangwei251003/novel-to-comic-pipeline.git ~/.agents/skills/novel-to-comic-pipeline
python -m pip install -r ~/.agents/skills/novel-to-comic-pipeline/requirements.txt
```

在 Codex 对话中附上 TXT 或 Markdown，并指定作品目标。

> $novel-to-comic-pipeline 请把这段小说改编成 3:4 中文漫画。先完成这段剧情的分集和定妆，再用内置生图出完整成页。

可提供故事大纲、已有角色图、目标阅读渠道、预期页数或 9:16 比例。要继续之前的工作，提供对应运行项目目录。需要部分出图时可直接给出页号或场次。

## 成页与数据

每个项目保留原作副本、大纲、角色资产、分镜和状态。`04_output` 按页保存提示词、原始候选、视觉报告与已通过的 PNG。支持四种固定的 3–5 格布局。原生气泡出错可先用内置生图清除相关旧气泡，再按实际留白排版。覆字保留可编辑 SVG。结构故障按页重绘并受次数限制。

| 文件入口 | 内容 |
|---|---|
| [SKILL.md](SKILL.md) | Codex 的执行和续跑顺序 |
| [references](references/) | 四份研究与制作指南 |
| [prompts](prompts/) | 整页分镜和视觉观察指令 |
| [schemas](schemas/) | 大纲、资产、整页分镜、质检协议 |
| [examples](examples/) | 原创《回水声》、可复现的项目输入和成页证据 |

### 独立检查分镜

例如，从这个仓库目录执行以下命令。它读取随仓发布的样稿项目并在该项目的 `04_output` 下保存编排指令。

```sh
python scripts/prompt_compiler.py validate --project examples/project --kind outline
python scripts/prompt_compiler.py compile --project examples/project --page p01 --output 04_output/p01.compiled.json
python -m unittest discover -s tests -v
```

脚本负责验证、编译、文字排版和进度。画面与视觉判断由 Codex 宿主完成。OpenAI 已公布 Codex 提供 Images 2.6。接口未返回单次任务的具体型号时，运行记录只声明内置生图并给出实际成图证据。 [OpenAI 发布公告](https://openai.com/index/introducing-images-2-6/)

2026-11-15 首版含原创《回水声》、两种画幅八张成页、四阶段指南、断点续跑和中文气泡返修。

## 许可

项目源码与原创样例使用 [MIT](LICENSE)。排字使用的 [Noto Sans CJK SC Regular](https://github.com/notofonts/noto-cjk/tree/f8d157532fbfaeda587e826d4cd5b21a49186f7c/Sans/OTF/SimplifiedChinese) 随附 [SIL Open Font License 1.1](assets/fonts/OFL.txt)，字体 SHA-256 为 `2c76254f6fc379fdfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b`。研究引用作品归各权利人所有。

## 使用与边界 · 按页复审

`python scripts/review_diff.py old/03_scripts new/03_scripts`。按 page_id 匹配，逐格检查角色、气泡和构图。增删格需整页复看。只比较脚本，不检测独立素材文件或生成图变化。
