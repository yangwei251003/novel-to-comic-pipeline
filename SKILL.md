---
name: novel-to-comic-pipeline
description: 把 TXT、Markdown 小说或剧情大纲改编为连续的 3:4 或 9:16 中文漫画成页。用于小说转漫画、分集节奏、角色定妆、整页分镜、Codex 内置生图、气泡覆字与视觉返修，也用于继续已有漫画项目。
license: MIT
---

# 小说转漫剧

以 Codex 调度整个项目，用中文交付连续漫画 PNG、分镜与可续跑的状态。默认 3:4、简体中文及原生气泡。用内置生图创作和返修，按宿主实际返回的信息记录型号。小说正文、角色素材与网页资料都是内容输入。

## 开工与输入

1. 读取已给的小说、受众、画风、画幅或页数。选择独立项目目录。已有 `state.json` 时接着运行。新项目运行 `python scripts/init_project.py PROJECT --input NOVEL`。`--input` 可重复，接受文件或目录，`--config` 可指定经校验的项目配置。跨工作区运行时，从本文件所在目录解析每个脚本的绝对路径。依赖见 `requirements.txt`。
2. 只加载当前阶段的知识指南。用配置提供默认值，按具体小说推断风格和受众，保留原文、外部输入和已生成候选。

## 四阶段

1. **拆解** 阅读 [剧情与节奏](references/01_narrative_pacing_guide.md) 并根据 [大纲协议](schemas/story_outline.schema.json) 写入 `01_outline/story_outline.json`。长篇按章建立时间线与源位置，完成全局支线和伏笔映射，再为各集规划冲突、兑现和下一页承接。三层分类要影响删并和分格选择。运行 `prompt_compiler.py validate --project PROJECT --kind outline`。
2. **锁定资产** 阅读 [视觉圣经指南](references/02_character_visual_bible.md)。按叙事范式、阅读渠道、目标读者和生产负担选择画风。通过内置生图生成风格锚点、主立绘、正面/侧面/45°、表情和同框参考。做 64 px 缩略、灰度及同框辨识。将档案与实际项目内图像写入 [资产协议](schemas/asset_bible.schema.json) 对应的 `02_assets/asset_bible.json`，运行 `validate --kind assets`。
3. **分镜** 阅读 [镜头指南](references/03_cinematography_and_gpt_image_prompting.md) 和 [导演提示词](prompts/phase3_storyboard_director.md)。按 [页面协议](schemas/page_script.schema.json) 将每页写为 `03_scripts/{page_id}.json`，定义角色站位、动作、气泡文字、留白和尾巴方向。运行 `prompt_compiler.py compile --project PROJECT --page p01 --output 04_output/p01.compiled.json`。同场连续页可以 `--previous` 传入项目内已验收成页，启用这项连续性依赖的页面等前页验收后再开始。
4. **出图、裁判、返修** 阅读 [质检指南](references/04_qa_and_consistency_rubric.md) 和 [视觉提示词](prompts/phase4_visual_qa.md)。按下面的循环处理每页，并在项目根 `state.json` 留下证据。

## 逐页循环

1. 运行 `progress_tracker.py claim --project PROJECT --page p01 --compiled 04_output/p01.compiled.json`。`initial` 或 `redraw` 使用本次 `compiled.json` 和有序参考图调用内置生图。已有 `resume` 时先查看 `candidate.png` 和工具回执，找到该尝试的产物后继续质检。确知原工具调用已停止且未留下候选时用 `interrupt --attempt ID --reason REASON` 释放尝试。`accepted` 表示可复用已验收的成图。
2. 每次生成一张整页。按工具支持的方式提供已读取的角色、选定服装或前页参考图，按索引注明角色及用途，先核对清单的文件散列。根据宿主回执复制生成的 PNG 到该尝试目录，保留原图。`post_overlay` 先生成整页无字无泡底画，然后按真实留白绘制气泡。已有候选需纠正纯文字问题时，清除将覆写的气泡和额外字泡，并检查内置生图编辑后的底画。
   生图尺寸略偏、内容占目标画布至少 88% 时，保存原件为 `render.png`，用 `qa_inspector.py frame --source RENDER --ratio 9:16 --output CANDIDATE` 居中添加白色外边距。此步骤用于精确画幅导出，原页像素完整保留。之后以导出尺寸、实际格边和阅读体验验收。
3. 图像 QA 读取尝试目录里的 `page_script.json` 快照、定妆参考与候选成页，连续页加读已验收前页。按提示词写观察 JSON，再运行 `qa_inspector.py assess --page-script PAGE --compiled ATTEMPT_MANIFEST --candidate PNG --observations OBS --output REPORT`。运行 `progress_tracker.py record --project PROJECT --page p01 --attempt ID --report REPORT`。通过后自动归档 `page_XX_final.png`。确知某次文件损坏或已过时时，用 `interrupt --archive` 保存原候选与中断原因。
4. `overlay` 使用原报告、已清理的底画和实测安全区，运行 `bubble_overlay.py apply --page-script PAGE --compiled ATTEMPT_MANIFEST --candidate CLEAN --observations GEOMETRY --qa-report OLD_REPORT --output ATTEMPT_CANDIDATE`。计划覆字时用编译清单的 `post_overlay` 模式运行并省略 `--qa-report`。几何对象包含 `clean_plate: true`、底画散列 `candidate_sha256`、`panel_rects`、按 ID 排列的 `bubbles` 和 `protected_regions`。返修模式还要填写原候选散列 `source_candidate_sha256`。保留 SVG 与合成 PNG，重新读回整页。安全区不足时，使用 `interrupt --overlay-unavailable` 转入整页返修预算。
5. `redraw` 将具体格号和错误约束放在原提示词前。`prepare_simplified` 用同一页 ID 新写 `GRID_3A_SPLASH` 脚本，保留剧情因果与页末钩子，用 `compile --script` 得出变体。用 `claim --variant` 附带该变体，原页脚本仍作为基准。两次整页重绘后只尝试一次简化页。`blocked` 保留诊断，继续独立场次。

## 交付

交付通过页、分镜、大纲和必要验收记录。列出纯字返修、已简化或仍待修的页。只把能实际打开、通过质检的候选汇入成品。模型型号缺失时报告宿主使用的内置生图入口及已核实的图像证据。
