# -*- coding: utf-8 -*-
"""本地化：内部 id → 玩家看到的文字。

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

# ------------------------------------------------------------------ 本地化
class Loc:
    """内部 id → 玩家看到的文字。"""

    def __init__(self, path):
        self.zh = {}
        if path and os.path.exists(path):
            self.zh = json.load(open(path, encoding="utf-8"))
        # .loc2（新版本地化）：只存 32 位哈希，没有键名。mod 自己加的键
        # （比如 mod 英雄的职业名）往往只在这里有，所以按哈希兜底。
        self.hz, self.he = {}, {}
        self._cache = {}
        self.observed = set()      # 本局日志里真实出现过的显示名
        self.unnamed = set()       # 本场战斗里没有中文名的敌人 id（一种 / 多种之分）
        self._unnamed_logged = set()
        self.trinkets = {}
        self.heroes_kb = {}        # 职业 id → 名称 + 公会/铁匠铺/营地介绍
        self.monsters_kb = {}      # 敌人 id → 名称 + 招式
        if path:
            base = os.path.dirname(path)
            lp = os.path.join(base, "loc2.json")
            if os.path.exists(lp):
                try:
                    d = json.load(open(lp, encoding="utf-8"))
                    self.hz = {int(k, 16): v
                               for k, v in (d.get("zh") or {}).items() if v}
                    self.he = {int(k, 16): v
                               for k, v in (d.get("en") or {}).items() if v}
                except Exception:
                    self.hz, self.he = {}, {}
            tp = os.path.join(base, "trinkets.json")
            if os.path.exists(tp):
                try:
                    self.trinkets = json.load(open(tp, encoding="utf-8"))
                except Exception:
                    self.trinkets = {}
            for fn, attr in (("heroes.json", "heroes_kb"),
                             ("monsters.json", "monsters_kb")):
                fp = os.path.join(base, fn)
                if os.path.exists(fp):
                    try:
                        setattr(self, attr,
                                json.load(open(fp, encoding="utf-8")) or {})
                    except Exception:
                        setattr(self, attr, {})
        self.ov = {}
        # 饰品的玩家手写条目（knowledge_overrides.json 的 trinkets:<id>）：
        # title → 界面显示名，body → 装备介绍。由 dd_scribe 启动时装进来；
        # 没写过的饰品照旧走 trinkets.json 的自动效果还原
        self.trinket_title = {}
        self.trinket_doc = {}
        # 怪癖/疾病的玩家手写条目同源（knowledge_overrides.json 的 quirks:<id>
        # 与 diseases:<id>）：title → 显示名，body → 说明。由 dd_scribe 启动时装入
        self.quirk_title = {}
        self.quirk_doc = {}
        ovp = os.path.join(os.path.dirname(path), "overrides.json") if path else ""
        if ovp and os.path.exists(ovp):
            try:
                self.ov = {k: v for k, v in json.load(open(ovp, encoding="utf-8")).items()
                           if isinstance(v, (dict, str))}
            except Exception:
                self.ov = {}

    def by_hash(self, key):
        """.loc2 兜底：键名在 xml 里没有、但 .loc2 里有这个哈希时仍能取到译文。"""
        if not self.hz or not key:
            return None
        h = loc2.hash_key(key)
        v = self.hz.get(h)
        if v is None:
            v = self.he.get(h)
        return v or None

    def candidates(self, key):
        v = self.zh.get(key)
        if not v:
            v = self.by_hash(key)
            return [v] if v else []
        return list(v) if isinstance(v, list) else [v]

    def pick(self, key, prefer=None):
        """同名多版本时：优先取日志里出现过的那个，否则取最后加载的。"""
        cs = self.candidates(key)
        if not cs:
            return None
        pool = prefer if prefer is not None else self.observed
        for c in cs:
            if c in pool:
                return clean_markup(c)
        return clean_markup(cs[-1])

    def ov_name(self, *ids):
        for i in ids:
            if not i:
                continue
            v = self.ov.get(i)
            if isinstance(v, str):
                return v
            if isinstance(v, dict) and v.get("name"):
                return v["name"]
        return None

    def ov_desc(self, *ids):
        for i in ids:
            v = self.ov.get(i)
            if isinstance(v, dict) and v.get("desc"):
                return v["desc"]
        return None

    def get(self, key, default=None):
        if key in self._cache:
            return self._cache[key]
        v = self.zh.get(key) or self.by_hash(key)
        v = clean_markup(fix_mojibake(first(v))) if v else None
        self._cache[key] = v if v is not None else default
        return self._cache[key]

    def hero_class(self, cls):
        return (self.pick("hero_class_name_" + cls)
                or fix_mojibake(first(self.zh.get(cls))) or cls)

    def class_intro(self, cls, kind=""):
        """这个职业在界面上的那段介绍。

        kind == "camp" 时用营地那段（营火边的行为），其余用公会那段（战斗定位）。
        铁匠铺那段讲武器护甲，只在公会缺失时兜底。
        """
        e = self.heroes_kb.get(cls or "")
        if not isinstance(e, dict):
            return ""
        if kind == "camp" and e.get("camping"):
            return clean_markup(e["camping"])
        return clean_markup(e.get("guild") or e.get("camping")
                            or e.get("blacksmith") or "")

    def monster_skills(self, cls):
        """这个敌人的出手手段（技能名）。"""
        if not cls:
            return []
        e = self.monsters_kb.get(cls)
        if not isinstance(e, dict):
            e = self.monsters_kb.get(re.sub(r"_[A-Za-z]$", "", cls)) or {}
        out = []
        for sk in (e.get("skills") or []):
            nm = sk.get("name") if isinstance(sk, dict) else ""
            if nm and nm not in out:
                out.append(nm)
        return out

    def monster_skills_by_name(self, name):
        """按显示名找招式：日志里的 id 与库里的 id 对不上时兜底。"""
        if not name:
            return []
        if not getattr(self, "_mob_by_name", None):
            idx = {}
            for _mid, e in (self.monsters_kb or {}).items():
                nm = (e or {}).get("name")
                if nm and nm not in idx:
                    idx[nm] = e
            self._mob_by_name = idx
        e = self._mob_by_name.get(name) or {}
        out = []
        for sk in (e.get("skills") or []):
            nm = sk.get("name") if isinstance(sk, dict) else ""
            if nm and nm not in out:
                out.append(nm)
        return out

    def forget_unnamed(self):
        """新的一场战斗：未具名敌人重新数「一种 / 多种」。"""
        self.unnamed = set()
        self._unnamed_logged = set()

    def _unnamed_name(self, cls):
        """mod 没给这个单位中文名时的占位显示名。

        不编号（"未具名敌人 1/2"读起来像名字）；原始 id 打进日志便于排查，
        卡和 debug.jsonl 里只出现占位名。
        """
        if cls:
            self.unnamed.add(cls)
        name = UNNAMED_ENEMY_ONE if len(self.unnamed) <= 1 else UNNAMED_ENEMY_MANY
        if cls and cls not in self._unnamed_logged:
            self._unnamed_logged.add(cls)
            print("[本地化] 敌人 %s 没有中文名，卡里用「%s」" % (cls, name))
        return name

    def monster(self, cls):
        """怪物类 id → 界面显示名。优先精确匹配，再退到去掉 _A/_B/_C 后缀。

        出口只放行中文名：解析结果是裸 id、或英文原名（mod 没汉化是常态，
        不是故障），一律退化到占位名，不给模型看代码。
        """
        for k in (cls, re.sub(r"_[A-Z]$", "", cls)):
            v = self.pick("str_monstername_" + k)
            if v and has_cjk(v):
                return v
        v = self.pick("hero_class_name_" + cls)
        if v and has_cjk(v):
            return v
        return self._unnamed_name(cls)

    def affliction(self, aid):
        return (self.pick("str_affliction_name_" + aid) or aid) if aid else ""

    def virtue(self, vid):
        """美德 id → 中文。查不到就返回空，不要拿 id 冒充名字。"""
        return (self.pick("str_virtued_" + vid) or "") if vid else ""

    def affliction_desc(self, aid):
        return self.pick("str_affliction_description_" + aid) or ""

    def quirk(self, qid):
        return (self.quirk_title.get(qid) or self.ov_name(qid)
                or self.pick("str_quirk_name_" + qid) or qid)

    def quirk_desc(self, qid):
        return self.pick("str_quirk_description_" + qid) or ""

    def _item_keys(self, iid):
        """物品 id → 可能命中的本地化键尾巴（按优先级）。

        日志里同一样东西有两种写法：掉落行走 `heirloom-crest`，任务结算行
        只写 `crest`。本地化键一律带类目前缀（`str_inventory_title_
        heirloomcrest`），所以裸 id 得自己补前缀，否则只能拿到英文 id。
        """
        raw = iid if isinstance(iid, str) else ("" if iid is None else str(iid))
        base = raw.replace("-", "").replace("_", "")
        out = [base, raw.replace("-", "")]
        for p in ITEM_PREFIXES:
            for b in (base, raw.replace("-", ""), raw):
                k = p + b
                if k not in out:
                    out.append(k)
        return out

    def item(self, iid):
        base = iid.replace("-", "").replace("_", "")
        ov = self.ov_name(iid, base)
        if ov:
            return ov
        for key in self._item_keys(iid):
            v = self.pick("str_inventory_title_" + key)
            if v:
                return v
        return iid

    def item_desc(self, iid):
        base = iid.replace("-", "").replace("_", "")
        ov = self.ov_desc(iid, base)
        if ov:
            return ov
        for key in self._item_keys(iid):
            v = self.pick("str_inventory_description_" + key)
            if v:
                return v
        return ""

    def _rev_index(self, prefix, suffix=""):
        """{id 的 53 哈希: 明文 id}；同一个前缀只扫一次。

        mod 在存档里把 id 写成哈希（`h*53`），键名却是明文，
        所以要靠这张反查表把哈希变回 id，才能拼出本地化键。
        """
        cache = self.__dict__.setdefault("_rev_cache", {})
        tag = (prefix, suffix)
        if tag in cache:
            return cache[tag]
        idx = {}
        n = len(prefix)
        for k in self.zh:
            if not k.startswith(prefix):
                continue
            if suffix:
                if not k.endswith(suffix) or len(k) <= n + len(suffix):
                    continue
                sub = k[n:-len(suffix)]
            else:
                sub = k[n:]
            if sub:
                idx.setdefault(loc2.hash_key(sub), sub)
        cache[tag] = idx
        return idx

    def rev_lookup(self, eid, prefix, suffix=""):
        """id → 本地化文本：先按明文查，数字再按 53 哈希反查明文 id。"""
        if eid in (None, ""):
            return ""
        sub = _txt(eid).strip()
        if not sub:
            return ""
        v = self.pick(prefix + sub + suffix)
        if v:
            return v
        try:
            num = int(sub) & 0xFFFFFFFF
        except Exception:
            return ""
        real = self._rev_index(prefix, suffix).get(num)
        return self.pick(prefix + real + suffix) if real else ""

    def town_event(self, eid, kind="title"):
        """城镇事件 id → 标题 / 说明。

        mod 的城镇事件在 persist.town_event.json 里存的是**明文 id 的 53 哈希**
        （如 1309147751 = hash("yama_boss_event")），本体事件存的才是明文。
        以前只按明文查，于是 mod 事件整条被丢掉（「冥界之主的恩赐」就是这么没了）。
        """
        return self.rev_lookup(eid, "town_event_%s_" % kind)

    def town_event_title(self, eid):
        return self.town_event(eid, "title")

    def town_event_desc(self, eid):
        return self.town_event(eid, "description")

    def curio(self, cid):
        """奇物 id → 界面显示名（书堆 / 光明祭坛 …）。"""
        if not cid:
            return ""
        return (self.ov_name(cid) or self.pick("str_curio_title_" + cid)
                or self.pick("curio_" + cid) or cid)

    def curio_content(self, cid):
        """奇物的调查文本（那句 flavour text）。"""
        if not cid:
            return ""
        return clean_markup(self.pick("str_curio_content_" + cid) or "")

    def trinket(self, tid):
        """饰品 id → 界面显示名。mod 饰品的键是 str_inventory_title_trinket<id>，
        本体是 str_inventory_title_<id>，两种都要试。"""
        if not tid:
            return ""
        # 玩家在「世界知识」里写的名字优先（mod 饰品常常整串未译）
        t = self.trinket_title.get(tid)
        if t:
            return t
        ov = self.ov_name(tid)
        if ov:
            return ov
        bare = tid.replace("-", "").replace("_", "")
        return (self.pick("str_inventory_title_trinket" + tid)
                or self.pick("str_inventory_title_" + tid)
                or self.pick("str_inventory_title_trinket" + bare)
                or self.pick("str_inventory_title_" + bare)
                or tid)

    def trinket_effects(self, tid):
        """饰品效果（由 buff 数据 + 本地化模板还原，与游戏 tooltip 同源）。"""
        d = self.trinkets.get(tid) or {}
        eff = [clean_markup(e) for e in (d.get("effects") or [])]
        return [e for e in eff if e][:4]

    def skill(self, cls, sid):
        return (self.pick("combat_skill_name_%s_%s" % (cls, sid))
                or self.pick("combat_skill_name_" + sid) or sid)
