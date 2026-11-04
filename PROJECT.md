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

| 文件 | 行数 | 管什么 |
|---|---:|---|
| `dd_scribe.py` | 4507 | 日志解析、存档解码调度、场景/事实卡、prompt 组装、调模型 |
| `overlay.py` | 3006 | 覆盖窗、设置台、世界知识、存档选择、调试记录 |
| `loc_index.py` | 1117 | 建映射库（扫 xml + .loc2 + heroes/monsters/quirk） |
| `loc2.py` | — | `.loc2` 二进制本地化解析（格式自研逆向） |
| `launch.py` | 420 | 启动编排、映射库校验、子进程管理 |
| `knowledge.py` | 178 | 世界知识 md 视图 + 覆盖层读写 |
| `prompts.py` | 94 | 内置提示词与 user 模板（玩家可覆盖） |
| `theme.py` | — | 唯一皮肤源（颜色、按钮、字体、光晕） |
| `paths.py` | — | 游戏/存档/mod 自动探测、多存档槽 |
| `savedec.py` | — | 调 DDSaveEditor.jar 把存档转 JSON |
| `version.py` | — | 版本号唯一来源 |

## 数据目录（不在仓库里）

```
<游戏目录>/DarkestTalkData/
  out/            live.txt、facts_v2.md、scenes_v2.jsonl、debug.jsonl、*.log
  probe/          解码后的存档快照（roster/raid/town_event/campaign_log…）
  world/default/  映射库：loc_zh.json、loc2.json、heroes/monsters/trinkets/diseases.json
                  knowledge/*.md（自动生成）+ knowledge_overrides.json（玩家编辑，永不被覆盖）
```

发行副本：`E:\Steam\steamapps\common\DarkestTalk-0.3.5`（改完源码要 cp 过去）。

## 当前状态（2026-11-04）

- 版本 **0.3.5 beta**（build 2026-10-29），未发 0.4
- 映射库 schema **8**（含 loc2.json）
- 最近做完：
  - `.loc2` 本地化解析 → mod 英雄职业名/怪癖名不再缺译
  - 城镇事件、建筑名的 **53 哈希 id 反查**（`Loc.rev_lookup`）
  - **前情回看**（`recent_out` + `recap_text`，跟「回看几回合」走）
  - 战斗卡「敌人技能信息」+ 玩家世界知识原样覆盖
  - 启动器窗口常驻置顶（600ms 重压）

## 已知问题

- 103 个敌人名仍是裸 id（那几个 mod 没提供译名，不是解析问题）
- 提示词正在做「术语保真」A/B，效果待实测（见 BACKLOG P0）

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

## 交接协议

- **开场**：`PROJECT.md` → `BACKLOG.md` → `.workbuddy/memory/` 最近 1–2 天
- **收工**：更新本页「当前状态」；`memory/YYYY-MM-DD.md` 追加一条；BACKLOG 勾掉完成项
- **铁律**：不往 prompt / 事实卡里加"解释性、指导性"的话（"这是真的…不是幻觉"这类）。
  只写事实；任何带解释的句子先给玩家过审
- **风格**：宁可空着也不编；改完必须自己验证一遍再报"完成"
