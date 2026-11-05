# -*- coding: utf-8 -*-
"""日志解析：把 app.log 变成场景（Scribe）。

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
# 拆分时漏了这两个：Campaign 在 dts_data，队伍档案/阵亡合并/副本状态在 dts_facts。
# 少了它们，close_round / close_area / party_pack_text 全是 NameError，
# 而 NameError 被 feed 的 try 吞掉，只打 traceback —— 表现是「程序在跑但不出卡」。
from dts_data import *      # noqa: F401,F403
from dts_facts import *     # noqa: F401,F403
from dts_facts import _slain_merge   # noqa: F401  下划线名不进星号导入，必须显式

def _outcome_of(entry="", deaths=(), party_size=0, success=None, retreated=False):
    """结算结局枚举（文案-01）：判据集中在这里，调用点不许各自猜。

    completed     quest_end_completed，或存档/战役记录确认 success=True
    retreated     撤退成功的 entry（信号未确认前不会触发，见 TRIAGE 文案-01 回执）
    not_completed quest_end_not_completed / 确认 success=False（措辞沿用旧文案）
    wiped         阵亡名单覆盖全队——用人数判，回城后死者 hp 会被写成 1.0，
                  别看血量（dts_data.py 有记录）
    unknown       都判不出来 → 保持「任务结束」兜底，不猜
    """
    if retreated:
        return "retreated"
    if party_size and len(deaths) >= party_size:
        return "wiped"
    if entry == "quest_end_completed" or success is True:
        return "completed"
    if entry == "quest_end_not_completed" or success is False:
        return "not_completed"
    return "unknown"

class Scribe:
    def __init__(self, loc, roster, window=2, emit_every=1, min_rounds=1, salience=0.0):
        self.loc, self.roster = loc, roster
        self.window, self.emit_every, self.min_rounds = window, emit_every, min_rounds
        self.salience = salience
        self.cfg = None           # 由 main 注入；改配置后无需重启即可生效

        # 最近几段旁白的原文：只给模型"接上前文"用（见 recap_text），不进事实卡
        self.recent_out = deque(maxlen=4)

        # 玩家在「世界知识」里为敌人写的正文（knowledge_overrides.json 的
        # monsters:* 条目），按 id 与「同族」两套索引；有就顶掉自动技能行
        self.mob_doc = {}
        # 显示名 -> 正文：同一角色的多形态（阎罗王 first/second/third 其实是同一场
        # boss 的三段）共用一个名字，玩家往往只写了其中一形态。
        # 同名下若有多份**不同**正文，这个值是 None —— 不猜，宁可退回技能表。
        self.mob_doc_name = {}

        self.raid = None
        self.mode = "idle"        # idle / explore / combat
        self.area = None
        # 上一次明确"在镇上"：用来在没有 quest_start 的情况下认出"出发"这一刻
        self._at_town = False
        self.last_area_kind = ""  # 刚离开的那段是房间还是走廊（战斗就发生在那儿）
        self.battle = None
        self.round = None
        self.raid_live = None      # 后台解出来的 persist.raid.json（敌方血量/火把/任务）
        self.actor = None
        self.action = None
        self.pending_chance = None
        self.scene_queue = []
        self.heroes_in_raid = {}
        self.event_count = 0
        # 当前场面快照：每次 RERANK 批量刷新，用来判断"此刻场上还有谁"
        # guid -> {"cls": 职业, "pos": 1..4, "rank": "0x8"}
        # pos 就是界面上的号位（1 最前），尸体也带，所以"谁在几号位"能写出来
        self.snapshot = {"hero": {}, "enemy": {}, "corpse": {}}
        self._rank_ts = None
        self.camp = None          # 正在进行的扎营
        self.last_ts = ""
        self.refresh_fn = None    # 由 main 注入：解码存档并刷新名册
        self.seed_fn = None       # 由 main 注入：从存档补这一趟的队伍
        self.town_event_fn = None # 由 main 注入：读取 persist.town_event.json
        self.town_log_fn = None   # 由 main 注入：读取 persist.campaign_log.json
        self.curio_watch = None   # 由 main 注入：奇物互动探测器
        self.state_path = None
        self.diseases = set()
        self.disease_notes = {}   # id -> {cls, effects, tip, name}，给「健康状态」补注释
        self.dead_guids = set()   # 本次运行里已经播报过阵亡的 guid（防止重复）
        self._unknown_seen = set()  # 认不出阵营的名字（只记一次日志，不刷屏）
        self._raw_seen = set()      # 本场日志里出现过的原始 actor 名
        self.known_dead = set()   # 启动时就在墓园里的 guid：他们"活过来"要单独播报
        self._death_at = {}       # guid -> 看到死亡行的本地时间，防"用死前名册判复活"
        self._death_week = {}     # guid -> 死亡时是第几周：死亡当周不可能复活
        self.death_log = []       # [{guid,name,class,t}]，结算时兜底用
        # 瞬时事件（濒死 / 崩溃 / 美德）：报一次就记在这里，后面不再重复
        self.pending_effects = []
        self._camp_inline = None   # 扎营结果（回城/结算时并进结算卡）
        self._seen_effects = set()
        self._curio_done = set()  # 已经播报过的奇物记录键
        self._last_save = 0.0
        self._pack_sig = None      # 队伍档案的缓存键（队员/装备/怪癖）
        self._pack_text = ""
        self._ctx_prev = {}        # 上一次的队伍快照，用来算变化
        self.pending_changes = []  # 待播报的「刚刚的变化」
        # 这一趟刚打完时记一份"我们自己的归来记录"：回城那一幕用它，
        # 存档里还没写结果时就不会把上一周的归来文案当成这一趟的。
        self._pending_return = None
        # 刚从墓园回来的人：不单独出一拍，等回城那一拍接在镇上事件后面
        self._revived = []
        self._quest_start_ts = 0.0   # 进副本那一刻（用来判断 raid.json 是不是这一趟的）
        # 一场战斗里的 RERANK 全场刷新＝"这趟到底有谁"的权威答案，攒起来一次替换
        self._sync_guids = []
        self._sync_on = False

    # ---------------- 工具
    def hero_display(self, cls):
        cands = [h for (g, c), h in self.heroes_in_raid.items() if c == cls]
        if len(cands) == 1:
            return cands[0]["name"] or self.loc.hero_class(cls)
        return self.loc.hero_class(cls)

    def actor_label(self, raw):
        """判定行动者属于哪一边。

        不靠猜名字的"气质"，也不靠屏幕坐标，而是：
          · 本战我方职业集合（由 RERANK 的 guid+职业 与存档名册配对得出）
          · 本战敌方职业集合（同上）
          · 每个职业的**全部**候选显示名（mod 覆盖会让同一职业有多个名字）
        名字落在哪一边的候选集里，就是哪一边的人。
        """
        loc = self.loc
        hero_c = []
        for (g, c) in self.heroes_in_raid:
            if c == raw or raw in loc.candidates("hero_class_name_" + c):
                hero_c.append(c)
        if hero_c:
            return self.hero_display(hero_c[0]), "hero", hero_c[0]

        enemy_c = []
        for c in (self.battle or {}).get("enemy_classes", ()):  # noqa
            if raw in loc.candidates("str_monstername_" + c):
                enemy_c.append(c)
        if enemy_c:
            return raw, "enemy", enemy_c[0]

        # 兜底：可能是 mod 英雄的别名，或没有任何本地化条目的怪
        for (g, c), h in self.heroes_in_raid.items():
            if h.get("name") == raw:
                return h["name"], "hero", c

        # 兜底 2：mod 英雄在战斗日志里用的是职业名，而这个职业没有任何
        # 本地化条目（连 .loc2 里都没有，见 loc2.py）。这时如果本场我方
        # 只剩一个人还没被任何名字认领，就认成他 —— 只有唯一候选才认，不猜。
        if self.heroes_in_raid:
            rest = [(g, c, h) for (g, c), h in self.heroes_in_raid.items()
                    if (h.get("name") or "") not in self._raw_seen]
            if len(rest) == 1 and rest[0][2].get("name"):
                g, c, h = rest[0]
                return h["name"], "hero", c
        return raw, "unknown", None

    def living_enemies(self):
        loc = self.loc
        names = [loc.monster(v["cls"]) if isinstance(v, dict) else loc.monster(v)
                 for v in self.snapshot["enemy"].values()]
        names = [safe_name(n) for n in names]
        out = []
        for n in names:                       # 去重保序
            if n not in out:
                out.append(n)
        if not out and self.battle is not None:
            out = sorted(safe_name(x) for x in (self.battle["enemies"] or
                                                self.battle["fallback_enemies"]))
        return out

    def field_rows(self):
        """场上单位与站位，分三行：我方 / 敌方 / 尸体。

        站位来自日志的 RERANK-POS（pos=1 是最前排），每方各自从 1 数。
        尸体也是真实单位：占格子、挡走位，所以单独一行并注明不是活敌。
        """
        def rows(bucket, translate):
            items = []
            for guid, info in self.snapshot[bucket].items():
                if not isinstance(info, dict):
                    items.append((99, translate(guid, info)))
                else:
                    items.append((info.get("pos") or 99, translate(guid, info["cls"])))
            items.sort(key=lambda x: (x[0], x[1]))
            return items

        def hero_name(guid, cls):
            h = (self.roster.heroes or {}).get(str(guid))
            return (h or {}).get("name") or self.hero_display(cls)

        def foe_name(guid, cls):
            return safe_name(self.loc.monster(cls) or cls)

        def corpse_name(guid, cls):
            return safe_name(self.loc.monster(cls) or "尸体")

        out = {}
        for key, bucket, fn in (("hero", "hero", hero_name),
                                ("enemy", "enemy", foe_name),
                                ("corpse", "corpse", corpse_name)):
            out[key] = ["%d 号位 %s" % (p, n) if p != 99 else n
                        for p, n in rows(bucket, fn)]
        return out

    # ---------------- 副本状态（跨重启）
    def ensure_raid(self, ts=""):
        if self.raid is not None:
            return self.raid
        st = None
        if self.state_path and os.path.exists(self.state_path):
            try:
                if time.time() - os.path.getmtime(self.state_path) < 12 * 3600:
                    st = json.load(open(self.state_path, encoding="utf-8"))
            except Exception:
                st = None
        if st and st.get("start"):
            self.raid = st
            self.raid.setdefault("loot", [])
            self.raid.setdefault("events", [])
            self.raid["resumed"] = True
            print("[续接] 读回上一段副本进度（出发于 %s）" % st["start"])
        else:
            self.event_count += 1
            self.raid = {"id": self.event_count, "start": ts, "loot": [], "events": [],
                         "party_guids": [],
                         "baseline": {g: {"name": h.get("name"), "hp": h.get("hp"),
                                          "stress": h.get("stress"),
                                          # 出发那一刻是否已经阵亡：结算只认"由活变死"
                                          "dead": bool(h.get("dead")),
                                          "quirks": list(h.get("quirks") or [])}
                                      for g, h in self.roster.heroes.items()},
                         "resumed": False}
            self.save_raid(force=True)
        return self.raid

    def save_raid(self, force=False):
        if not self.state_path or not self.raid:
            return
        now = time.time()
        if not force and now - self._last_save < 3:
            return
        self._last_save = now
        try:
            self.raid["saved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            json.dump(self.raid, open(self.state_path, "w", encoding="utf-8"),
                      ensure_ascii=False)
        except Exception:
            pass

    def refresh(self):
        if self.refresh_fn:
            try:
                self.refresh_fn()
                self.roster.reload()
            except Exception:
                pass

    def hero_metrics(self):
        return {g: {"name": h.get("name"), "hp": h.get("hp"), "stress": h.get("stress")}
                for g, h in self.roster.heroes.items()}

    def close_camp(self, ts, inline=False):
        """扎营收尾。

        inline=True：不单独出一张卡，把结果挂在 self._camp_inline 上，
        由紧接着的结算卡一起写。回城/结算时用这个 —— 否则「扎营」这张
        会在回城那一刻才补出来，和结算、城镇挤在同一秒，读起来像三张连播。
        """
        c = self.camp
        self.camp = None
        if not c:
            return
        self.refresh()                     # 再读一次，作为"扎营后"
        after = self.hero_metrics()
        changes = []
        for g, b in (c["before"] or {}).items():
            a = after.get(g)
            if not a:
                continue
            if b.get("stress") is None or a.get("stress") is None:
                continue
            d_hp = round((a.get("hp") or 0) - (b.get("hp") or 0), 1)
            d_st = int((a.get("stress") or 0) - (b.get("stress") or 0))
            if d_hp or d_st:
                changes.append({"name": a.get("name"), "hp": d_hp, "stress": d_st,
                                "hp_now": a.get("hp"), "stress_now": a.get("stress")})
        scene = {"kind": "camp", "t": c["start"], "end": ts,
                 "party": c["party"], "changes": changes,
                 "corpses": [], "ctx": self.party_context()}
        if inline:
            self._camp_inline = scene
            return scene
        self.emit(scene)
        return scene

    def corpse_note(self):
        """地上尸体单位。直接用游戏内的显示名（含 mod 译名），不做改写。

        尸体在 DD 里是刻意设计：占据格子、阻挡位移、影响阵型，所以要让模型知道
        "那不是活着的敌人，但确实占着位置"。
        """
        out = []
        for v in self.snapshot["corpse"].values():
            label = self.loc.monster(v["cls"] if isinstance(v, dict) else v) or "尸体"
            if label not in out:
                out.append(label)
        return out

    def live_hero(self, guid, fallback=None):
        """现取这个人的最新状态。

        名册每次刷新都会建一批新字典，所以不能在进场时把对象存下来一直用——
        那样换装、得病、治好、改名都不会反映出来。这里按 guid 现查。
        """
        h = (self.roster.heroes or {}).get(guid)
        return h if isinstance(h, dict) else (fallback or {})

    def seed_known_dead(self):
        """启动时先把"名册里已经是 status 3"的人记下来。

        这样即使这趟阵亡发生在工具启动之前，之后被墓园事件复活时也能认出
        "谁从墓园里回来了"，而不是默默当成一个普通在镇上的英雄。
        """
        self.known_dead = {str(g) for g, h in (self.roster.heroes or {}).items()
                           if h.get("dead")}
        return len(self.known_dead)

    def _cur_week_int(self):
        """当前是第几周（战役记录里最大的章节号）。拿不到就当 0。"""
        try:
            k = self.campaign.latest_chapter() if getattr(self, "campaign", None) else None
            return int(k) if k is not None else 0
        except Exception:
            return 0

    def reconcile_dead(self, notify=False):
        """名册说"他又活了" → 撤销阵亡标记。

        暗黑地牢里阵亡不是永久的：墓园事件、部分 mod 都能把英雄复活。
        所以 `dead_guids` 不能当成永久黑名单——每次拿到新名册（20 秒一次）
        都核对一次：如果这个 guid 的 roster.status 不再是 3、血量也不是 -1，
        就说明他已经回来了，立刻放行，后面的站位/队伍/档案都按活人处理。

        notify=True 时把名字记进 `_revived`，回城那一拍会写成
        「XXX复活了」，接在镇上事件后面（见 town_log_items）。
        """
        revived = []
        watch = set(getattr(self, "dead_guids", set())) | set(getattr(self, "known_dead", set()))
        for g in watch:
            h = (self.roster.heroes or {}).get(str(g))
            if not h:
                continue
            if h.get("dead") or (h.get("hp") is not None and h.get("hp") < 0):
                continue
            # status=1 是"正在出击"：人还在副本里，阵亡状态还没写进存档。
            # 这一趟刚死的人在回城那一拍正好是这种 —— 如果这里放行，
            # 结算/回城就会播报"刚死的人复活了"（凭空复活）。
            if h.get("status") == 1:
                continue
            # 死亡当周不可能复活：墓园事件只会让"早就进了墓地的人"回来，
            # 死在当周的人要等到之后的某一周才有机会。这里拿死亡时的周数
            # 和当前周比，死了还没跨周的一律不算。
            dw = getattr(self, "_death_week", {}).get(str(g), 0)
            if dw and dw >= self._cur_week_int():
                continue
            # 名册如果还是"他死之前"那一份，就不能据此判断复活：
            # 刚看到死亡行、下一次解码还没发生时，名册里当然还是活着的。
            died_at = getattr(self, "_death_at", {}).get(str(g), 0)
            if died_at and getattr(self.roster, "mtime", 0) < died_at:
                continue
            self.dead_guids.discard(g)
            self.known_dead.discard(g)
            revived.append(h)
        if not revived:
            return []
        names = {h.get("name") for h in revived}
        # 这一趟还没结算的话，他不再是"没回来"的人
        self.death_log = [d for d in (getattr(self, "death_log", []) or [])
                          if d.get("name") not in names]
        for h in revived:
            nm = h.get("name") or "？"
            print("[复活] %s 回到了队伍" % nm)
            if notify:
                if not isinstance(getattr(self, "_revived", None), list):
                    self._revived = []
                if nm not in self._revived:
                    self._revived.append(nm)
        return revived

    def revived_heroes(self):
        """记录里阵亡、现在却活着的人 → [(名字, 第几周)]。

        墓园事件 / mod 可以把人复活，"曾经 died"不等于"现在还是死的"。
        这里只做事实对照：某条已完成记录里标了 died，而名册现在不是 status 3，
        就说明他后来被复活了。
        """
        if getattr(self, "campaign", None) is None:
            return []
        try:
            chapters = self.campaign.chapters() or {}
        except Exception:
            return []
        out = {}
        for ci, ch in chapters.items():
            try:
                cnum = int(ci)
            except Exception:
                cnum = 0
            for v in (ch or {}).values():
                if not (isinstance(v, dict) and "success" in v
                        and v.get("start") is False):
                    continue
                for h in (v.get("heroes") or {}).values():
                    nm = h.get("name")
                    if not (nm and h.get("died")):
                        continue
                    cur = (self.roster.by_name or {}).get(nm)
                    if cur and not cur.get("dead") and cur.get("status") != 1:
                        if nm not in out or cnum > out[nm]:
                            out[nm] = cnum
        return sorted(out.items(), key=lambda x: -x[1])

    def _trim_party(self):
        """一队最多四人。多出来的只能是上一趟的残留，按"最后看到"的顺序留后四个。"""
        if len(self.heroes_in_raid) <= 4:
            return
        keep = list(self.heroes_in_raid.items())[-4:]
        self.heroes_in_raid = dict(keep)
        print("[队伍] 超过四人，已裁到最近出场的四位")

    def _begin_party_sync(self):
        """新的一场战斗开始：攒这一场 RERANK 里出现的我方 guid。"""
        self._sync_guids = []
        self._sync_on = True

    def _finish_party_sync(self):
        """用"这一场实际出场的人"整体替换队伍档案。

        RERANK 的全场刷新是游戏自己列的、此刻在场的单位：我方那几条就是
        这一趟真正带出来的人。拿它替换，任何上一趟留下的名字都会被清掉。
        已经阵亡的 guid 不再补回来。
        """
        if not self._sync_on:
            return
        self._sync_on = False
        guids = []
        for g, c in self._sync_guids:
            if str(g) in getattr(self, "dead_guids", set()):
                continue
            if (g, c) not in guids:
                guids.append((g, c))
        guids = guids[:4]                 # 一队最多四人
        self._sync_guids = []
        if not guids:
            return
        fresh = {}
        for g, c in guids:
            h = (self.roster.heroes or {}).get(str(g))
            if h and (h.get("dead") or (h.get("hp") is not None and h.get("hp") < 0)):
                continue                  # 名册里已阵亡：不要带回来
            if h:
                fresh[(str(g), h.get("class") or c)] = h
        if not fresh:
            return
        dropped = set(self.heroes_in_raid) - set(fresh)
        self.heroes_in_raid = fresh
        if dropped:
            names = []
            for g, c in dropped:
                nm = (self.roster.heroes.get(str(g)) or {}).get("name") or c
                names.append(nm)
            print("[队伍] 这些人不在这趟里，已移出档案：%s" % "、".join(names))

    def party_names(self):
        names = []
        for (g, c), h0 in self.heroes_in_raid.items():
            h = self.live_hero(g, h0)
            nm = h.get("name") or self.loc.hero_class(c)
            if nm not in names:
                names.append(nm)
        return names

    # ---------------- 这一趟：地牢 / 任务 / 所在区域
    def quest_ctx(self):
        """这一趟的地牢与任务（中途也拿得到）。

        来源有两条，按可靠度排：
          1. `quest_start` 那句语音（/vo/neutral/weald_cleanse）——进副本那一刻就有；
          2. 存档里 `start=True` 的任务记录——工具中途启动时靠它补。
        刻意**不**用 `latest_quest()`：那是"上一趟打完了什么"，拿它当这一趟
        就会出现"在兽窟里被告知这是荒野"这种错配。
        """
        q = dict((self.raid or {}).get("quest") or {})
        need_more = not (q.get("dungeon") and q.get("difficulty"))
        if need_more and getattr(self, "campaign", None) is not None:
            try:
                cur = self.campaign.current_quest(q.get("dungeon_id") or "",
                                                  q.get("quest_id") or "") or {}
            except Exception:
                cur = {}
            # 存档里那条"正在打"的记录也带难度/长度，但必须地牢+任务都对得上，
            # 否则宁可只写"荒野 · 清剿"，也不能把别的任务难度安到这一趟。
            same = cur and ((not q.get("dungeon_id") or
                             cur.get("dungeon_id") == q.get("dungeon_id")) and
                            (not q.get("quest_id") or
                             cur.get("quest_id") == q.get("quest_id")))
            if same:
                added = False
                for k, v in cur.items():
                    if v and not q.get(k):
                        q[k] = v
                        added = True
                if added and self.raid is not None:
                    self.raid["quest"] = dict(q)
                    self.save_raid()
        return q

    @staticmethod
    def quest_line(q):
        bits = [_txt(q.get("dungeon")), _txt(q.get("quest"))]
        if q.get("difficulty"):
            bits.append(_txt(q["difficulty"]))
        if q.get("length"):
            bits.append(_txt(q["length"]))
        return " · ".join(x for x in bits if x)

    def where_line(self):
        kind = (self.area or {}).get("kind") or self.last_area_kind
        if not kind:
            return ""
        return "房间" if kind == "room" else "走廊"

    def _quest_from_audio(self, audio):
        """从任务语音里读地牢与任务类型。

        /vo/neutral/weald_cleanse              → 荒野 · 清剿（出发）
        /vo/good/weald_success_cleanse_01      → 同上，且知道成功了
        /vo/bad/weald_failure_cleanse_02       → 同上，且知道没办成
        """
        m = RE_VO.search(audio or "")
        if not m:
            return {}
        tok = m.group(1).lower()
        parts = tok.split("_")
        dungeon = next((x for x in parts if x in VO_DUNGEONS), "")
        quest = next((x for x in VO_QUESTS if x in parts), "")
        success = True if "success" in parts else (False if "failure" in parts else None)
        if not (dungeon or quest):
            return {}
        return {"dungeon_id": dungeon, "quest_id": quest, "success": success}

    def _apply_quest(self, did="", qid="", success=None):
        did, qid = _txt(did), _txt(qid)
        if not (did or qid) and success is None:
            return
        raid = self.ensure_raid(self.last_ts)
        q = dict(raid.get("quest") or {})
        if did:
            q["dungeon_id"] = did
            q["dungeon"] = (self.loc.get("dungeon_name_" + did)
                            or _nice_id_name(did))
        if qid:
            q["quest_id"] = qid
            q["quest"] = Campaign.QUEST_KIND.get(qid, _nice_id_name(qid))
        if success is not None:
            q["success"] = bool(success)
        raid["quest"] = q
        self.save_raid(force=True)

    def seed_party_by_names(self, names):
        """出发记录里只有人名：按名册补成 (guid, 职业)，这样档案/血量当场就有。

        只在队伍还是空的时候补，不覆盖已经由日志认下来的队伍。
        """
        if self.heroes_in_raid:
            return 0
        for nm in list(names or [])[:4]:   # 一队最多四人
            h = (self.roster.by_name or {}).get(nm)
            if h and h.get("class") and not h.get("dead"):
                self.heroes_in_raid[(str(h.get("guid")), h["class"])] = h
        return len(self.heroes_in_raid)

    # ---------------- 瞬时事件（只报一次）
    def add_effect(self, who, what, detail=""):
        key = (who or "", what, detail or "")
        if key in self._seen_effects:
            return
        self._seen_effects.add(key)
        self.pending_effects.append({"who": who or "", "what": what,
                                     "detail": detail or "", "t": self.last_ts})

    def scan_effects(self):
        """从名册兜一层：濒死 / 折磨 / 美德。

        日志里的 `deaths_door` / `afflicted` / `virtue` 不带名字，崩溃那一行
        （`X: I have aquired the trait:`）带名字但只在部分版本出现。所以两条都收：
        日志给"什么时候发生"，名册（hp=0、affliction_type_id、virtue_type_id）给"是谁"。
        每人每种只报一次，报过就不再出现——这就是"死亡/濒死只展示一个回合"。
        """
        for p in self.party_context():
            if p.get("fallen"):
                continue
            if p.get("hp") == 0:
                self.add_effect(p["name"], "濒死")
            if p.get("affliction_id"):
                self.add_effect(p["name"], "精神崩溃", p.get("affliction") or "")
            if p.get("virtue_id"):
                self.add_effect(p["name"], "显现美德", p.get("virtue") or "")

    def prime_effects(self):
        """把"此刻已经存在"的濒死/折磨/美德记成已看过，不算刚发生。

        工具中途接入、或读到的名册本来就是最新状态时，如果不先压一遍，
        第一拍就会把"他三个小时前就疯了"当成"这一拍刚崩溃"。
        """
        for p in self.party_context():
            if p.get("hp") == 0:
                self._seen_effects.add((p["name"], "濒死", ""))
            if p.get("affliction_id"):
                self._seen_effects.add((p["name"], "精神崩溃", p.get("affliction") or ""))
            if p.get("virtue_id"):
                self._seen_effects.add((p["name"], "显现美德", p.get("virtue") or ""))
        self.pending_effects = []

    def collect_effects(self):
        self.scan_effects()
        out = list(self.pending_effects)
        self.pending_effects = []
        return out

    def _decorate(self, sc):
        """给场景挂上"这一趟在哪、打什么"和"此刻在房间还是走廊"。"""
        if sc.get("kind") in ("depart", "combat_round", "death", "map_area",
                              "curio", "camp", "retreat"):
            q = self.quest_ctx()
            if q:
                sc["quest"] = q
            where = self.where_line()
            if where:
                sc.setdefault("where", where)
        return sc

    def party_context(self):
        """队伍此刻的样子（每次都从名册现取，不受进场时的快照影响）。

        quirk_ids / trinket_ids 不做截断——展示时再按需挑，否则"第 7 个怪癖"
        这种变化会看不见，档案就会一直停在旧状态。
        """
        out = []
        for (g, c), h0 in self.heroes_in_raid.items():
            h = self.live_hero(g, h0)
            qids = list(h.get("quirks") or [])
            tids = list(h.get("trinkets") or [])
            # 疾病在名册里也是"怪癖 id"，靠 diseases 集合分流；两栏分开列，
            # 免得卡里把「染病」写成「怪癖」
            dids = [q for q in qids if q in self.diseases]
            out.append({
                "guid": g,
                "name": h.get("name") or self.loc.hero_class(c),
                "class": self.loc.hero_class(c),
                "class_id": c,
                "hp": h.get("hp"), "stress": h.get("stress"),
                "affliction": self.loc.affliction(h.get("affliction")),
                "affliction_id": h.get("affliction") or "",
                "virtue": self.loc.virtue(h.get("virtue")),
                "virtue_id": h.get("virtue") or "",
                "quirks": [self.loc.quirk(q) for q in qids],
                "quirk_ids": qids,
                "diseases": [self.loc.quirk(q) for q in dids],
                "disease_ids": dids,
                "trinkets": [self.loc.trinket(t) for t in tids],
                "trinket_ids": tids,
                # 死活以 roster.status 为准（3 = 阵亡）。血量不能当判据：
                # 回城后死者的 current_hp 会被写成 1.0，跟活人一样；
                # -1 只在他刚倒下、还没结算的那一小段时间里出现，所以也留着。
                "fallen": bool(h.get("dead"))
                          or (h.get("hp") is not None and h.get("hp") < 0)
                          or (str(g) in getattr(self, "dead_guids", set())),
            })
        return out

    # ---------------- 本次出击的队伍档案
    @staticmethod
    def _probe_inraid(work):
        """probe/game.json 的 inraid（镇上 false，副本 true）。

        它是启动时解码的快照，运行中会偏旧，只作辅助判据；
        主判据是 persist.raid.json 新鲜度。读不了就 False，不影响主流程。
        """
        try:
            d = json.load(open(os.path.join(work or "", "game.json"), encoding="utf-8"))
            return bool((d.get("base_root") or {}).get("inraid"))
        except Exception:
            return False

    def seed_party(self, save_dir, jar, names, work):
        """工具在一趟副本中途启动时，日志里没有 quest_start，队伍会是空的。

        结果就是 prompt 里一个人名都没有——只有位置和事件。**按场景选来源**，
        不再按兜底优先级撞（阵营-01：镇上启动时 status==1 只剩 1 个人，
        而最可靠的 last_party 被 _quest_start_ts 挡住永远轮不到）：
          在副本里（persist.raid.json 新鲜，或 game.json 的 inraid=true）→ raid 的 party
          在镇上                                → last_party（上一趟归来的队伍）
          都没有                                → status==1 兜底，日志标注
          最后才是战役日志里"正在打"的那趟任务的队员
        职业一律以名册（roster）为准，因为任务记录里的 class 可能是哈希。
        """
        if self.heroes_in_raid:
            return 0
        self.seed_source = ""
        # 先把名册刷到最新：roster.status / last_party 是判断"谁在出击"的关键，
        # 用 20 秒前的那份可能会把刚回城的人当成还在副本里。
        if getattr(self, "refresh_fn", None):
            try:
                self.refresh()
            except Exception:
                pass
        guids = []
        raid_fresh = False
        try:
            src = os.path.join(save_dir, "persist.raid.json")
            # 太久没动过的 raid 存档是上一趟留下的，别拿来当"当前队伍"
            raid_fresh = os.path.exists(src) and (time.time() - os.path.getmtime(src) < 12 * 3600)
            # 刚进副本那一刻调用时，还要求它确实是这次写的：
            # 上一趟的 raid.json 可能才过了几分钟，光看 12 小时窗口分不出来
            qs = getattr(self, "_quest_start_ts", 0)
            if qs:
                try:
                    raid_fresh = raid_fresh and os.path.getmtime(src) >= qs - 600
                except OSError:
                    raid_fresh = False
        except Exception:
            raid_fresh = False
        if raid_fresh:
            try:
                d = decode_save(jar, os.path.join(save_dir, "persist.raid.json"),
                                os.path.join(work, "raid_seed.json"), names) or {}
                guids = ((d.get("base_root") or {}).get("party") or {}).get("heroes") or []
                if guids:
                    self.seed_source = "persist.raid.json"
            except Exception:
                guids = []
        inraid = raid_fresh or self._probe_inraid(work)
        # 在镇上：last_party 就是上一趟归来的队伍。以前只在"刚出发那一刻"
        # 才敢用它（_quest_start_ts 非 0），镇上启动永远轮不到——
        # 队伍就缩成了 status==1 残留的那一个人（TRIAGE 阵营-01）。
        if not guids and not inraid:
            cand = [str(g) for g in (getattr(self.roster, "last_party", []) or [])]
            guids = [g for g in cand
                     if (self.roster.heroes.get(g) or {}).get("class")
                     and not (self.roster.heroes.get(g) or {}).get("dead")]
            if guids:
                self.seed_source = "last_party"
        # 都没有才退回 status==1：游戏标的"正在出击"，但实测回城后也会残留
        if not guids:
            guids = [g for g, h in (self.roster.heroes or {}).items()
                     if h.get("status") == 1 and not h.get("dead")]
            if guids:
                self.seed_source = "status==1（兜底）"
        if not guids and getattr(self, "campaign", None) is not None:
            # 只认"正在打的那趟"（start=True）。以前这里还退到 latest_quest()
            # （最后一条**已打完**的记录），中途启动时补进来的正是上一趟的人，
            # 连已经阵亡的都会混进档案。宁可先空着，等第一场战斗的 RERANK 来定。
            try:
                names = (self.campaign.current_quest() or {}).get("party") or []
            except Exception:
                names = []
            if names:
                self.seed_party_by_names(names)
                if self.heroes_in_raid:
                    self.seed_source = "战役记录（正在打的那趟）"
        # 矛盾告警（不是修复，是留证据，TRIAGE 阵营-01）：
        # status==1 的人数与 last_party 人数对不上，说明至少有一个来源不可信。
        s1_n = len([h for h in (self.roster.heroes or {}).values()
                    if h.get("status") == 1 and not h.get("dead")])
        lp_n = len([g for g in (getattr(self.roster, "last_party") or [])
                    if (self.roster.heroes.get(g) or {}).get("class")
                    and not (self.roster.heroes.get(g) or {}).get("dead")])
        if s1_n != lp_n:
            print("[队伍] status=1 命中 %d 人，last_party %d 人，已按 %s 取"
                  % (s1_n, lp_n, self.seed_source or "（两个来源都没取到）"))
        for g in guids[:4]:               # 一队最多四人
            info = (self.roster.heroes or {}).get(str(g))
            if info and info.get("class") and not info.get("dead"):
                self.heroes_in_raid[(str(g), info["class"])] = info
        if self.heroes_in_raid:
            self.prime_effects()
        return len(self.heroes_in_raid)

    def party_pack_text(self, kind=""):
        """这一趟四个人的背景资料（放 user 段开头，跟着事实走）。

        - 每次调用都从名册现取：换装、染病、治愈、改名当场就跟上；
        - 另外顺手比一次上一次，把"刚刚发生了什么变化"记成事件发给模型；
        - 文本按签名缓存，签名没变就不重新排版（省 CPU，不是省 token）。
        """
        cfg = self.cfg or {}
        ctx = self.party_context()
        if ctx:
            changes = party_diff(self._ctx_prev, ctx, self.loc, self.diseases)
            if changes:
                self.pending_changes.extend(changes)
                for c in changes:
                    print("[队伍] " + c)
            self._ctx_prev = {p["guid"]: dict(p) for p in ctx}

        if not cfg.get("knowledge_on", True) or not cfg.get("party_pack_on", True):
            return ""
        if not ctx:
            return ""
        # 营地场景用营地那段介绍，其余用公会那段；两者分开缓存
        mode = "camp" if kind == "camp" else "field"
        sig = (mode,) + tuple((p.get("guid"), p.get("name"), p.get("class_id"),
                               bool(p.get("fallen")),      # 阵亡要立刻反映到档案
                               tuple(p.get("quirk_ids") or ()),
                               tuple(p.get("trinket_ids") or ())) for p in ctx)
        if sig == self._pack_sig:
            return self._pack_text
        lines, used = party_pack(ctx, self.loc, self.diseases, kind=kind,
                                 notes=self.disease_notes)
        self._pack_sig = sig
        self._pack_text = "\n".join(lines)
        if self._pack_text:
            print("[知识] 队伍档案：%d 人 / %d 字" % (len(lines), used))
        return self._pack_text

    def take_changes(self):
        """取走这一场要附带的变化（取完就清空，避免反复播报）。"""
        ch = list(self.pending_changes)
        self.pending_changes = []
        return ch

    def recap_text(self, n=None, per=150):
        """最近几段旁白的「精华」，只给模型接前文用。

        每段取**开头两句 + 结尾一句**（按句切，不切在半句上），总量约 per 字：
        既记得刚写到哪儿，又不会把上下文撑爆（三段全文就是 1000+ 字）。
        `n` 默认跟设置页的「回看几回合」走。
        """
        cfg = self.cfg or {}
        if not cfg.get("recap_on", True):
            return ""
        if n is None:
            n = cfg.get("window", self.window)
        try:
            n = max(0, min(3, int(n)))
        except Exception:
            n = 2
        out = []
        for t in (list(self.recent_out)[-n:] if n else []):
            s = _clip_recap(t, per)
            if s:
                out.append("· " + s)
        return "\n".join(out)

    def party_bible_text(self, wb):
        """玩家世界观里和这一队相关的段落。没命中就退回全文。"""
        cfg = self.cfg or {}
        if not wb:
            return ""
        if not cfg.get("bible_filter_on", True):
            return wb
        try:
            roster_names = [h.get("name") for h in (self.roster.heroes or {}).values()]
        except Exception:
            roster_names = []
        picked = party_bible(wb, self.party_context(), roster_names,
                             int(cfg.get("bible_budget", 900)))
        if not picked.strip():
            return wb
        dropped = len(wb) - len(picked)
        if dropped > 120:
            print("[知识] 世界观按队伍筛过：%d→%d 字" % (len(wb), len(picked)))
        return picked

    # ---------------- 场景产出
    def emit(self, scene):
        self.scene_queue.append(self._decorate(scene))

    def enemy_docs(self, classes):
        """这一战的敌人里，玩家在「世界知识」写过正文的那些：{id: 正文}。

        先按 id 精确匹配（`monsters:yama_first_A`）；对不上再按**显示名**匹配 ——
        阎罗王的一形态叫 `yama_first_A`、二形态 `yama_second_A`、三形态
        `yama_third_A`，是同一场 boss 的三段，玩家只写了一段，另两段也该用它。

        刻意不再按"去掉 `_A/_B/_C` 同族"匹配：`yama_third_A` 会因此吃到
        `yama_third_B`（阎王化身）的正文，同一个名字下冒出两段不同的设定，
        比漏一条更误导。显示名兜底只在"同名下只有一份正文"时生效
        （见 `mob_doc_name`），同名多份不同正文就不猜。
        """
        out = {}
        for cid in (classes or ()):
            doc = self.mob_doc.get(cid)
            if not doc:
                nm = (self.loc.monster(cid) or "").strip()
                if nm:
                    doc = self.mob_doc_name.get(nm)
            if doc:
                out[cid] = doc
        return out

    def close_round(self, force=False):
        """收一拍。force=True 是"这场战斗结束了"，不受回合数与显著性约束。

        为什么要有 force：`emit_every=2` 时奇数回合会 return（动作留到下一张卡），
        可 BOSS 往往死在奇数回合 —— 这一拍一 return，就再也没机会说了，
        直接跳到结算，玩家看到的就是"没打 BOSS 就结算了"。
        """
        self._finish_party_sync()          # 先按"这一场实际出场的人"校正队伍
        r, b = self.round, self.battle
        self.round = None
        if b is None:
            return
        if r and r["actions"]:
            b["rounds"].append(r)
        elif not force:
            return                          # 这一拍没有动作：非强制就不出卡
        if not b["rounds"]:
            return
        if not force and len(b["rounds"]) < self.min_rounds:
            return
        cfg = self.cfg or {}
        emit_every = max(1, int(cfg.get("emit_every", self.emit_every)))
        win_n = max(1, int(cfg.get("window", self.window)))
        salience = float(cfg.get("salience", self.salience))
        if not force and b["round_no"] % emit_every != 0:
            return
        # 已经播过的回合不再重复（force 时尤其重要：上一张卡可能刚播过第 4 回合）
        done = int(b.get("emitted_to") or 0)
        pending = [rr for rr in b["rounds"] if rr["no"] > done]
        if force:
            # 战斗结束：只补"还没播过的回合"。全都播过了就不再重复一张，
            # 否则会出现"同一段打两遍"的观感。
            if not pending:
                return
            window = pending[-win_n:]
        else:
            window = list(b["rounds"])[-win_n:]
        if salience and not force:
            score = 0.0
            for rr in window:
                for a in rr["actions"]:
                    score += 0.4 * sum(1 for x in a.get("rolls", []) if x["hit"])
                    score += 3 if a.get("crit") else 0
                    score += 2.5 * a.get("kill", 0)
                    score += 1.5 * a.get("heal", 0)
            if score < salience:
                return
        # 两方名单每拍都全量带走（玩家要求：卡尾「我方 / 敌方」两段，每回合都列）。
        # 以前是"整场只报一次"，一旦那张卡出问题、或 boss 比杂兵晚出手，
        # 模型后半场就完全看不到这些设定，写出来的东西忽有忽无。
        classes = set(b.get("enemy_classes") or ())
        for v in (self.snapshot.get("enemy") or {}).values():
            if isinstance(v, dict) and v.get("cls"):
                classes.add(v["cls"])      # 站位表里的敌方，没出手也算"在场"
        classes = sorted(classes)
        b["emitted_to"] = window[-1]["no"]
        self.emit({
            "kind": "combat_round", "t": window[0]["t"], "raid": None,
            "battle_id": b["id"], "round_from": window[0]["no"],
            "round_to": window[-1]["no"], "focus_round": window[-1]["no"],
            "final_round": bool(force),
            "enemies": self.living_enemies(),
            "enemy_ids": classes,
            "enemy_kb": bool(classes),
            # 玩家手写的敌人设定：按 id / 同族 / 显示名三级取
            "enemy_docs": self.enemy_docs(classes),
            "corpses": self.corpse_note(),
            "party": self.party_names(),
            "actions": [a for rr in window for a in rr["actions"]],
            # 这一拍倒下的敌人：只知道"死了谁"，不知道是谁杀的。
            # 同一 window 里两只同名的怪各记一次，合并成「农工×2」。
            "slain": _slain_merge(window, b),
            # 后台解出来的 persist.raid.json 快照：敌方血量/状态、火把、突袭、回合
            "raid_live": raid_notes(getattr(self, "raid_live", None), self.loc,
                              getattr(self.roster, "heroes", None)),
            # 站位与"这一拍里的濒死/崩溃/美德"：都是当场事实，报完即弃
            "field": self.field_rows(),
            "effects": self.collect_effects(),
            "ctx": self.party_context(),
        })

    def quest_return_line(self, rec):
        """用游戏自带的 str_returned_from_<任务>_<地牢>_<成败> 文案来写「归来」这句。"""
        q = Campaign._clean(rec.get("quest")) or ""
        dt = Campaign._clean(rec.get("dungeon_type")) or ""
        if not q or not dt:
            return ""
        res = "success" if rec.get("success") else "failure"
        tpl = (self.loc.pick("str_returned_from_%s_%s_%s" % (q, dt, res))
               or self.loc.pick("str_returned_from_%s_%s_success" % (q, dt))
               or self.loc.pick("str_returned_from_%s_%s_failure" % (q, dt)))
        if not tpl:
            return ""
        names = [h.get("name") for h in (rec.get("heroes") or {}).values() if h.get("name")]
        diff = Campaign.DIFF.get(rec.get("difficulty"), "")
        length = Campaign.LEN.get(rec.get("length"), "")
        txt = re.sub(r"\{?[a-z_]+\}", "", tpl) if False else tpl
        txt = re.sub(r"\{\?[a-z_]+\}", "", txt)          # 去掉 {?hero_names} 这类条件标记
        try:
            txt = txt % ("、".join(names), diff, length)
        except Exception:
            txt = re.sub(r"%s", "", txt)
        return txt.replace("（）", "").strip()

    def _on_death(self, guid, name, cls_name, ts):
        """日志里出现 death start → 判一次是不是我方的人。

        游戏对**每个**倒下的单位都打这一行（敌人、尸体、我方），
        只有 guid 在名册里才是玩家的人。同一 guid 只播报一次。
        血量为 -1 是游戏给"已倒下"的标记（见 persist.roster.json），
        所以这里不依赖血量：日志比存档快得多。
        """
        guid = str(guid)
        info = self.roster.heroes.get(guid)
        if not info:
            # 敌方倒下。日志只打"有个单位死了"，**不给击杀者** ——
            # 以前把 kill_monster 记到当前出手者头上，碰上"出手者自己被反伤打死"
            # 就会写成"犁马放倒 1 个"，模型顺着编成"我方有人被击倒"。
            # 这里只记名字，由卡里单独一行说"这一拍倒下的敌人"。
            nm = (name or "").strip()
            if not nm:
                return
            # 同一场战斗里同一个 guid 只记一次。
            # boss 血量归零时先打一条 death start，过一会儿复活，再被打死又打一条 ——
            # 以前按"名字不在本回合列表里"判断，跨回合就会写成"倒下两次"
            # （实测阎罗王 GUID 1765 在 01:32:14 和 01:33:43 各来了一次）。
            if self.battle is not None:
                seen = self.battle.setdefault("slain_guid", set())
                if guid in seen:
                    return
                seen.add(guid)
            item = {"guid": guid, "name": nm}
            if self.round is not None:
                self.round.setdefault("slain", []).append(item)
            elif self.battle is not None:
                self.battle.setdefault("slain_late", []).append(item)
            return
        # 日志可能是跨启动累积的：翻到上一趟的 death 行时，别当成本趟的阵亡
        start = (self.raid or {}).get("start") or ""
        if start and ts and ts < start:
            return
        if guid in self.dead_guids:
            return
        self.dead_guids.add(guid)
        self._death_at[guid] = time.time()
        self._death_week[guid] = self._cur_week_int()
        cls = info.get("class") or cls_name
        nm = info.get("name") or name
        self.death_log.append({"guid": guid, "name": nm,
                               "class": self.loc.hero_class(cls), "t": ts})
        print("[阵亡] %s（%s）" % (nm, self.loc.hero_class(cls)))
        # 立刻排一个阵亡场景：这是整场里最重的一拍，不能等结算才说。
        # 排完就把他从"这一趟的队伍"里摘掉——之后每回合的站位/档案里不会再有他，
        # 也就不会出现"人已经埋了还每回合提一句"。
        self._finish_party_sync()
        alive = [p["name"] for p in self.party_context()
                 if p.get("name") and p["name"] != nm]
        field = self.field_rows()
        self.emit({"kind": "death", "t": ts, "name": nm,
                   "class": self.loc.hero_class(cls),
                   "enemies": self.living_enemies() if self.battle else [],
                   "party": alive, "ctx": self.party_context(),
                   "field": field, "effects": self.collect_effects()})
        for key in [k for k in list(self.heroes_in_raid) if str(k[0]) == guid]:
            self.heroes_in_raid.pop(key, None)

    def on_curio(self, ev, ts):
        """一次奇物互动 → 一个场景（同一条记录只报一次）。"""
        key = ev.get("key") or (ev.get("curio_id"), ev.get("result"), ev.get("hero"))
        if key in self._curio_done:
            return
        self._curio_done.add(key)
        self.emit({"kind": "curio", "t": ts,
                   "curio": ev.get("curio") or "",
                   "desc": ev.get("desc") or "",
                   "result": ev.get("result") or "",
                   "hero": ev.get("hero"),
                   "quirk_gain": ev.get("quirk_gain") or [],
                   "stress_delta": ev.get("stress_delta"),
                   "hp_delta": ev.get("hp_delta"),
                   "area": (self.area or {}).get("id", ""),
                   "ctx": self.party_context()})

    def close_area(self, min_steps=6):
        a = self.area
        self.area = None
        if a:
            self.last_area_kind = a["kind"]
        if not a:
            return
        quiet = not a["loot"] and not a["events"]
        if quiet and (a["steps"] == 0 or (a["kind"] == "corridor" and a["steps"] < min_steps)):
            return
        self.emit({"kind": "map_area", "t": a["enter"], "area_kind": a["kind"],
                   "area_id": a["id"], "steps": a["steps"], "loot": a["loot"][:12],
                   "events": a["events"], "ctx": self.party_context(),
                   "raid_live": raid_notes(getattr(self, "raid_live", None), self.loc,
                              getattr(self.roster, "heroes", None))})

    # ---------------- 主解析
    def feed(self, line):
        m = RE_TS.match(line)
        if not m:
            return
        ts = m.group(1)
        self.last_ts = ts
        body = line[m.end():]
        if any(n in body for n in NOISE):
            return

        dm = RE_DEATH.search(body)
        if dm:
            self._on_death(dm.group(1), dm.group(2).strip(),
                           (dm.group(3) or "").strip(), ts)
            return

        rm = RE_RERANK.search(body)
        if rm:
            guid, cls = rm.group(1), rm.group(2)
            if self._rank_ts != ts:          # 新的一次场面刷新
                self._rank_ts = ts
                self.snapshot = {"hero": {}, "enemy": {}, "corpse": {}}
            try:
                pos = int(rm.group(4))
            except Exception:
                pos = 0
            cell = {"cls": cls, "pos": pos, "rank": rm.group(3)}
            if self.roster.is_hero(guid, cls):
                info = (self.roster.heroes.get(guid)
                        or getattr(self.roster, "by_class", {}).get(cls))
                # 已经阵亡的人不该再出现在站位里。有的 mod / 读档会让他的槽位
                # 继续被刷新，如果照单全收，就会出现"人已经埋了还每回合写着"。
                if str(guid) in getattr(self, "dead_guids", set()):
                    return
                if info and info.get("dead"):
                    return
                if info:
                    self.heroes_in_raid[(guid, cls)] = info
                self.snapshot["hero"][guid] = cell
                if self._sync_on and (guid, cls) not in self._sync_guids:
                    self._sync_guids.append((guid, cls))
            else:
                bucket = "corpse" if is_corpse(cls) else "enemy"
                self.snapshot[bucket][guid] = cell
                if self.battle is not None:
                    self.battle["seen_classes"].add(cls)
                    self.battle["fallback_enemies"].add(self.loc.monster(cls))
                    if bucket == "enemy":
                        self.battle["enemy_classes"].add(cls)
            return

        sm = RE_STATE.search(body)
        if sm:
            self._on_state(sm.group(1), ts)
            return

        am = RE_ACTOR.search(body)
        if am and self.mode == "combat":
            self.actor = am.group(1).strip()
            self.loc.observed.add(self.actor)
            self._raw_seen.add(self.actor)
            return

        cm = RE_CHANCE.search(body)
        if cm:
            self.pending_chance = float(cm.group(1))
            return

        rl = RE_ROLL.search(body)
        if rl and self.pending_chance is not None and self.action is not None:
            roll = float(rl.group(1))
            self.action["rolls"].append({"chance": round(self.pending_chance, 2),
                                         "roll": round(roll, 2),
                                         "hit": roll < self.pending_chance})
            self.pending_chance = None
            return

        km = RE_CRIT.search(body)
        if km:
            who = (km.group(1) or "").strip()
            # 这条暴击不一定属于"当前正在结算的那次出手"：反击、持续伤害、
            # 多段技能都会让 'X landed a crit' 落在别人的 action 后面。
            # 先在本回合已记录的出手里按名字找回它自己的那一条。
            target = self.action
            if who and self.round is not None:
                for prev in reversed(self.round.get("actions") or []):
                    if prev.get("actor") == who:
                        target = prev
                        break
            if target is not None:
                target["crit"] = int(target.get("crit") or 0) + 1
                target["by_name"] = who
            return

        tm = RE_TRAIT.search(body)
        if tm:
            self._on_trait(tm.group(1).strip(), tm.group(2).strip())
            return

        nm = RE_NARR.search(body)
        if nm:
            self._on_narration(nm.group(1), ts, nm.group(2) or "")
            return

        lm = RE_LOOT.search(body)
        if lm:
            iid = lm.group(2)
            name = self.loc.item(iid)
            if self.area is not None:
                self.area["loot"].append({"id": iid, "name": name,
                                          "desc": self.loc.item_desc(iid)})
            raid = self.ensure_raid()
            raid.setdefault("loot", []).append(name)
            self.save_raid()
            return

        am2 = RE_AREA.search(body)
        if am2:
            # 刚从镇上踏进地牢：quest_start 那行经常没有（这局 5 小时只打了 1 次），
            # 用"在镇上 + 第一次出现房间/走廊"来补一张「出发」。
            if self._at_town and self.raid is None:
                self._begin_run(ts)
            # 换区域时还挂着一场战斗：说明上一场结束得没有 victory 行（撤退之类），
            # 先把它强制收掉，否则这一拍永远出不来。
            if self.mode == "combat":
                self.close_round(force=True)
                self.battle = None
            if self.mode == "camp":
                self.close_camp(ts)
            if self.mode == "explore":
                self.close_area()
            self.mode = "explore"
            aid = am2.group(1)
            try:
                entry_tile = int(am2.group(2))
            except Exception:
                entry_tile = 0
            self.area = {"id": aid, "kind": "room" if aid.startswith("roo") else "corridor",
                         "enter": ts, "steps": 0, "loot": [], "events": [],
                         "entry_tile": entry_tile}
            if self.curio_watch is not None:
                self.curio_watch.set_area(aid, entry_tile)
            return

        tm = RE_TILE.search(body)
        if tm and self.area is not None:
            self.area["steps"] += 1
            return

        rw = RE_QUEST_REWARD.search(body)
        if rw and self.area is not None:
            self.area["events"].append("战利品：" + self.loc.item(rw.group(2)))

    def _on_state(self, st, ts):
        self._battle_wall = time.time()      # 战斗还在动的证据（超时兜底用）
        if st == "bs_start_round":
            if self.mode == "camp":
                self.close_camp(ts)
            if self.mode != "combat":
                self.mode = "combat"
                self.close_area()
                self.event_count += 1
                self.loc.forget_unnamed()   # 新的一场：未具名敌人重新数
                self.battle = {"id": self.event_count, "round_no": 0,
                               "rounds": deque(maxlen=64), "enemies": set(),
                               "fallback_enemies": set(), "enemy_classes": set(),
                               "seen_classes": set()}
            else:
                self.close_round()
            if not self.battle["rounds"]:
                # 新的一场：上一场留在快照里的站位不能拿来当这一场的
                self.snapshot = {"hero": {}, "enemy": {}, "corpse": {}}
                self._begin_party_sync()
            self.battle["round_no"] += 1
            self.actor = None
            self.round = {"no": self.battle["round_no"], "t": ts,
                          "actions": [], "slain": []}
            return

        if st in ("bs_turn_do_skill", "bs_turn_wait_to_do_skill") and self.mode == "combat":
            if self.action is None and self.actor:
                name, side, cls = self.actor_label(self.actor)
                # 只有明确是敌方才进敌人名单。unknown 多半是本地化缺失的 mod 英雄
                # （战斗日志里用职业名"神子"，名册里却是"兰博库尔"，guid 也不同），
                # 以前一并塞进 enemies，卡里就多了个"敌人：神子"。
                if side == "enemy" and self.battle is not None:
                    self.battle["enemies"].add(name)
                elif side == "unknown":
                    key = (self.actor, cls)
                    if key not in self._unknown_seen:
                        self._unknown_seen.add(key)
                        print("[阵营] 认不出「%s」，这一拍的出手先不写进卡"
                              % self.actor)
                self.action = {"actor": name, "side": side, "cls": cls, "at": ts,
                               "round": self.battle["round_no"] if self.battle else 0,
                               "rolls": [], "crit": False, "kill": 0, "heal": 0}
            return

        if st == "bs_after_turn_action_result" and self.action is not None:
            if self.round is not None:
                self.round["actions"].append(self.action)
            self.action = None
            self.actor = None

    def _on_trait(self, name, tid, ts=""):
        """`X: I have aquired the trait: xxx` —— 唯一"带名字"的崩溃/美德来源。"""
        low = (tid or "").lower()
        try:
            if "afflict" in low:
                detail = self.loc.affliction(tid) or ""
                self.add_effect(name, "精神崩溃", detail)
            elif "virtue" in low:
                detail = self.loc.virtue(tid) or ""
                self.add_effect(name, "显现美德", detail)
        except Exception:
            pass

    def _begin_run(self, ts, audio=""):
        """「出发」的完整初始化 + 出卡。

        两个入口共用：游戏打 `quest_start` 的时候；以及**没打** quest_start 时
        由"刚从镇上踏进地牢"（第一次出现房间/走廊）推断出来的出发。
        这局实测 5 小时里 quest_start 只出现 1 次，靠它一条路会整趟没有开场。
        """
        self.close_area()
        self.close_round(force=True)       # 上一场没收尾的，先补一张
        self.battle, self.actor, self.action = None, None, None
        self.snapshot = {"hero": {}, "enemy": {}, "corpse": {}}
        self.mode = "explore"
        self.heroes_in_raid = {}
        self.raid = None
        self.death_log = []
        self.dead_guids = set()
        self._pending_return = None
        self.pending_effects = []
        self._seen_effects = set()
        self._curio_done = set()
        self._at_town = False
        # 新的一趟：上一趟留在 raid_state.json 里的战利品 / 队伍不能带过来
        if self.state_path and os.path.exists(self.state_path):
            try:
                os.remove(self.state_path)
            except Exception:
                pass
        self.ensure_raid(ts)
        # 语音里直接带地牢和任务类型：进副本这一刻就知道"荒野 · 清剿"
        q = self._quest_from_audio(audio)
        if q.get("dungeon_id") or q.get("quest_id"):
            self._apply_quest(q.get("dungeon_id", ""), q.get("quest_id", ""))
        # 队伍来源按可靠度排：
        #   1. persist.raid.json（进副本那一刻游戏就写好了，就是这一趟的四个人）
        #   2. 战役日志里"地牢 + 任务都对得上"的出发记录
        #   3. 都没有就先空着，等第一场战斗的 RERANK 全场刷新来定
        # 以前是先读战役记录、而且不校验任务；出发记录还没写的时候拿到的是
        # **上一趟**的队员，于是档案里混进上一局的人（连死掉的都在）。
        self._quest_start_ts = time.time()
        if self.seed_fn:
            try:
                self.seed_fn()
            except Exception:
                pass
        if not self.heroes_in_raid and getattr(self, "campaign", None) is not None:
            try:
                cur = self.campaign.current_quest(q.get("dungeon_id", ""),
                                                  q.get("quest_id", "")) or {}
            except Exception:
                cur = {}
            self.seed_party_by_names(cur.get("party") or [])
        self._trim_party()
        self.prime_effects()          # 出发时身上就有的状态不算"刚发生"
        self.emit({"kind": "depart", "t": ts, "party": self.party_names(),
                   "enemies": [], "ctx": self.party_context(),
                   "raid_live": raid_notes(getattr(self, "raid_live", None), self.loc,
                                           getattr(self.roster, "heroes", None))})

    def _on_narration(self, entry, ts, audio=""):
        cn = NARR_CN.get(entry, entry)

        if entry == "quest_start":
            self._begin_run(ts, audio)
            return

        if entry == "town_visit_start":
            # 注意 town_visit_start 不只是"打完回来"：进城镇界面、从建筑里出来
            # 也可能触发。所以只在镇上真有新事情（归来记录 / 升级 / 治疗…）
            # 或者这是刚结算回来（_pending_return）时才出一拍，否则会连着刷好几张空卡。
            #
            # 但如果刚才还在副本里，那这次就是"回城"：游戏只在部分情况下打
            # quest_end（这局 5 小时只打了 1 次），所以在这里兜底补一张结算，
            # 而且必须排回城卡**前面**——顺序不能倒。
            if self.raid is not None or self.mode in ("combat", "explore", "camp"):
                self.close_camp(ts, inline=True)   # 扎营并进结算卡，不单独迟到一张
                self.close_area()
                self.close_round(force=True)
                self.battle, self.mode = None, "idle"
                try:
                    self.roster.reload()
                except Exception:
                    pass
                if self.raid is not None:
                    print("[结算] 没收到 quest_end，按回城兜底补一张任务结束")
                    try:
                        sc_set = self._settlement(ts, reason="return")
                        sc_set["camp_inline"] = self._camp_inline
                        self._camp_inline = None
                        self.emit(sc_set)
                    except Exception:
                        traceback.print_exc()
                    self.raid = None
                    if self.state_path and os.path.exists(self.state_path):
                        try:
                            os.remove(self.state_path)   # 这一趟结束，别再被下一趟接着用
                        except Exception:
                            pass
            self._at_town = True
            items = self.town_log_items()
            if items:
                self.emit({"kind": "town", "t": ts, "items": items,
                           "ctx": self.party_context()})
            return

        if entry.startswith("quest_end"):
            self.close_camp(ts, inline=True)
            self.close_area()
            self.close_round(force=True)     # 最后一战必须落地，不能吞
            self.battle, self.mode = None, "idle"
            self.roster.reload()
            q = self._quest_from_audio(audio)
            ok = entry == "quest_end_completed" or bool(q.get("success"))
            self._apply_quest(q.get("dungeon_id", ""), q.get("quest_id", ""), ok)
            sc_set = self._settlement(ts, success=ok, entry=entry)
            sc_set["camp_inline"] = self._camp_inline
            self._camp_inline = None
            self.emit(sc_set)
            if self.state_path and os.path.exists(self.state_path):
                try:
                    os.remove(self.state_path)
                except Exception:
                    pass
            self.raid = None
            return

        if entry == "camp":
            # 扎营只可能在非战斗状态：先把还挂着的最后一战落地，
            # 否则这一拍会一直攒到回城，和结算、城镇一起冒出来。
            if self.battle is not None:
                self.close_round(force=True)
                self.battle = None
                self.mode = "explore"
            self.close_area()
            self.refresh()                 # 先读一次存档，作为"扎营前"
            self.camp = {"start": ts, "party": self.party_context(),
                         "before": self.hero_metrics(), "end": None}
            self.mode = "camp"
            return

        if entry == "victory":
            # 战斗结束：不管此刻 mode 是什么，只要手里还挂着一场战斗就把它收掉。
            # 以前这里有个 `and self.mode == "combat"` 的条件，mode 一旦被别的行
            # 改掉（比如提前出现区域切换），这场战斗的最后一拍就永远出不来了。
            self._finish_party_sync()
            self.close_round(force=True)     # 奇数回合打赢也不能吞
            self.battle = None
            if self.mode == "combat":
                self.mode = "explore"
            return

        if entry in ("deaths_door", "afflicted", "virtue"):
            # 这三行日志不带名字。刷一次名册（hp=0 / affliction / virtue）再认领，
            # 这样"谁濒死了"当场就能写出来，而不是等 20 秒后的例行解码。
            self.refresh()
            self.scan_effects()
            self.ensure_raid().setdefault("events", []).append(NARR_CN.get(entry, entry))
            self.save_raid()

        if entry == "battle_retreat_fail":
            self.add_effect("", "撤退失败，这一回合没能脱身")
            self.ensure_raid().setdefault("events", []).append(cn)
            self.save_raid()

        if self.action is not None:
            if entry == "kill_monster":
                self.action["kill"] += 1
            elif entry == "heal":
                self.action["heal"] += 1

        if (self.area is not None and self.mode == "explore"
                and entry in ("trap", "torchlight_out", "torchlight_full", "camp",
                              "battle_retreat_fail", "enter_building", "loot",
                              "obstacle", "hunger_starve", "inventory_full")):
            self.area["events"].append(cn)


    # ---------------- 城镇日志（小队外出期间镇上的事）
    @staticmethod
    def _clean_id(v):
        return v[3:] if isinstance(v, str) and v.startswith("###") else v

    def building_name(self, bid):
        bid = self._clean_id(bid)
        return (self.loc.rev_lookup(bid, "str_controls_town_", "_context")
                or self.loc.rev_lookup(bid, "town_activity_name_")
                or _txt(bid))

    def town_log_items(self):
        d = {}
        camp = getattr(self, "campaign", None)
        if camp is not None:
            camp.refresh()
            d = camp.data or {}
        if not d and self.town_log_fn:
            try:
                d = self.town_log_fn() or {}
            except Exception:
                d = {}
        chapters = (d.get("base_root") or {}).get("chapters") or {}
        rev = ["%s复活了" % n for n in self._take_revived()]
        if not chapters:
            return rev
        last = getattr(self, "_town_chapter", None)
        if not last or last not in chapters:
            try:
                last = max(chapters, key=lambda x: int(x))
            except Exception:
                last = list(chapters)[-1]
        self._town_chapter = last
        items = []
        pending = getattr(self, "_pending_return", None)
        got_return = False

        # 先写「谁回来了」——这一周结束的那趟
        for k, v in chapters[last].items():
            if isinstance(v, dict) and "success" in v and v.get("start") is False:
                # 有"刚打完的那趟"时，只认对得上的记录：地牢/任务一致、人也有重合。
                # 对不上就跳过——宁可这一句自己写，也不能把上周的归来文案搬过来。
                if pending is not None:
                    same_q = ((not pending.get("dungeon_id")
                               or self._clean_id(v.get("dungeon_type")) == pending["dungeon_id"])
                              and (not pending.get("quest_id")
                                   or self._clean_id(v.get("quest")) == pending["quest_id"]))
                    got = set(h.get("name") for h in (v.get("heroes") or {}).values()
                              if h.get("name"))
                    ours = set(pending.get("names") or [])
                    if not same_q or (ours and got and not (ours & got)):
                        continue
                got_return = True
                names = [h.get("name") for h in (v.get("heroes") or {}).values()
                         if h.get("name")]
                dead = [h.get("name") for h in (v.get("heroes") or {}).values()
                        if h.get("died")]
                if names:
                    if dead:
                        # 游戏自带那句「归来」文案会把四个人名字都填进去，
                        # 死了的那个也会写成"满载而归"。有人没回来时改用手写的：
                        alive = [n for n in names if n not in dead]
                        line = "%s 回到了镇上；%s 阵亡" % (
                            "、".join(alive) or "队伍", "、".join(dead))
                        if v.get("success") is False:
                            line += "（这一趟没办成）"
                    else:
                        # 没有人缺员时才用游戏自带的「归来」文案
                        line = self.quest_return_line(v)
                        if not line:
                            line = "%s 回来了" % "、".join(names)
                            if v.get("success") is False:
                                line += "，但这一趟没办成"
                    items.append(line)
        if pending is not None and not got_return:
            # 存档里还没写这一趟的结果（通常就是这种情况）：用日志与名册自己写
            alive = [n for n in (pending.get("names") or [])
                     if n not in (pending.get("deaths") or [])]
            dead = list(pending.get("deaths") or [])
            if dead:
                line = "%s 回到了镇上；%s 阵亡" % (
                    "、".join(alive) or "队伍", "、".join(dead))
            else:
                line = "%s 回来了" % ("、".join(alive) or "队伍")
            if pending.get("success") is False:
                line += "（这一趟没办成）"
            items.append(line)
        # 用过就作废：下一次回城是另一趟的事，不能把这一句一直重播下去
        if pending is not None:
            self._pending_return = None
        for _, v in chapters[last].items():
            if not isinstance(v, dict):
                continue
            r = v.get("rtti")
            if r == -579125384:                       # 升级
                items.append("%s 升到 %s 级" % (v.get("name"),
                                                v.get("level")))
            elif r in (-317933210, 1498671634):       # 建筑活动：治好怪癖（疗养院）
                act = self._clean_id(v.get("activity_id")) or ""
                bld = self.building_name(v.get("building_id"))
                hero = v.get("hero_name")
                qid = v.get("quirk_name")
                qid = qid if qid and qid not in ("none", "###none") else ""
                if qid:
                    kind = "疾病" if qid in self.diseases else "怪癖"
                    items.append("%s：%s 治好了%s「%s」"
                                 % (bld, hero, kind, self.loc.quirk(qid)))
                else:
                    room = self.loc.rev_lookup(act, "town_activity_name_") if act else ""
                    items.append("%s：%s 在%s待了一周"
                                 % (bld, hero, room or "那里"))
            elif r == 1935900108:                     # 建筑活动：治好一组疾病
                bld = self.building_name(v.get("building_id"))
                names = [self.loc.quirk(q) or q
                         for q in (v.get("quirk_group") or [])]
                if names:
                    items.append("%s：%s 治好了疾病「%s」"
                                 % (bld, v.get("hero_name"), "」「".join(names)))
            elif r in (-1303376741, 372843624):       # 建筑活动：纾解压力（修道院/酒馆）
                bld = self.building_name(v.get("building_id"))
                act = self._clean_id(v.get("activity_id")) or ""
                room = self.loc.rev_lookup(act, "town_activity_name_") if act else ""
                seg = "%s：%s 在%s待了一周" % (bld, v.get("hero_name"), room or "那里")
                # stress 是存进 int 的 IEEE 浮点（大端），不是压力值本身
                bits = v.get("stress")
                if isinstance(bits, int):
                    try:
                        seg += "，压力降到 %d" % round(struct.unpack(
                            ">f", struct.pack(">I", bits & 0xFFFFFFFF))[0])
                    except Exception:
                        pass
                aid = str(v.get("affliction_id") or "")
                aff = self.loc.affliction(aid) if aid else ""
                if aff and aff != aid:      # mod 的崩溃没有词条，别把裸 id 打给模型
                    seg += "，走出了「%s」" % aff
                items.append(seg)
            elif r == -1613597978:                    # 建筑活动：换来一个新特性
                bld = self.building_name(v.get("building_id"))
                act = self._clean_id(v.get("activity_id")) or ""
                room = self.loc.rev_lookup(act, "town_activity_name_") if act else ""
                qid = v.get("quirk_name")
                seg = "%s：%s 在%s待了一周" % (bld, v.get("hero_name"), room or "那里")
                if qid and qid not in ("none", "###none"):
                    seg += "，状态好了不少（获得特性「%s」）" % (self.loc.quirk(qid) or qid)
                items.append(seg)
            elif r == -37270005:                      # 建筑升级（trees 里是升了哪几项）
                bld = self.building_name(v.get("id"))
                trees = v.get("trees") or {}
                if not trees:
                    # unlocked=True、没有树：这是建筑刚开放，不是升级
                    items.append("%s 开放了" % bld if v.get("unlocked")
                                 else "%s 在扩建中" % bld)
                else:
                    parts = []
                    for t in trees.values():
                        tr = str(t.get("tree") or "").replace("###", "").split(".")[-1]
                        parts.append("%s→%s级" % (tr, t.get("level") or "?"))
                    items.append("%s 完成了升级（%s）" % (bld, "、".join(parts)))
            elif r == 1114009654:                     # 地牢解锁
                dn = self.loc.pick("dungeon_name_" + str(self._clean_id(v.get("dungeon_id"))))
                if dn:
                    items.append("%s 深处又通了一段（等级 %s）" % (dn, v.get("level")))
            elif r == 844919810:                      # 城镇事件（结算里也会有，这里再保一份）
                eid = self._clean_id(v.get("town_event_result_id"))
                title = self.loc.town_event_title(eid) if eid else ""
                if title:
                    # 只有标题模型不知道发生了什么；把介绍也带上
                    line = "镇上传开一件事：%s" % title
                    desc = (self.loc.town_event_desc(eid) or "").strip()
                    if desc:
                        desc = re.sub(r"\s+", " ", desc)[:150]
                        line += "——" + desc
                    items.append(line)
        # 去重保序
        out = []
        for it in items:
            if it and it not in out:
                out.append(it)
        # 复活只是这一周镇上的事之一：接在所有镇上事件的后面。
        # 上限 12 是按"疗养院一种活动"的年代定的，现在修道院/酒馆/升级都进来了，
        # 15 条记录的周能出 14 行——太短会把修道院又截没了。
        if rev:
            out = [x for x in out if x not in rev][:max(0, 20 - len(rev))] + rev
            return out
        return out[:20]

    def _take_revived(self):
        """取走待播报的复活名单（一次性，取完就清空）。"""
        out = [n for n in (getattr(self, "_revived", None) or []) if n]
        self._revived = []
        return out

    def _settlement(self, ts, success=None, reason="quest_end", entry="",
                    retreated=False):
        self.reconcile_dead(notify=True)   # 死了又复活的，不算"没回来"
        raid = self.ensure_raid(ts)
        base = raid.get("baseline", {})
        party = set(raid.get("party_guids") or [])
        if not party:
            party = {g for (g, c) in self.heroes_in_raid}
        # 这一趟的身份（地牢 / 任务）来自出发语音，或存档里 start=True 那条。
        # 千万别用 latest_quest()：那是"上一趟打完了什么"，拿它当这一趟就会
        # 把上周的难度和阵亡名单安到这一趟头上。
        q = dict(raid.get("quest") or {})
        did, qid = q.get("dungeon_id", ""), q.get("quest_id", "")
        names_now = [p["name"] for p in self.party_context()]
        camp = {}
        if getattr(self, "campaign", None) is not None:
            try:
                camp = self.campaign.finished_record(did, qid, names_now) or {}
            except Exception:
                camp = {}
        meta = Campaign._meta(self.loc, camp) if camp else {}
        for k, v in q.items():
            if v and not meta.get(k):
                meta[k] = v
        if success is None:
            success = camp.get("success") if camp else q.get("success")
        # 兜底结算时经常不知道成败（没有 quest_end 那行）：那就只写"任务结束"
        known = success is not None
        if success is None:
            success = True
        gained, diseases, lost, deaths = [], [], [], []
        for g, h in self.roster.heroes.items():
            b = base.get(g)
            if not b:
                continue
            if party and g not in party:
                continue
            new_q = set(h["quirks"]) - set(b.get("quirks") or [])
            for q in new_q:
                item = {"hero": h["name"], "quirk": self.loc.quirk(q)}
                (diseases if q in self.diseases else gained).append(item)
            for q in set(b.get("quirks") or []) - set(h["quirks"]):
                lost.append({"hero": h["name"], "quirk": self.loc.quirk(q)})
            # 阵亡判定：出发时活着、现在 roster.status=3；或实时出现的血量 -1。
            # 以前只看 hp<0，而回城后死者血量会被重置成 1.0 —— 既会漏掉真死的，
            # 也会把"上一趟就死了"的人算到这一趟头上。
            was_dead = bool(b.get("dead"))
            now_dead = bool(h.get("dead"))
            hp = h.get("hp")
            if not was_dead and (now_dead or (hp is not None and hp < 0)):
                deaths.append(h["name"])
        loot = raid.get("loot") or []
        agg = {}
        for it in loot:
            agg[it] = agg.get(it, 0) + 1
        def cap(seq, n):
            return {"items": seq[:n], "more": max(0, len(seq) - n)}

        # 死亡名单三路合并，任何一路认得出来就不漏：
        # ① 本次运行里日志抓到的（实时） ② 名册 status=3 / 血量 -1 ③ 配得上的战役记录 died=true
        party_names_now = ([self.roster.heroes[g]["name"] for g in sorted(party)
                            if g in self.roster.heroes] or names_now)
        for d in (getattr(self, "death_log", []) or []):
            if d.get("name") and d["name"] not in deaths:
                deaths.append(d["name"])
        # 墓地里的人就是死了：本趟队伍里 roster.status=3 的一个不落都写进来。
        # 不依赖日志有没有抓到那一行 —— 有的死发生在工具没跟到的时刻。
        for g in sorted(party):
            h = self.roster.heroes.get(str(g))
            if h and h.get("status") == 3:
                nm = h.get("name")
                if nm and nm not in deaths:
                    deaths.append(nm)
        # 队伍集合会被"阵亡即摘除"缩水（死了的人不在 party 里了），
        # 所以再用出发时的名册兜一遍：出发时还活着、现在 status=3，
        # 就是这一趟死的。两段都跑，靠 names 去重。
        for g, b in (base or {}).items():
            if b.get("dead"):
                continue                  # 出发时就已经在墓地，跟这趟无关
            h = self.roster.heroes.get(str(g))
            if h and h.get("status") == 3:
                nm = h.get("name")
                if nm and nm not in deaths:
                    deaths.append(nm)
        # 记录里的 died 只在"整支队伍完全一致"时采信：上周同一地牢同一任务、
        # 人员还高度重合的话，那条记录会把上周的死算到这一趟头上。
        rec_party = set(meta.get("party") or [])
        if camp and rec_party and rec_party == set(party_names_now):
            for n in (camp.get("deaths") or []):
                if n and n not in deaths:
                    deaths.append(n)
        # 队里本来有人、回城时名册里已经没了（被移走/埋葬）
        for (g, c) in list(self.heroes_in_raid):
            if str(g) not in self.roster.heroes:
                nm = (self.heroes_in_raid.get((g, c)) or {}).get("name")
                if nm and nm not in deaths:
                    deaths.append(nm)
        # 结果记录是**下周**才写进存档的，所以这里通常还没有：别猜，等它有了再说。
        # 城镇那一章不在这里钉死——结果会落在新的一章里，回城时再取最新的。
        self._town_chapter = None
        party_all = party_names_now
        self._pending_return = {"dungeon_id": did, "quest_id": qid,
                                "names": party_all, "deaths": list(deaths),
                                "success": bool(success)}

        # 任务结果：结局用显式枚举判（_outcome_of），不再把"不知道"当成"完成"。
        # 队伍人数优先用出发时登记的 party_guids（不会因有人死而被摘除）。
        party_size = len(party) if party else len(party_all)
        outcome = _outcome_of(entry=entry, deaths=deaths, party_size=party_size,
                              success=(success if known else None),
                              retreated=retreated)
        if outcome == "retreated":
            result = ("已撤回，无人阵亡" if not deaths
                      else "已撤回，%s 阵亡" % "、".join(deaths))
        elif outcome == "wiped":
            result = "全队无人生还"
        elif outcome == "completed":
            result = ("任务完成，无人阵亡" if not deaths
                      else "任务完成，%s 阵亡" % "、".join(deaths))
        elif outcome == "not_completed":
            result = ("任务未完成，无人阵亡" if not deaths
                      else "任务未完成，%s 阵亡" % "、".join(deaths))
        else:
            result = ("任务结束，无人阵亡" if not deaths
                      else "任务结束，%s 阵亡" % "、".join(deaths))
        return {"kind": "settlement", "t": ts, "party": self.party_context(),
                "camp_inline": getattr(self, "_camp_inline", None),
                "party_names": (party_names_now or (meta.get("party") or [])),
                "quest": meta, "success": bool(success), "result": result,
                "outcome": outcome,
                "quirks_gained": cap(gained, 8), "diseases": cap(diseases, 5),
                "quirks_lost": cap(lost, 5),
                "deaths": deaths[:6],
                "loot": ["%s×%d" % (k, v) for k, v in sorted(agg.items(), key=lambda x: -x[1])],
                "events": raid.get("events") or [],
                "campaign": camp,
                "town_event": self.town_event_info(),
                "partial": bool(raid.get("resumed")),
                "ctx": self.party_context()}

    def town_event_info(self):
        # 优先取战役日志里「这一周」的事件，和城镇日志同源，不会错位
        try:
            camp = getattr(self, "campaign", None)
            if camp is not None:
                te = camp.town_event(getattr(self, "_town_chapter", None))
                if te.get("title"):
                    return te
        except Exception:
            pass
        if not self.town_event_fn:
            return {}
        try:
            d = self.town_event_fn() or {}
            eid = ((d.get("base_root") or {}).get("current_result_event_id") or "")
            eid = eid[3:] if isinstance(eid, str) and eid.startswith("###") else eid
            if eid in (None, ""):
                return {}
            return {"id": _txt(eid),
                    "title": self.loc.town_event_title(eid) or "",
                    "desc": self.loc.town_event_desc(eid) or ""}
        except Exception:
            return {}

    def campaign_info(self):
        """从解码后的 campaign_log 里取这一趟的战果（第一个结算界面）。"""
        if not getattr(self, "campaign", None):
            return {}
        try:
            self.campaign.refresh(force=True)     # 结算这一下必须是最新存档
        except Exception:
            pass
        rec = self.campaign.latest_quest()
        return rec or {}



