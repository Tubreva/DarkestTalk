# -*- coding: utf-8 -*-
"""存档数据：名册、战役日志、奇物轮询。

（从 dd_scribe.py 拆出，勿在此处写业务逻辑）
"""
import json
import os
import re
import subprocess
import struct
import sys
import threading
import time
import traceback
from collections import Counter, deque
from datetime import datetime

import loc2

from dts_core import *      # noqa: F401,F403

# ------------------------------------------------------------------ 名册
class Roster:
    def __init__(self, path):
        self.path = path
        self.mtime = 0
        self.heroes, self.pairs, self.by_name = {}, set(), {}
        self.last_party = []
        if path and os.path.exists(path):
            self.reload(force=True)

    def reload(self, force=False):
        if not self.path or not os.path.exists(self.path):
            return False
        m = os.path.getmtime(self.path)
        if not force and m == self.mtime:
            return False
        self.mtime = m
        try:
            d = json.load(open(self.path, encoding="utf-8"))
        except Exception:
            return False
        heroes, pairs, by_name, by_class = {}, set(), {}, {}
        root = d.get("base_root", {})
        for guid, h in (root.get("heroes") or {}).items():
            try:
                r = h["hero_file_data"]["raw_data"]["base_root"]
            except Exception:
                continue
            a = r.get("actor", {})
            # roster.status：0=在镇上、1=正在出击、3=阵亡（墓园）。
            # 注意**不能**用血量判断死活：回城后死者的 current_hp 会被写成 1.0，
            # 跟活人一样；-1 只在他刚倒下、还没结算的那一小段时间里出现。
            try:
                status = int(r.get("roster.status") or 0)
            except Exception:
                status = 0
            tri = []
            for _, it in (((r.get("trinkets") or {}).get("items")) or {}).items():
                if isinstance(it, dict) and it.get("id"):
                    tri.append(it["id"])
            info = {
                "guid": guid, "name": a.get("name", ""), "class": r.get("heroClass", ""),
                "trinkets": tri, "status": status, "dead": (status == 3),
                "hp": a.get("current_hp", 0), "stress": round(r.get("m_Stress", 0)),
                "affliction": r.get("affliction_type_id") or "",
                "virtue": r.get("virtue_type_id") or "",
                "quirks": list((r.get("quirks") or {}).keys()),
                "kills": r.get("enemies_killed", 0),
                "deaths_door": bool(r.get("visited_deaths_door")),
                # 战斗中用：谁最后打的他（guid），用来还原"某敌人→某英雄"
                "damage_source": a.get("damage_source_data", 0),
            }
            heroes[guid] = info
            pairs.add((guid, info["class"]))
            if info["name"]:
                by_name[info["name"]] = info
            # mod 英雄在战斗里的 guid 会和名册对不上（实测兰博库尔 名册 138 / 战斗 528），
            # 所以再留一条"按职业找"的路；同职业多人时优先正在出击的
            old_h = by_class.get(info["class"])
            if old_h is None or (info.get("status") == 1 and old_h.get("status") != 1):
                by_class[info["class"]] = info
        self.heroes, self.pairs, self.by_name = heroes, pairs, by_name
        self.by_class = by_class
        # 最近一次出击选的队伍（进副本前后都可能还留着），作为补队伍的备用来源
        lp = (root.get("last_party") or {}).get("last_party_guids") or []
        self.last_party = [str(g) for g in lp]
        return True

    def is_hero(self, guid, cls):
        if (str(guid), cls) in self.pairs:
            return True
        # mod 英雄的战斗 guid 可能和名册里那个不是同一个（实测 528 vs 138）：
        # 只要名册里有这个职业，就别把他当成敌人，否则 RERANK 会把他塞进
        # enemy_classes，之后每次出手都被按敌方处理。
        h = getattr(self, "by_class", {}).get(cls)
        return bool(h) and not h.get("dead")



# ------------------------------------------------------------------ 战役日志
class Campaign:
    """解码后的 persist.campaign_log.json → 每一趟的战果。"""

    DIFF = {0: "学徒", 1: "学徒", 2: "老练", 3: "老练", 4: "冠军", 5: "冠军", 6: "极暗"}
    # 同类型任务在同一地牢里有多个变体时，只报类型，不猜具体名字
    QUEST_KIND = {"gather": "采集遗物", "explore": "侦察", "cleanse": "清剿",
                  "kill_boss": "讨伐首领", "inventory_activate": "取回物品",
                  "explore_farm": "侦察", "wave": "无尽波次"}
    LEN = {1: "短", 2: "中", 3: "长", 4: "无尽"}

    def __init__(self, path, loc, loader=None):
        self.path, self.loc, self.loader = path, loc, loader
        self.data = {}
        self._loaded_at = 0.0
        if loader is None and path and os.path.exists(path):
            try:
                self.data = json.load(open(path, encoding="utf-8"))
            except Exception:
                self.data = {}

    def refresh(self, force=False):
        """用 loader 现取最新存档；3 秒节流，避免每回合都开一次 java。"""
        if not self.loader:
            return
        now = time.time()
        if not force and now - self._loaded_at < 3:
            return
        self._loaded_at = now
        try:
            d = self.loader() or {}
            if d:
                self.data = d
        except Exception:
            pass

    def chapters(self):
        return (self.data.get("base_root") or {}).get("chapters") or {}

    def latest_chapter(self):
        ks = list(self.chapters())
        if not ks:
            return None
        return max(ks, key=lambda x: int(x) if str(x).isdigit() else 0)

    def town_event(self, chapter=None):
        """某一周触发的城镇事件（rtti 844919810）。"""
        self.refresh()
        chapters = self.chapters()
        ch = chapters.get(chapter) if chapter else None
        if ch is None:
            ch = chapters.get(self.latest_chapter()) or {}
        eid = None
        for k, v in ch.items():
            if isinstance(v, dict) and v.get("rtti") == 844919810:
                eid = v.get("town_event_result_id")
        if isinstance(eid, str):
            eid = self._clean(eid)
        if eid in (None, ""):
            return {}
        # mod 事件这里是 int（明文 id 的哈希），交给 loc 反查
        return {"id": _txt(eid),
                "title": self.loc.town_event_title(eid) or "",
                "desc": self.loc.town_event_desc(eid) or ""}

    @staticmethod
    def _clean(v):
        return v[3:] if isinstance(v, str) and v.startswith("###") else v

    @staticmethod
    def _meta(loc, rec, chapter=None):
        """一条任务记录 → 给人看的元信息（地牢 / 任务 / 难度 / 长度）。"""
        if not rec:
            return {}
        # mod 的地牢 / 任务 id 可能是整数（17418668、657224992 这类哈希），
        # 统一成字符串：拼标题、查本地化、写 raid_state 都不会再炸。
        dtype = _txt(Campaign._clean(rec.get("dungeon_type")))
        quest = _txt(Campaign._clean(rec.get("quest")))
        try:
            diff = int(rec.get("difficulty", 0))
        except Exception:
            diff = 0
        qname = ""
        cands = [k for k in loc.zh
                 if k.startswith("town_quest_name_%s+" % quest)
                 and ("+%s+" % dtype) in k
                 and ("+%s+" % (diff + 1) in k or "+%s+" % diff in k)]
        if len(cands) == 1:            # 只有一个候选才敢用，多了会挑错任务
            qname = first(loc.zh[cands[0]])
        if not qname:
            qname = Campaign.QUEST_KIND.get(quest, _nice_id_name(quest))
        return {"chapter": chapter,
                "party": [h.get("name") for h in (rec.get("heroes") or {}).values()
                          if h.get("name")],
                "dungeon_id": dtype,
                "quest_id": quest,
                "dungeon": loc.get("dungeon_name_" + dtype) or _nice_id_name(dtype),
                "quest": qname or _nice_id_name(quest),
                "difficulty": Campaign.DIFF.get(diff, str(diff)),
                "length": Campaign.LEN.get(rec.get("length"), "")}

    def current_quest(self, dungeon_id="", quest_id=""):
        """这一趟**正在打**的任务（记录里 start=True 的那条）。

        给了 `dungeon_id` / `quest_id` 就只认对得上的记录：出发那一刻新任务
        可能还没写进存档，这时宁可返回空，也不能把**上一趟**的队员当成本趟的。
        

        存档里的任务结果要等下周才写（第 N 周出发、第 N+1 周才落结果），
        所以工具在副本中途读存档时，`latest_quest()` 拿到的是**上一趟**。
        当前这趟的地牢/任务只能看 start=True 那条，否则就会把上周的
        地牢名、难度、阵亡名单安到这一趟头上。
        """
        self.refresh()
        chapters = self.chapters()
        order = sorted(chapters, key=lambda x: int(x) if str(x).isdigit() else 0)
        best, best_ci = None, None
        for ci in order:
            for k, v in chapters[ci].items():
                if not (isinstance(v, dict) and "success" in v
                        and v.get("start") is True):
                    continue
                if dungeon_id and self._clean(v.get("dungeon_type")) != dungeon_id:
                    continue
                if quest_id and self._clean(v.get("quest")) != quest_id:
                    continue
                best, best_ci = v, ci
        return self._meta(self.loc, best, best_ci)

    def finished_record(self, dungeon_id, quest_id, names=()):
        """找这一趟**刚打完**的记录：地牢/任务对得上，人也要对得上。

        匹配不上就返回空——宁可这一趟不报难度和阵亡名单，也不能把
        上周那趟的战果搬过来。结果记录要下周才写，通常这里都是空。
        """
        self.refresh()
        chapters = self.chapters()
        order = sorted(chapters, key=lambda x: int(x) if str(x).isdigit() else 0)
        want = set(n for n in (names or []) if n)
        best = None
        for ci in order:
            for k, v in chapters[ci].items():
                if not (isinstance(v, dict) and "success" in v
                        and v.get("start") is False):
                    continue
                if dungeon_id and self._clean(v.get("dungeon_type")) != dungeon_id:
                    continue
                if quest_id and self._clean(v.get("quest")) != quest_id:
                    continue
                got = set(h.get("name") for h in (v.get("heroes") or {}).values()
                          if h.get("name"))
                if want and got and not (want & got):
                    continue
                best = v
        return best or {}

    def latest_quest(self):
        self.refresh()
        chapters = self.chapters()
        order = sorted(chapters, key=lambda x: int(x) if str(x).isdigit() else 0)
        best, best_ci = None, None
        for ci in order:                 # 从旧到新，最后一个命中的就是最新
            for k, v in chapters[ci].items():
                if isinstance(v, dict) and "success" in v and v.get("start") is False:
                    best, best_ci = v, ci
        if not best:
            return {}
        dtype = self._clean(best.get("dungeon_type"))
        quest = self._clean(best.get("quest"))
        diff = best.get("difficulty", 0)
        # 任务名：town_quest_name_<quest>+<难度>+<地牢>+<变体>
        # 存档里的 difficulty 是 0 起，键名是 1 起，所以两个都试
        qname = ""
        cands = [k for k in self.loc.zh
                 if k.startswith("town_quest_name_%s+" % quest)
                 and ("+%s+" % dtype) in k
                 and ("+%s+" % (diff + 1) in k or "+%s+" % diff in k)]
        if len(cands) == 1:            # 只有一个候选才敢用，多了会挑错任务
            qname = first(self.loc.zh[cands[0]])
        if not qname:
            qname = self.QUEST_KIND.get(quest, quest)
        return {
            "chapter": best_ci,
            "dungeon": self.loc.get("dungeon_name_" + str(dtype)) or dtype,
            "quest": qname or quest,
            "difficulty": self.DIFF.get(diff, str(diff)),
            "length": self.LEN.get(best.get("length"), ""),
            "success": bool(best.get("success")),
            "party": [h.get("name") for h in (best.get("heroes") or {}).values()],
            "deaths": [h.get("name") for h in (best.get("heroes") or {}).values()
                       if h.get("died")],
        }




# ------------------------------------------------------------------ 奇物互动
# 日志里没有"谁动了哪个奇物"这种行，但三份存档合起来能还原：
#   persist.curio_tracker.json  每次互动的结果类别（loot / buff / heal_gen …）
#   persist.map.json            每个区域每一格上放着什么奇物（###stack_of_books）
#   persist.raid.json           当前在哪个区域、第几格
# 奇物的显示名与调查文本走本地化：str_curio_title_<id> / str_curio_content_<id>

CURIO_RESULT = {
    "loot":        "拿到了东西",
    "heal_gen":    "伤口被治好了",
    "heal_stress": "心神定了下来",
    "buff":        "得了一点好处",
    "purge_neg":   "身上的坏东西被清掉了",
    "summon":      "惊动了什么东西",
    "quirk":       "留下了怪癖",
    "disease":     "染上了病",
    "":            "什么也没发生",
}


class CurioWatch:
    """盯 curio_tracker，检测到新记录就还原成一次「奇物互动」。"""

    def __init__(self, save_dir, jar, names, loc, roster, work_dir, log=print):
        self.save_dir, self.jar, self.names = save_dir, jar, names
        self.loc, self.roster, self.work = loc, roster, work_dir
        self.log = log
        # 上一次看到的记录**内容**集合。不能用下标/条数：这张表是按 (curio, 用品)
        # 排序的，中间插一条，后面所有下标整体后移。
        self.last_sigs = None
        self.sig_count = {}        # 同一个内容签名出现过几次（用来给事件编唯一 key）
        self._pending = []         # 还没出卡的记录（同一次互动的多行要合并）
        self._pending_at = 0.0
        self.last_mtime = 0.0
        self.map_key = None
        self.map_now = {}          # 最新一次读到的 (area, tile) -> curio id
        self.map_known = {}        # 累积：互动后格子被清空也不丢
        self.area_max = {}         # area -> 最大格号，用来判断走廊方向
        self.snapshot = {}         # guid -> (hp, stress, quirks, name)
        self.area_hint = ("", 0)   # 日志给的 (区域, 进入时的格子)

    # ---------------- 底层
    def _path(self, name):
        return os.path.join(self.save_dir, "persist.%s.json" % name)

    def _decode(self, name):
        src = self._path(name)
        if not (os.path.exists(src) and os.path.exists(self.jar)):
            return None
        dst = os.path.join(self.work, "%s_live.json" % name)
        return decode_save(self.jar, src, dst, self.names)

    def _load_map(self):
        """文件变了才重新解码，返回 {(area, tile): curio_id}，否则 None。"""
        p = self._path("map")
        try:
            st = os.stat(p)
            key = (st.st_mtime, st.st_size)
        except OSError:
            return None
        if key == self.map_key:
            return None
        d = self._decode("map")
        if not d:
            return None
        areas = ((d.get("base_root") or {}).get("map") or {}) \
            .get("static_dynamic", {}).get("areas") or {}
        out = {}
        for aname, a in areas.items():
            tiles = a.get("tiles") or {}
            idxs = []
            for tname, t in tiles.items():
                try:
                    idx = int(re.sub(r"\D", "", tname) or 0)
                except Exception:
                    continue
                idxs.append(idx)
                cp = (t or {}).get("curio_prop")
                if isinstance(cp, str) and cp.startswith("###"):
                    out[(aname, idx)] = cp[3:]
            if idxs:
                self.area_max[aname] = max(idxs)
        for k, v in out.items():
            self.map_known.setdefault(k, v)   # 只增不减
        self.map_key = key
        return out

    def _roster_state(self):
        self.roster.reload()
        st = {}
        for g, h in self.roster.heroes.items():
            st[g] = (h.get("hp"), h.get("stress"),
                     tuple(sorted(h.get("quirks") or [])), h.get("name"))
        return st

    def _who_changed(self):
        """互动只落在一个人身上：谁的血/压力/怪癖变了，就是谁。"""
        now = self._roster_state()
        old = self.snapshot or {}
        party = getattr(self, "party_guids", set()) or set()
        self.snapshot = now
        out = []
        for g, v in now.items():
            o = old.get(g)
            if not o or v[:3] == o[:3]:
                continue
            if party and g not in party:
                continue
            out.append({"name": v[3],
                        "quirk_gain": sorted(set(v[2]) - set(o[2])),
                        "stress_delta": (v[1] or 0) - (o[1] or 0),
                        "hp_delta": round((v[0] or 0) - (o[0] or 0), 1)})
        return out

    def _tile_of(self, areatile):
        """当前站在该区域的第几格。

        走廊是线性的：进入时记下 entry_tile，之后每走一格 areatile 加一。
        方向靠"进入格旁边有没有格子"判断——入口在 0 就只能往大走，在末格就只能往小走。
        """
        area, entry = self.area_hint
        if not area or areatile is None:
            return None
        top = self.area_max.get(area)
        if top is None:
            return None
        fwd = (entry + 1) <= top and entry == 0
        back = (entry - 1) >= 0 and entry >= top
        if fwd and not back:
            step = 1
        elif back and not fwd:
            step = -1
        else:                      # 两端都能走（房间），默认往回
            step = -1 if entry > 0 else 1
        t = entry + step * int(areatile)
        return t if 0 <= t <= top else None

    def _curio_at(self, areatile):
        area, _e = self.area_hint
        t = self._tile_of(areatile)
        if t is None:
            return None
        return self.map_known.get((area, t))

    # ---------------- 对外
    def set_area(self, area, tile):
        self.area_hint = (area or "", int(tile or 0))

    def prime(self):
        """开始跟随时先建基线：当前记录内容、人物状态、地图快照。"""
        self.last_sigs = None
        self.poll()

    @staticmethod
    def _sig(rec):
        """一条追踪记录的身份：curio / 用品 / 结果。

        **tracked_results 不是按时间追加的日志，而是一张按 (curio, 用品) 排序的表**：
        下标 0..77 是按 prop_name_id 升序排的（实测：723642102 连排 7 条、
        -2010878259 连排 7 条……），中间插进一条新记录，后面所有记录的下标就整体后移。

        所以**绝不能**用"条数 / 下标"判断哪些是新的：以前用 `order[last_count:]`，
        每次存档都会把一串很早以前的老记录当成新事件重播一遍 —— 玩家看到的就是
        "同一个奇物互动被没完没了地播"。这里改成按内容签名比对，跟顺序无关。
        """
        return (rec.get("prop_name_id"), rec.get("item_type_hash"),
                rec.get("item_id_hash"), rec.get("curio_tracker_id") or "")

    COALESCE_SEC = 3.5      # 同一次互动的多行记录，在这个窗口内合并成一张卡

    def _make_event(self, key, rec, areatile, cleared, changes, i=0):
        sig = self._sig(rec)
        self.sig_count[sig] = self.sig_count.get(sig, 0) + 1
        cid = self._curio_at(areatile) or (cleared[i] if i < len(cleared) else None)
        cat = (rec.get("curio_tracker_id") or "").strip()
        who = changes[i] if i < len(changes) else (changes[0] if changes else None)
        return {
            # key 用内容 + 出现次数，不用下标：下标会整体滑动
            "key": "curio:%s:%s:%s:%s#%d" % (sig + (self.sig_count[sig],)),
            "curio_id": cid or "",
            "curio": self.loc.curio(cid) if cid else "",
            "desc": self.loc.curio_content(cid) if cid else "",
            "result": CURIO_RESULT.get(cat, cat or "结果不明"),
            "cat": cat,
            "hero": (who or {}).get("name"),
            "quirk_gain": [self.loc.quirk(q) for q in ((who or {}).get("quirk_gain") or [])],
            "stress_delta": (who or {}).get("stress_delta"),
            "hp_delta": (who or {}).get("hp_delta"),
        }

    def flush(self, force=False):
        """把攒着的记录出成**一张**卡。

        同一次互动，游戏可能写成好几行（实测一次互动写了 3 行：不同用品、不同结果）。
        所以不在"读到一条就出一张"，而是等 COALESCE_SEC 秒没有新行再合并；
        否则玩家只点了一下，却连着看到三张几乎一样的卡。
        """
        if not self._pending:
            return []
        if not force and time.time() - self._pending_at < self.COALESCE_SEC:
            return []
        batch, self._pending = self._pending, []
        # 优先用认得出奇物名字的那条（地图查得到就写具体是什么），否则用最后一条
        pick = next((e for e in batch if e.get("curio_id")), batch[-1])
        ev = dict(pick)
        if len(batch) > 1:
            self.log("[奇物] %d 条记录是同一次互动，合并成一张卡" % len(batch))
            ev["merged_rows"] = len(batch)
        return [ev]

    def poll(self):
        # 先看有没有攒够时间的（合并窗口到期）
        events = self.flush()

        try:
            m = os.path.getmtime(self._path("curio_tracker"))
        except OSError:
            return events
        if m == self.last_mtime:
            return events
        self.last_mtime = m

        d = self._decode("curio_tracker")
        if not d:
            return events
        recs = (d.get("base_root") or {}).get("tracked_results") or {}
        order = sorted(recs, key=lambda k: int(k) if str(k).isdigit() else 0)
        cur = {self._sig(recs.get(k) or {}) for k in order}

        moved = self._load_map()
        cleared = []
        if moved is not None:
            cleared = [v for k, v in self.map_now.items() if k not in moved]
            self.map_now = dict(moved)

        if self.last_sigs is None:          # 基线，不补发历史
            self.last_sigs = cur
            self.snapshot = self._roster_state()
            self.log("[奇物] 已有 %d 条历史互动，只播之后新增的" % len(cur))
            return events

        # 只有"上次没见过"的签名才算新事件；顺序怎么变都不影响判断
        new_keys = [k for k in order if self._sig(recs.get(k) or {}) not in self.last_sigs]
        self.last_sigs = cur
        if not new_keys:
            return events

        raid = self._decode("raid") or {}
        areatile = (raid.get("base_root") or {}).get("areatile")
        changes = self._who_changed()
        for i, key in enumerate(new_keys):
            self._pending.append(self._make_event(key, recs.get(key) or {},
                                                  areatile, cleared, changes, i))
        self._pending_at = time.time()
        if len(self._pending) > 1:
            self.log("[奇物] 收到 %d 条新记录，等 %.1f 秒确认是不是同一次互动"
                     % (len(self._pending), self.COALESCE_SEC))
        return events


