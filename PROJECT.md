# DarkestTalk · 项目状态页

> **这是本项目的唯一入口。** 新会话先读这里，再看 `BACKLOG.md`，
> 需要细节时翻 `.workbuddy/memory/MEMORY.md`（工程事实）和 `CHANGELOG.md`（改动史）。
> 每次收工前更新「当前状态」与「最近改动」两节，别让它变成历史文档。

## 它是什么

把《暗黑地牢》的游戏日志与存档，实时转换成"电影镜头式"中文旁白的桌面工具。
Windows + Tk，玩家自己的 API key 直连模型（默认 deepseek-chat）。

三个常驻进程：

```
launch.py      编排：读存档 → 查映射库 → 起覆盖窗 → 起跟随进程
overlay.py     覆盖窗 + 设置台 + 世界知识编辑器（Tk 自绘，独立进程）
dd_scribe.py   跟随 app.log、解码存档、生成事实卡、拼 prompt、调模型
```

## 数据流

```
app.log ─────────────┐
persist.*.json ──解码─┴→ 场景 scene → 事实卡 facts → prompt → LLM
                                                    │
                                          live.txt ─┴→ overlay 逐字显示
                                          out/debug.jsonl（完整 system/user/output）
```

事实卡是**唯一事实来源**：模型只该写卡里有的东西。加字段 = 加可写内容，
这一层比堆提示词有效得多。

## 文件地图

**数据层**（`dd_scribe.py` 入口，按依赖从下往上：core → loc/data → scene → facts → llm）

| 文件 | 行数 | 管什么 |
|---|---:|---|
| `dts_core.py` | 264 | 存档解码、正则、文本清洗、小工具 |
| `dts_loc.py` | 331 | `Loc`：内部 id → 显示文字（含 `.loc2`、53 哈希反查） |
| `dts_data.py` | 556 | `Roster` / `Campaign` / `CurioWatch` |
| `dts_scene.py` | 1734 | `Scribe`：app.log → 场景 |
| `dts_facts.py` | 854 | 知识匹配、队伍档案、场景 → 事实卡 |
| `dts_llm.py` | 256 | prompt 组装、`Sink`、`call_llm` |
| `dd_scribe.py` | ~660 | 入口：参数、主循环、映射包维护、`--status` |

**界面层**（`overlay.py` 入口，两个 mixin 合成 `Overlay`）

| 文件 | 行数 | 管什么 |
|---|---:|---|
| `ov_common.py` | 227 | 常量、Win32 小工具、语言包 |
| `ov_view.py` | 1068 | 建窗、排版、逐字动画、置顶、拖拽 |
| `ov_pages.py` | 1718 | 设置台、路径、世界知识、提示词、调试、日志导出 |
| `overlay.py` | 51 | 入口：`class Overlay(OverlayPages, OverlayView)` + main |

**其它**

| 文件 | 行数 | 管什么 |
|---|---:|---|
| `loc_index.py` | 1117 | 建映射库（扫 xml + .loc2 + heroes/monsters/quirk） |
| `loc2.py` | — | `.loc2` 二进制本地化解析（格式自研逆向） |
| `launch.py` | 420 | 启动编排、映射库校验、子进程管理 |
| `knowledge.py` | 178 | 世界知识 md 视图 + 覆盖层读写 |
| `prompts.py` | 94 | 内置提示词与 user 模板（玩家可覆盖） |
| `theme.py` | — | 唯一皮肤源（颜色、按钮、字体、光晕） |
| `paths.py` | — | 游戏/存档/mod 自动探测、多存档槽 |
| `savedec.py` | — | 调 DDSaveEditor.jar 把存档转 JSON |
| `version.py` | — | 版本号唯一来源 |

**文档**

| 文件 | 管什么 |
|---|---|
| `PROJECT.md` | 本页：状态、文件地图、验证清单、交接协议 |
| `BACKLOG.md` | 已成批、带验收标准的待办（P0/P1/P2） |
| `TRIAGE.md` | **分诊台**：收件箱 + 批的状态机 + 派工单 / 回执模板 |
| `PROJECT-INSTRUCTIONS.md` | 项目指令的仓库副本（改完要贴进项目设置） |
| `CHANGELOG.md` | 改动史 |

> 拆分只做过"整块搬运"，没改任何行为。新模块都加了 `from dts_core import *` /
> `from ov_common import *`，所以别再往模块之间加横向依赖。

## 数据目录（不在仓库里）

```
<游戏目录>/DarkestTalkData/
  out/            live.txt、facts_v2.md、scenes_v2.jsonl、debug.jsonl、*.log
  probe/          解码后的存档快照（roster/raid/town_event/campaign_log…）
  world/default/  映射库：loc_zh.json、loc2.json、heroes/monsters/trinkets/diseases.json
                  knowledge/*.md（自动生成）+ knowledge_overrides.json（玩家编辑，永不被覆盖）
```

发行副本：`E:\Steam\steamapps\common\DarkestTalk-0.3.5`（改完源码要 cp 过去）。

## 当前状态（2026-11-05）

- 版本 **0.3.5 beta**（build 2026-10-29），未发 0.4
- 映射库 schema **8**（含 loc2.json）
- 最近做完：
  - **队伍来源按场景选（阵营-01）**：`seed_party` 在副本用 raid party、
    在镇上用 last_party，status==1 只是最后兜底；加了 status=1/last_party
    人数矛盾告警。镇上实测 4 人齐；副本内待玩家实测
  - **结算结局显式枚举（文案-01）**：`_outcome_of()` 集中判定 completed /
    retreated / wiped / not_completed / unknown；全灭写「全队无人生还」，
    未知不再当成功。撤退信号（`battle_retreat`，出自游戏 narration.json）
    本机未实测，入口留好未接线
  - **卡里不再出现裸敌人 id（本地-01）**：`Loc.monster()` 出口只放中文名，
    查不到退化为「那个敌人 / 未具名的敌人之一」（按本场种类数）；
    原始 id 只进日志。实战卡待玩家打一场后核 facts_v2.md
  - **诊断包带上 app.log（缺失-04）**：`logexport.py` 新增 `_copy_app_log()`，
    导出时从游戏目录顺手拷 app.log（4MB 截尾 + 脱敏，没有就跳过）；
    env.txt 有大小说明，README 补说明。实测通过，`缺失-03` 解除阻塞。
  - **诊断包导出修好**：`ov_pages` 传 `HERE` 而不是 `DATA`，导出的包永远是空壳
    （calls=0、没有 config/映射库）。实测 `calls: 40`、三个日志齐全。
    包仍在程序目录 `logs_export/`，源文件从数据目录读。
  - **user 模板指向真实段落**：「【本轮要点】」全仓不存在，改指事实卡 +
    【这一趟里刚发生的变化】（用「里写到的」，回城无变化段时不悬空）
  - `.loc2` 本地化解析 → mod 英雄职业名/怪癖名不再缺译
  - 城镇事件、建筑名的 **53 哈希 id 反查**（`Loc.rev_lookup`）
  - **前情回看**（`recent_out` + `recap_text`，跟「回看几回合」走）
  - 战斗卡「敌人技能信息」+ 玩家世界知识原样覆盖
  - 启动器窗口常驻置顶（600ms 重压）
  - **大文件拆分**：`dd_scribe.py` 4507 → 7 个 `dts_*.py`（入口只剩 ~660 行）；
    `overlay.py` 3006 → `ov_common/ov_view/ov_pages` + 51 行入口。纯搬运，行为未变。

## 已知问题

- 103 个敌人名仍是裸 id（那几个 mod 没提供译名，不是解析问题）
  → **11-05 起卡里不再出现裸 id**：`Loc.monster()` 出口只放中文名，
  其余退化到「那个敌人 / 未具名的敌人之一」（本地-01 已修）；
  名册英雄、技能名、怪癖名的同类问题仍是待修批次
- 提示词「术语保真」A/B：只有 30 条样本（16:32–18:14），**recap 之后的零数据**，
  等实测（见 BACKLOG P0）
- `--status` 里队伍只有 1 人（roster.status=1），而最后一张城镇卡写 4 人回镇，
  疑似有英雄 status 卡在 1 没回落——有存档时核

## 改完必做的验证（不要跳）

1. `python -m py_compile` 所有改动文件
2. `cp` 到发行目录，并 `md5sum` 比对
3. 重启三件套（launch / overlay / dd_scribe）
4. 看 `out/dd_scribe.log` 有没有 Traceback、启动横幅版本对不对
5. 触发一个场景，检查 `out/facts_v2.md` 与 `debug.jsonl` 的 user 段
6. 界面改动：截图核对（外部脚本先 `SetProcessDpiAwareness(2)`）

## 发版

`version.py` 改版本 → `python make_beta.py`（白名单打包 + 敏感词扫描）
→ `dist/` 取 zip 与 SHA256SUMS → 拷 `_archive/<版本>/`。
**GitHub 只在 0.x 整数版本推**（0.2、0.3、0.4），补丁版本只本地提交。

## 新会话怎么开（复制这段给 agent）

```
继续 DarkestTalk。先读这三份，别问我要背景：
- dd_ai/PROJECT.md   ← 状态页：架构、文件地图、验证清单、交接协议
- dd_ai/BACKLOG.md   ← P0 待办的验收标准
- .workbuddy/memory/MEMORY.md ← 工程事实（存档字段、Tk、UI 基准…）

可用技能：darkest-talk-dev（改完验证）、darkest-talk-debug（卡里缺字段/阵营错/名字是数字）、
darkest-talk-release（发版打包）。

本轮目标：<在这里写一句话>
约束：改完按 dev 技能的五步验证；不往 prompt/事实卡里加解释性句子；
      宁可空着也别编；不确定的先问我。
```

## 交接协议

**三种会话，别混**

| 会话 | 干什么 | 能写 |
|---|---|---|
| 分诊台 | 收观察 → 找证据 → 归类编号 → 出派工单 → 验收 | 只写记录类文件，不改程序代码 |
| 修复会话 | 按派工单改一批，走五步验证 | 代码 + 自己那批的回执 |
| 发版 | 打包 | 版本号、CHANGELOG、zip |

- **开场**：`PROJECT.md` → `BACKLOG.md` → 有玩家反馈时看 `TRIAGE.md` 收件箱 →
  `.workbuddy/memory/` 最近 1–2 天
- **收工**：更新本页「当前状态」；`memory/YYYY-MM-DD.md` 追加一条；BACKLOG 勾掉完成项；
  分诊结果写回 `TRIAGE.md`（收件箱清空，批留在「台上」）
- **同时只能有一批「在修」**：部署目录只有一份，两个会话同时改会互相覆盖
- **铁律**：不往 prompt / 事实卡里加"解释性、指导性"的话（"这是真的…不是幻觉"这类）。
  只写事实；任何带解释的句子先给玩家过审
- **风格**：宁可空着也不编；改完必须自己验证一遍再报"完成"
