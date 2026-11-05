#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
dd_scribe.py —— 暗黑地牢「实时旁白」数据层 v2

设计原则
  1. 只读，不注入、不改游戏文件。稳定性优先。
  2. 敌我识别用 (guid, 职业) 配对，不用屏幕坐标 —— 布局会变、mod 会换。
  3. 一切内部 id 都经本地化字典翻译成中文，绝不让 LLM 看到原始键。
  4. 三种场景分开处理：战斗回合 / 地图区域 / 关卡结算。

场景粒度
  · combat_round : 一个「回合」= 场上所有单位都行动完毕（bs_start_round 为界），
                   每次输出最近 N 个回合（默认 2），可配置每 M 回合出一次（默认 1）。
  · map_area     : 一个「区域」= 一间房间或一条走廊（move to area 为界），
                   统计走过的格子、拾取、陷阱、火把、扎营等。
  · settlement   : 关卡结算的三个界面（战果 / 带回物品 / 城镇事件）合并为一次输出。

用法
  python dd_scribe.py --log <app.log> --roster <roster.json> --out out
  python dd_scribe.py ... --follow            实时跟随
  python dd_scribe.py ... --follow --llm      实时跟随 + 调模型出文
  python dd_scribe.py ... --emit-every 1 --window 2
"""
import argparse
import json
import os
import re
import sys
import subprocess
import struct
import threading
import time
import traceback
from collections import Counter, deque
from datetime import datetime

import loc2

HERE = os.path.dirname(os.path.abspath(__file__))
HERE_DIR = HERE
# 玩家数据（config / 译名库 / 日志 / 解码产物）都在数据目录里，见 datadir.py
try:
    import datadir
    DATA = datadir.get()
except Exception:
    DATA = HERE
# 不写死任何本机路径：默认留空，由 paths.py 探测（或 paths.json / 命令行指定）。
DEFAULT_SAVE = ""
DEFAULT_GAME = ""
# 有 paths.py 就用它探测的结果（换机器/换盘符也能跑）
try:
    import paths as _paths
    _p = _paths.resolve()
    if _p.get("game"):
        DEFAULT_GAME = _p["game"]
    if _p.get("save"):
        DEFAULT_SAVE = _p["save"]
except Exception:
    pass


# ---- 拆出去的模块（2026-11-04）
from dts_core import *      # noqa: F401,F403
from dts_loc import *       # noqa: F401,F403
from dts_data import *      # noqa: F401,F403
from dts_scene import *     # noqa: F401,F403
from dts_facts import *     # noqa: F401,F403
from dts_llm import *       # noqa: F401,F403
# ------------------------------------------------------------------ 映射包维护
def check_modlist(pack, game_json):
    """比对「映射包里的启用列表」与「存档里的启用列表」。"""
    mf = os.path.join(pack, "manifest.json")
    if not (os.path.exists(mf) and os.path.exists(game_json)):
        return "unknown"
    try:
        man = json.load(open(mf, encoding="utf-8"))
        import loc_index
        steam, local, _ = loc_index.read_active_mods(game_json)
        if not (steam or local):
            return "unknown"
        fp = loc_index.fingerprint(steam, local, man.get("scope") == "all")
    except Exception:
        return "unknown"
    return "same" if fp == man.get("fingerprint") else "changed"


def build_pack(game, game_json, pack):
    """调用 loc_index.py 重建映射包（只扫启用的 mod）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cmd = [sys.executable, os.path.join(here, "loc_index.py"),
           "--game", game, "--pack", pack]
    if game_json and os.path.exists(game_json):
        cmd += ["--game-json", game_json]
    try:
        subprocess.run(cmd, timeout=180, check=False)
    except Exception as e:
        print("  [重建失败] %s" % e)


def print_status(sc, save_dir, jar, names, work):
    """--status：打印"当前队伍 / 活死 / 进行中的任务"，用来核对读档是否正确。

    不发请求、不写输出，纯读档。修改了队伍判定后想确认"到底认成哪四个人"，
    跑这一条就够，不用真的开一局。
    """
    n = sc.seed_party(save_dir, jar, names, work)
    q = sc.quest_ctx()
    line = "=" * 64
    print(line)
    deads = [h for h in (sc.roster.heroes or {}).values() if h.get("dead")]
    print("[名册] %d 人，其中阵亡 %d 人%s" % (
        len(sc.roster.heroes), len(deads),
        ("：" + "、".join(x["name"] for x in deads[:12])) if deads else ""))
    if q:
        bits = [_txt(q.get("dungeon")), _txt(q.get("quest"))]
        if q.get("difficulty"):
            bits.append("难度 " + _txt(q["difficulty"]))
        if q.get("length"):
            bits.append("尺寸 " + q["length"])
        print("[这一趟] " + " · ".join(x for x in bits if x))
    try:
        rev = sc.revived_heroes()
    except Exception:
        rev = []
    if rev:
        print("[复活] " + "；".join("%s（第 %d 周记录中阵亡，现已复活）" % (n, c)
                                    for n, c in rev[:6]))
    print("[队伍] %d 人（来源：%s）" % (len(sc.party_context()),
                                    getattr(sc, "seed_source", "") or "未读到"))
    if not n:
        print("       还没读到队伍：等第一场战斗的全场刷新；确认游戏确实在副本里")
    for p in sc.party_context():
        tags = []
        if p.get("fallen"):
            tags.append("已阵亡")
        if p.get("affliction"):
            tags.append("折磨：" + p["affliction"])
        if p.get("virtue"):
            tags.append("美德：" + p["virtue"])
        hp = p.get("hp")
        if isinstance(hp, (int, float)):
            tags.append("濒死" if hp == 0 else "hp %g" % hp)
        print("  · %-8s %-16s 压力 %-4s %s" % (
            p["name"], p["class"], p.get("stress"),
            "，".join(tags) if tags else "正常"))
    print(line)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default="", help="游戏 app.log；用 --status 时可不填")
    ap.add_argument("--roster", default=os.path.join(DATA, "probe", "roster.json"))
    ap.add_argument("--pack", default=os.path.join(DATA, "world", "default"),
                    help="本地化映射包目录（build_pack.bat 生成）")
    ap.add_argument("--loc", default="", help="兼容旧用法：直接指定 loc_zh.json")
    ap.add_argument("--game-json", default=os.path.join(DATA, "probe", "game.json"),
                    help="解码后的 persist.game.json，用于校验启用列表是否变了")
    ap.add_argument("--no-mod-check", action="store_true")
    ap.add_argument("--auto-build", action="store_true",
                    help="启用列表变化时自动重建映射包")
    ap.add_argument("--game", default=DEFAULT_GAME)
    ap.add_argument("--out", default=os.path.join(DATA, "out"))
    ap.add_argument("--config", default=os.path.join(DATA, "config.json"))
    ap.add_argument("--follow", action="store_true")
    ap.add_argument("--status", action="store_true",
                    help="只打印当前队伍与活死状态就退出（不跟随、不调用模型）")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--emit-every", type=int, default=1)
    ap.add_argument("--window", type=int, default=2)
    ap.add_argument("--min-rounds", type=int, default=1)
    ap.add_argument("--salience", type=float, default=0.0,
                    help="显著性阈值：低于此分数的平淡回合不输出（建议 2.0~3.0）")
    ap.add_argument("--campaign", default=os.path.join(DATA, "probe", "campaign_log_named.json"))
    ap.add_argument("--decode-every", type=int, default=0,
                    help="跟随模式下每 N 秒自动解码一次存档刷新人物状态（需 java）")
    ap.add_argument("--jar", default=os.path.join(HERE, "tools", "DDSaveEditor.jar"))
    ap.add_argument("--names", default=os.path.join(HERE, "tools", "names.txt"))
    ap.add_argument("--save-dir", default=DEFAULT_SAVE)
    ap.add_argument("--from-start", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="最多输出几个场景（试跑省钱用）")
    ap.add_argument("--no-curio", action="store_true",
                    help="关闭奇物互动探测（它会额外解码 curio_tracker/map/raid 三份存档）")
    ap.add_argument("--dry", action="store_true", help="只打印 prompt，不调用模型（零成本核对事实）")
    args = ap.parse_args()
    if not args.log and not args.status:
        ap.error("需要 --log；只想核对队伍与活死状态可以用 --status")

    cfg = {}
    if os.path.exists(args.config):
        cfg = load_json_tolerant(args.config)
    try:
        from version import VERSION as _V, BUILD as _B
        print("[版本] DarkestTalk %s（build %s）" % (_V, _B or "dev"))
    except Exception:
        pass
    wb = os.path.join(args.pack, "world_bible.md")
    if "world_bible" not in cfg and os.path.exists(wb):
        text = open(wb, encoding="utf-8").read().strip()
        if text:
            cfg["world_bible"] = text

    pack = args.pack
    loc_path = args.loc or os.path.join(pack, "loc_zh.json")
    if not os.path.exists(loc_path):
        print("[缺少映射包] 没找到 %s" % loc_path)
        print("            先运行 build_pack.bat（或 loc_index.py）生成一次。")
        sys.exit(2)

    if not args.no_mod_check:
        changed = check_modlist(pack, args.game_json)
        if changed == "changed":
            print("[提示] 启用 mod 列表与映射包不一致（新增/移除了 mod）。")
            if args.auto_build:
                print("       正在重建映射包……")
                build_pack(args.game, args.game_json, pack)
            else:
                print("       新建/新增的 mod 文字可能显示为原始 id。跑一次 build_pack.bat 即可。")

    if args.llm and not cfg.get("api_key"):
        print("[注意] 没填 api_key，只解析不出文。打开 config.json 填上即可（或去掉 --llm 只看事实卡）。")

    loc = Loc(loc_path)
    roster = Roster(args.roster)
    print("[就绪] 本地化 %d 条；名册 %d 人" % (len(loc.zh), len(roster.heroes)))

    scribe = Scribe(loc, roster, window=args.window,
                    emit_every=args.emit_every, min_rounds=args.min_rounds,
                    salience=args.salience)
    scribe.cfg = cfg          # 同一份 dict，配置热重载后这里自动跟着变
    scribe.campaign = Campaign(args.campaign, loc)
    sink = Sink(args.out)

    written = [0]

    def drain():
        for sc in scribe.scene_queue:
            if args.limit and written[0] >= args.limit:
                scribe.scene_queue.clear()
                return
            written[0] += 1
            # 一张卡的数据出问题，不应该连带整条流水线一起死：
            # 以前 scene_to_facts 抛一个 TypeError，跟随后台进程就直接退出，
            # 覆盖窗跟着被收掉，看起来就是"整晚白打、程序闪退"。
            try:
                facts = scene_to_facts(sc, loc)
            except Exception:
                print("[跳过] 这一拍的事实卡生成失败（%s）：" % sc.get("kind"))
                traceback.print_exc()
                continue
            sink.write_scene(sc, facts)
            print("\n" + facts)
            # 回城那一幕不用出击档案：这一趟已经结束，重点是这一周镇上发生了什么
            # 回城也带队伍档案：这一周归来的四个人，身上的病和怪癖正是该写的
            pack = scribe.party_pack_text(sc.get("kind", ""))
            changes = [] if sc.get("kind") == "town" else scribe.take_changes()
            bible = scribe.party_bible_text((cfg.get("world_bible") or "").strip())
            recap = scribe.recap_text()
            if args.dry:
                sp, up = build_prompt(sc, loc, cfg, pack=pack, bible=bible,
                                      changes=changes, recap=recap)
                print("  [prompt]\n" + "\n".join("    " + x for x in up.splitlines()))
            elif args.llm and cfg.get("api_key"):
                sp, up = build_prompt(sc, loc, cfg, pack=pack, bible=bible,
                                      changes=changes, recap=recap)
                try:
                    text = call_llm(sp, up, cfg)
                    scribe.recent_out.append(text)     # 下一拍的前情
                    sink.push_live(text)
                    sink.push_debug(sc, sp, up, text, cfg)
                    print("  → " + text.replace("\n", " ")[:180])
                except Exception as e:
                    print("  [LLM失败] %s" % e)
        scribe.scene_queue.clear()

    _roster_mtime = [0.0]

    def refresh_roster():
        """调用解码器把二进制存档转成 JSON，刷新血量 / 压力 / 怪癖。

        每 20 秒跑的那一次以前不管存档有没有变都会起一个 JVM（约 0.5 秒 CPU），
        在游戏里就是一卡一卡的那种顿。这里先看源文件 mtime：没变就不再解码。
        """
        if not (os.path.exists(args.jar) and os.path.exists(args.names)):
            return
        src = os.path.join(args.save_dir, "persist.roster.json")
        if not os.path.exists(src):
            return
        try:
            m = os.path.getmtime(src)
        except OSError:
            return
        if m == _roster_mtime[0]:
            return
        try:
            if decode_save(args.jar, src, args.roster, args.names, timeout=30):
                roster.reload()
                _roster_mtime[0] = m
        except Exception:
            pass

    scribe.refresh_fn = refresh_roster

    # ---- persist.raid.json：2.6MB、解一次两秒半，只能放后台线程
    raid_live = {"t": 0.0, "data": None, "busy": False, "last_try": 0.0}

    def refresh_raid_bg():
        """后台解一次 raid 存档：敌方血量、眩晕/状态数、火把、突袭、任务详情。

        这个文件每回合都写，但解码太慢 —— 压在主循环上会把旁白整段拖慢，
        所以丢后台，解完直接换缓存；卡里用到的快照最多旧十几秒。
        """
        if raid_live["busy"]:
            return
        if time.time() - raid_live["last_try"] < 5:
            return                      # 解一次两秒半，别让游戏频繁写档把 CPU 泡满
        if not (os.path.exists(args.jar) and os.path.exists(args.names)):
            return
        src = os.path.join(args.save_dir, "persist.raid.json")
        try:
            m = os.path.getmtime(src)
        except OSError:
            return
        if m <= raid_live["t"]:
            return
        raid_live["busy"] = True
        raid_live["last_try"] = time.time()
        dst = os.path.join(DATA, "probe", "raid_live.json")

        def work():
            try:
                got = decode_save(args.jar, src, dst, args.names, timeout=60)
                root = (got or {}).get("base_root") if isinstance(got, dict) else None
                if isinstance(root, dict) and root:
                    raid_live["data"] = root
                    raid_live["t"] = m
                    scribe.raid_live = root
            except Exception:
                pass
            finally:
                raid_live["busy"] = False

        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception:
            raid_live["busy"] = False


    def follow_save_slot():
        """玩家在游戏里换了存档槽（1–10 号）时，跟着换目录。

        Steam 版多档交替玩的时候，一直读启动时那一个 profile_0 会把别的档的
        队伍/血量当成这一趟的。这里每 20 秒看一次：
          · paths.json 里手动指定了 save → 锁死，按它来（设置页「存档选择」写的就是它）
          · 没指定 → 在当前这批 profile_0..9 里挑最近被写过的那一档
        返回 True 表示确实换了档，调用方需要重读队伍。
        """
        try:
            import paths as paths_mod
        except Exception:
            return False
        manual = ""
        try:
            manual = (paths_mod.load_json_config().get("save") or "").strip()
        except Exception:
            pass
        want = ""
        if manual and paths_mod.looks_like_save(manual):
            want = manual
        else:
            try:
                want = paths_mod.best_save(args.save_dir) or ""
            except Exception:
                want = ""
        if not want:
            return False
        if os.path.normcase(want) == os.path.normcase(args.save_dir):
            return False
        print("[存档] 切换到 %s（这一档最近有读写）"
              % os.path.basename(os.path.normpath(want)))
        args.save_dir = want
        _roster_mtime[0] = 0.0       # 强制按新档重新解码
        return True

    # 进副本那一刻（quest_start）用它补队伍：先读 persist.raid.json，再退到任务记录
    scribe.seed_fn = lambda: scribe.seed_party(
        args.save_dir, args.jar, args.names, os.path.join(DATA, "probe"))
    scribe.state_path = os.path.join(args.out, "raid_state.json")

    # 玩家手写的敌人设定：只认「世界知识」里被编辑过的条目（覆盖层
    # monsters:<id>），没写过的照旧用自动技能表。写了就以玩家的正文为准。
    try:
        import knowledge as KB
        _ov = KB.load_overrides(args.pack) or {}
        for _k, _v in _ov.items():
            _k = str(_k)
            if not _k.startswith("monsters:") or not isinstance(_v, dict):
                continue
            _body = (_v.get("body") or "").strip()
            if not _body:
                continue
            _mid = _k[len("monsters:"):]
            scribe.mob_doc[_mid] = _body
            # 同名的多个形态（阎罗王 first/second/third）共用一份正文；
            # 同名下出现两份**不同**正文时置 None，表示"不猜"
            _title = (_v.get("title") or "").strip()
            if _title:
                if _title not in scribe.mob_doc_name:
                    scribe.mob_doc_name[_title] = _body
                elif scribe.mob_doc_name[_title] != _body:
                    scribe.mob_doc_name[_title] = None
        if scribe.mob_doc:
            print("[敌人] 世界知识 %d 条（玩家手写，会顶掉自动技能表）"
                  % len(scribe.mob_doc))
    except Exception:
        traceback.print_exc()

    # 饰品说明走世界知识：trinkets:<id> 的 title 当显示名、body 当装备介绍。
    # 以前 gear() 只拼自动效果（+20%精准 之类），玩家手写的正文根本进不了 prompt。
    _trk = 0
    try:
        import knowledge as KB
        for _k, _v in (KB.load_overrides(args.pack) or {}).items():
            _k = str(_k)
            if not _k.startswith("trinkets:") or not isinstance(_v, dict):
                continue
            _tid = _k[len("trinkets:"):]
            _body = (_v.get("body") or "").strip()
            _title = (_v.get("title") or "").strip()
            if _title and _title != "（未译）":
                loc.trinket_title[_tid] = _title
            if _body:
                loc.trinket_doc[_tid] = _body
                _trk += 1
        if _trk:
            print("[饰品] 世界知识 %d 条（玩家手写，顶掉自动效果表）" % _trk)
    except Exception:
        traceback.print_exc()

    # 怪癖说明走世界知识：quirks:<id> 的 title 当显示名、body 当说明。
    # 以前卡里只写怪癖名字，模型不知道"莫测思维"是什么——玩家写了也没处生效。
    _qk = 0
    try:
        import knowledge as KB
        for _k, _v in (KB.load_overrides(args.pack) or {}).items():
            _k = str(_k)
            if not _k.startswith("quirks:") or not isinstance(_v, dict):
                continue
            _qid = _k[len("quirks:"):]
            _body = (_v.get("body") or "").strip()
            _title = (_v.get("title") or "").strip()
            if _title and _title != "（未译）":
                loc.quirk_title[_qid] = _title
            if _body:
                loc.quirk_doc[_qid] = _body
                _qk += 1
        if _qk:
            print("[怪癖] 世界知识 %d 条（玩家手写，会顶掉游戏原文）" % _qk)
    except Exception:
        traceback.print_exc()

    # 疾病说明走世界知识：knowledge/diseases.md 叠上 knowledge_overrides.json。
    # 以前这里读的是 diseases.json（自动生成的那份），玩家在「世界知识」里改过的
    # 正文根本用不上 —— 改了也不生效，prompt 里永远是扫描出来的原话。
    _dis_ok = False
    try:
        import knowledge as KB
        _tags, _notes = set(), {}
        for _it in KB.load_items(args.pack):
            if _it.get("kind") != "diseases":
                continue
            _body = (_it.get("body") or "").strip()
            for _tag in _it.get("tags") or []:
                _tags.add(_tag)
                if _body:
                    _notes[_tag] = {"body": _body}
        if _tags:
            scribe.diseases = _tags
            scribe.disease_notes = _notes
            # 疾病在名册里也是怪癖 id：正文顺手挂进 quirk_doc，
            # 这样【玩家队伍角色】那一行写成「疾病：沉眠（说明）」而不是只有名字
            for _tag, _note in _notes.items():
                _b = (_note.get("body") or "").strip()
                if _b and _tag not in loc.quirk_doc:
                    loc.quirk_doc[_tag] = _b
            _dis_ok = True
            print("[疾病] 世界知识 %d 条（含玩家编辑）" % len(_tags))
    except Exception:
        traceback.print_exc()

    if not _dis_ok:
        dpath = os.path.join(args.pack, "diseases.json")
        if os.path.exists(dpath):
            try:
                raw_dis = json.load(open(dpath, encoding="utf-8"))
                # 新格式是 dict（id → 类型/说明/提示/效果），旧包是 id 列表。
                # 两种都当"哪些 quirk 算疾病"用；dict 额外提供注释。
                scribe.diseases = set(raw_dis)
                if isinstance(raw_dis, dict):
                    scribe.disease_notes = {k: v for k, v in raw_dis.items()
                                            if isinstance(v, dict)}
            except Exception:
                pass

    def load_town_event():
        """结算时解一次 persist.town_event.json，取本趟触发的小镇事件。"""
        src = os.path.join(args.save_dir, "persist.town_event.json")
        dst = os.path.join(DATA, "probe", "town_event.json")
        if not (os.path.exists(args.jar) and os.path.exists(src)):
            return {}
        return decode_save(args.jar, src, dst, args.names) or {}

    scribe.town_event_fn = load_town_event

    def load_campaign_log():
        src = os.path.join(args.save_dir, "persist.campaign_log.json")
        dst = os.path.join(DATA, "probe", "campaign_log_live.json")
        if not (os.path.exists(args.jar) and os.path.exists(src)):
            return {}
        return decode_save(args.jar, src, dst, args.names) or {}

    scribe.town_log_fn = load_campaign_log

    if args.status:
        if getattr(scribe, "campaign", None) is not None:
            scribe.campaign.loader = load_campaign_log
            try:
                scribe.campaign.refresh(force=True)
            except Exception:
                pass
        print_status(scribe, args.save_dir, args.jar, args.names,
                     os.path.join(DATA, "probe"))
        return
    # 跟随模式必须读实时存档：静态的 --campaign 文件会停留在上一次解码的时刻
    if args.follow and getattr(scribe, "campaign", None) is not None:
        scribe.campaign.loader = load_campaign_log
        scribe.campaign.refresh(force=True)

    if args.follow:
        refresh_roster()                  # 先拿一份最新名册，墓园/复活都以它为准
        n = scribe.seed_party(args.save_dir, args.jar, args.names,
                              os.path.join(DATA, "probe"))
        nd = scribe.seed_known_dead()
        if nd:
            print("[墓园] %d 人在墓园里（如果他们回来，会播报「复活」）" % nd)
        if n:
            print("[队伍] 从存档补上 %d 人（本次是从副本中途启动的）" % n)
        else:
            print("[队伍] 还没读到队伍：等下一次进副本（quest_start）就会补上")

    watch = None
    if args.follow and not getattr(args, "no_curio", False):
        watch = CurioWatch(args.save_dir, args.jar, args.names, loc, roster, DATA)
        scribe.curio_watch = watch

    if not args.follow:
        with open(args.log, "rb") as f:
            data = f.read()
        for line in data.decode("utf-8", errors="replace").splitlines():
            if args.limit and written[0] >= args.limit:
                break
            if line.startswith("["):
                scribe.feed(line.rstrip("\r"))
                # 跟 --follow 一样一行一清：整块读完再 drain 会让"出卡时才回写"
                # 的状态（敌人技能已报、变化已取）全部失效，回放也就不再等于实况
                if scribe.scene_queue:
                    drain()
        scribe.close_area()
        scribe.close_round(force=True)
        scribe.close_camp(scribe.last_ts or "")
        drain()
        print("\n[完成] 输出在 %s" % args.out)
        return

    cfg_mtime = os.path.getmtime(args.config) if os.path.exists(args.config) else 0

    def reload_cfg_if_changed():
        nonlocal cfg_mtime
        if not os.path.exists(args.config):
            return
        m = os.path.getmtime(args.config)
        if m == cfg_mtime:
            return
        cfg_mtime = m
        try:
            new = load_json_tolerant(args.config)
            cfg.clear()
            cfg.update(new)
            print("[配置] 已重载提示词 / 温度 / 字数上限")
        except Exception:
            pass

    last_decode = 0.0
    if args.decode_every:
        refresh_roster()
        last_decode = time.time()

    offset = 0 if args.from_start else os.path.getsize(args.log)
    print("[跟随] %s，Ctrl+C 结束" % ("从头" if args.from_start else "从当前末尾"))
    buf = b""
    try:
        quit_flag = os.path.join(args.out, ".quit")
        while True:
            # 覆盖窗右上角的 × 会写这个文件：收到就收工，别留下僵尸进程
            if os.path.exists(quit_flag):
                print("\n[退出] 收到关闭请求，停止跟随。")
                try:
                    os.remove(quit_flag)
                except Exception:
                    pass
                break
            size = os.path.getsize(args.log)
            if size < offset:
                # 日志变短 = 被轮转 / 游戏重启重写了。以前这里 offset 归零，
                # 等于把整份 app.log（实测 184MB）当成新事件重放一遍，
                # 几十上百张卡连着往外冒。现在直接跳到新末尾，只跟之后的新行。
                print("[跟随] 日志变短（%d → %d 字节，可能轮转或游戏重启），跳到末尾，不倒读"
                      % (offset, size))
                offset, buf = size, b""
            # 一次最多追 4MB：落后太多时只补最后一段，避免把陈年日志当新事件
            catch_up = (size - offset) > 4 * 1024 * 1024
            if catch_up:
                print("[跟随] 落后 %d MB，只追最后 4 MB（更早的跳过，不重放）"
                      % ((size - offset) // 1048576))
                offset = size - 4 * 1024 * 1024
            if size > offset:
                with open(args.log, "rb") as f:
                    f.seek(offset)
                    chunk = f.read()
                    offset = f.tell()
                buf += chunk
                text = buf.decode("utf-8", errors="replace")
                cut = text.rfind("\n")
                # 先拿新名册、先认复活，再喂这一块的日志：要是这块里正好有
                # town_visit_start（回城那一拍），复活这行才能接在镇上事件后面，
                # 而不是等下一次进城镇界面才补上。
                roster.reload()
                scribe.reconcile_dead(notify=True)
                if cut >= 0:
                    for line in text[:cut].splitlines():
                        if line.startswith("["):
                            # 一行怪日志不该把整晚的跟随打断：记下来，跳过它
                            try:
                                scribe.feed(line.rstrip("\r"))
                            except Exception:
                                print("[跳过] 解析这一行失败：%s" % line[:120])
                                traceback.print_exc()
                            # 这一行产生的卡马上发：以前是整块读完再 drain，
                            # 一批里要是落了三件事，就会攒成三张同时冒出来。
                            if scribe.scene_queue and not catch_up:
                                drain()
                    buf = text[cut + 1:].encode("utf-8")
                if catch_up:
                    # 追赶历史时只更新内部状态，不往外播：
                    # 这些是几小时前的事，重播只会刷屏
                    n = len(scribe.scene_queue)
                    scribe.scene_queue.clear()
                    if n:
                        print("[跟随] 追赶期间跳过 %d 张历史卡（不重播）" % n)
                else:
                    drain()
            if watch is not None and cfg.get("curio_on", True):
                watch.party_guids = {g for (g, c) in scribe.heroes_in_raid}
                try:
                    evs = watch.poll()
                except Exception:
                    evs = []
                for ev in evs:
                    scribe.on_curio(ev, time.strftime("%Y-%m-%d %H:%M:%S"))
                if evs:
                    drain()
            # 战斗静默兜底：最后一战经常没有 victory 行（撤退、或直接回城），
            # 这一拍会一直挂着，等到回城才和结算、城镇一起冒出来。
            # 75 秒没有任何战斗日志，就认为这场打完了，先把它发掉。
            if (scribe.battle is not None and scribe.mode == "combat"):
                last_seen = getattr(scribe, "_battle_wall", 0) or time.time()
                if time.time() - last_seen > 75:
                    try:
                        print("[战斗] 75 秒没有新动作，按结束收尾")
                        scribe.close_round(force=True)
                        scribe.battle = None
                        scribe.mode = "explore"
                        drain()
                    except Exception:
                        traceback.print_exc()
            reload_cfg_if_changed()
            # 每轮都问一次：它自己看 busy 和存档 mtime，没变就只花一次 stat。
            # 战斗卡要写敌方血量，快照越新越好 —— 塞在 20 秒的节奏里会慢半拍。
            refresh_raid_bg()
            if args.decode_every and time.time() - last_decode > args.decode_every:
                switched = follow_save_slot()
                refresh_roster()
                if switched:
                    # 换了档：队伍按新档重读，别拿旧档的人继续写这一趟
                    try:
                        scribe.seed_party(args.save_dir, args.jar, args.names,
                                          os.path.join(DATA, "probe"))
                    except Exception:
                        traceback.print_exc()
                # 20 秒一次的新名册：这里最容易发现"有人被复活了"
                scribe.reconcile_dead(notify=True)
                drain()
                last_decode = time.time()
            time.sleep(0.4)
    except KeyboardInterrupt:
        # 攒在合并窗口里的奇物记录，退出前也要落地，别白丢一次互动
        if watch is not None:
            try:
                for ev in watch.flush(force=True):
                    scribe.on_curio(ev, scribe.last_ts or "")
            except Exception:
                pass
        scribe.close_area()
        scribe.close_round(force=True)
        scribe.close_camp(scribe.last_ts or "")
        drain()


if __name__ == "__main__":
    main()
