# -*- coding: utf-8 -*-
"""事实卡：知识匹配、队伍档案、场景 → 给模型看的纯文本。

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

# ------------------------------------------------------------------ 知识匹配
def knowledge_block(sc, loc, budget=400, use_trinkets=True, only=None):
    """只把本场景真正出现过的条目摘出来，硬性限制总字数。

    刻意不做的：职业技能表、敌人图鉴、整本物品库 —— 那些塞进去只会污染文风。
    """
    lines, used, seen = [], 0, set()

    def mechanical(t):
        """判断一条描述是不是纯数值说明（+20% 腐蚀、免疫诅咒…），这类不进 prompt。"""
        if not t:
            return True
        if re.search(r"[+-]\s*\d", t) or "%" in t:
            return True
        return any(w in t for w in ("免疫", "几率", "伤害", "抗性", "速度", "最大生命",
                                "属性", "提升", "降低"))

    def add(text):
        nonlocal used
        text = (text or "").strip()
        if not text or text in seen:
            return
        if used + len(text) > budget:
            return
        seen.add(text)
        lines.append(text)
        used += len(text)

    for p in (sc.get("ctx") or []):
        aid = p.get("affliction_id")
        if aid:
            d = loc.affliction_desc(aid)
            if d and not mechanical(d):
                add("%s 的状态「%s」：%s" % (p["name"], loc.affliction(aid), d[:44]))
        if only is None or "quirk" in only:
            for qid in (p.get("quirk_ids") or []):
                d = loc.quirk_desc(qid)
                if d and not mechanical(d):
                    add("「%s」：%s" % (loc.quirk(qid), d[:36]))
        # 饰品是静态装备：战斗里只在第一回合报，其他场景每次都报（本来就不频繁）
        if (only is None or "trinket" in only) and use_trinkets and \
                (sc.get("kind") != "combat_round" or sc.get("round_from") == 1):
            for tid in (p.get("trinket_ids") or []):
                name = loc.trinket(tid)
                # 纯数值词条（+15精准、-33%疾病抗性）一律不进 prompt：
                # 硬约束里写着"不写游戏术语、不复述统计"，喂进去只会被抄成战报。
                eff = [e for e in (loc.trinket_effects(tid) or [])
                       if e and not mechanical(e)]
                if eff:
                    add("饰品「%s」：%s" % (name, "、".join(eff)))
                    continue
                d = loc.trinket_tip(tid)
                if d and not mechanical(d):
                    add("饰品「%s」：%s" % (name, clean_markup(d)[:44]))
                else:
                    add("饰品「%s」" % name)      # 只剩名字，也够模型认出是什么口气
    return lines


def _is_mechanical(t):
    """纯数值说明（+20% 腐蚀、免疫诅咒…）——这类不进 prompt。"""
    if not t:
        return True
    if re.search(r"[+-]\s*\d", t) or "%" in t:
        return True
    return any(w in t for w in ("免疫", "几率", "伤害", "抗性", "速度", "最大生命",
                                "属性", "提升", "降低"))


def party_pack(ctx, loc, diseases=(), kind="", notes=None):
    """这一趟出击的几个人：姓名、职业介绍、全部怪癖、疾病、随身装备。

    数据分三类，更新频率完全不同，所以这里是"每次现算"，而不是进场时拍一张照片：

      职业      永远不会变 —— 用来查游戏自带的职业介绍
      名字      可以在游戏里改 —— 每次现取
      饰品/怪癖/疾病  会变（换装、获得、治愈） —— 每次现取

    这里**不做字数截断**。一局地牢很长，队伍状态在大多数回合里是不变的，
    真正变化的是事实卡；把四个人的来路写全，比每次省两百字更有价值。
    想关掉整段就设 knowledge_on / party_pack_on = false。

    调用方（Scribe.party_pack_text）保证 ctx 来自最新的名册。
    """
    people = [p for p in (ctx or []) if p.get("name")]
    if not people:
        return [], 0

    lines, total = [], 0

    for p in people:
        cname = p.get("class") or ""
        intro = loc.class_intro(p.get("class_id") or "", kind)
        # 介绍原文通常以职业名开头（「狼女可谓是百战余生…」）。这时名字后面
        # 就不再挂（狼女），否则读起来是「御影（狼女）：狼女可谓是…」。
        if cname and intro.startswith(cname) and p["name"] != cname:
            head = p["name"]
        else:
            head = p["name"] + (("（%s）" % cname) if cname and cname != p["name"] else "")
        bits = []
        if p.get("fallen"):
            bits.insert(0, "已阵亡（这一趟里不会再行动、不会再说话）")
        if intro:
            bits.append(intro)

        ill, quirks = [], []
        for qid in (p.get("quirk_ids") or []):
            name = loc.quirk(qid)
            if qid in diseases:
                ill.append((qid, name))
                continue
            # 怪癖全收：哪怕本地化里没有描述，名字本身就够用（「风湿病」「淫纹：色欲」）。
            # 只有纯数值描述（+15精准、-33%疾病抗性）不带进来，它会和
            # 「不复述统计」的硬约束打架。题材不做任何筛检。
            d = clean_markup(loc.quirk_desc(qid) or "")
            if d and _is_mechanical(d):
                d = ""
            quirks.append("%s「%s」" % (name, d) if d else name)
        if ill:
            # "病：哥布林族" 这种写法会被模型当成"正在和哥布林打交道"，
            # 于是走廊里凭空打起来。写成"健康状态：患病「…」"才不会被误读成阵营。
            # 说明正文来自世界知识（knowledge/diseases.md + 玩家覆盖层），
            # 那边怎么写就怎么搬进来，程序不再拆"说明/效果"重拼 ——
            # 以前用 diseases.json，玩家改过的文字永远进不了 prompt。
            notes = notes or {}
            parts = []
            for qid, nm in ill:
                note = notes.get(qid) or {}
                body = (note.get("body") or "").strip()
                if body:
                    text = "；".join(ln.strip() for ln in body.splitlines()
                                    if ln.strip())
                    parts.append("「%s」（%s）" % (nm, text))
                    continue
                words = []
                desc = (note.get("desc") or "").strip()
                if desc:
                    if len(desc) > 80:      # 有的 mod 介绍是一整段，截到一句话的量
                        desc = desc[:80].rstrip() + "…"
                    # 句末标点去掉再和效果拼，否则会出现「提高。；疾病抗性 -75%」
                    words.append(desc.rstrip("。．.!！?？;；,，"))
                elif note.get("tip"):
                    # tip 是游戏里的「患病(血友病)」这种写法，去掉外壳只留病名
                    t = note["tip"].strip()
                    if t.startswith("患病(") and t.endswith(")"):
                        t = t[len("患病("):-1]
                    words.append(t)
                eff = (note.get("effects") or [])[:4]
                if eff:
                    words.append("、".join(eff))
                tag = "；".join(w for w in words if w)
                parts.append("「%s」%s" % (nm, ("（疾病：%s）" % tag) if tag else ""))
            bits.append("健康状态：患病" + "".join(parts))
        if quirks:
            bits.append("怪癖：" + "、".join(quirks))

        tri = [loc.trinket(t) for t in (p.get("trinket_ids") or []) if t]
        if tri:
            bits.append("随身装备：" + "、".join(tri))

        body = "｜".join(bits)
        line = head + "：" + body if body else head
        lines.append(line)
        total += len(line)

    return lines, total


def party_diff(prev, ctx, loc, diseases=()):
    """比较两次队伍快照，返回"这一趟里刚发生的变化"。

    为什么要有这个：接口是无状态的，每次调用模型都从零看一遍系统提示与事实卡，
    所以"完整状态"必须每次都发全；但"刚刚换了什么"这种事件，只有对比上一次才知道，
    而它恰恰是旁白能用的素材（刚换上的护符、刚染上的病）。
    """
    if not prev:
        return []
    out = []
    now = {p["guid"]: p for p in ctx}
    for g, p in now.items():
        old = prev.get(g)
        if not old:
            continue
        nm = p["name"]
        if old.get("name") and old["name"] != nm:
            out.append("%s（原 %s）：改了名字" % (nm, old["name"]))

        o_tri, n_tri = set(old.get("trinket_ids") or ()), set(p.get("trinket_ids") or ())
        if o_tri != n_tri:
            bits = []
            off = [loc.trinket(t) for t in (o_tri - n_tri)]
            on = [loc.trinket(t) for t in (n_tri - o_tri)]
            if off:
                bits.append("摘下 " + "、".join(off))
            if on:
                bits.append("换上 " + "、".join(on))
            out.append("%s：%s" % (nm, "；".join(bits)))

        o_q, n_q = set(old.get("quirk_ids") or ()), set(p.get("quirk_ids") or ())
        if o_q != n_q:
            for q in (n_q - o_q):
                kind = "染上" if q in diseases else "得到怪癖"
                out.append("%s：%s「%s」" % (nm, kind, loc.quirk(q)))
            for q in (o_q - n_q):
                kind = "治好了" if q in diseases else "失去怪癖"
                out.append("%s：%s「%s」" % (nm, kind, loc.quirk(q)))

        o_a, n_a = old.get("affliction_id") or "", p.get("affliction_id") or ""
        if o_a != n_a:
            if n_a:
                out.append("%s：陷入「%s」" % (nm, loc.affliction(n_a)))
            elif o_a:
                out.append("%s：从「%s」里缓过来了" % (nm, loc.affliction(o_a)))
    return out


def party_bible(wb, ctx, others=(), budget=900):
    """从玩家写的世界观里，只摘和这一队有关的段落。

    世界观往往写了好几个人的来历，可这一趟只出动四个人；全长塞进 system
    既费 token 又抢注意力。按空行分段后，一段一段判：

      · 提到当前队员（名字或职业）        → 留
      · 提到没上场的其他人                → 丢
      · 谁都没提（世界、地牢、规矩这类）  → 留
    """
    if not wb or not ctx:
        return ""
    mine = set()
    for p in ctx:
        for k in (p.get("name"), p.get("class")):
            if k and len(k) >= 2:
                mine.add(k)
    idle = {n for n in others if n and len(n) >= 2} - mine
    if not mine:
        return ""
    blocks, cur = [], []
    for line in wb.splitlines():
        if line.strip():
            cur.append(line.rstrip())
        elif cur:
            blocks.append("\n".join(cur))
            cur = []
    if cur:
        blocks.append("\n".join(cur))

    keep, used = [], 0
    for b in blocks:
        if b.lstrip().startswith("#"):
            continue                       # 纯标题本身不带信息
        hit_mine = any(k in b for k in mine)
        if not hit_mine and any(k in b for k in idle):
            continue                       # 写的是没上场的人
        if used + len(b) > budget:
            break
        keep.append(b)
        used += len(b)
    return "\n\n".join(keep)


# ------------------------------------------------------------------ 事实卡


def _quest_tag(sc):
    """事实卡标题后缀：这一趟在哪、打什么。"""
    q = sc.get("quest") or {}
    return " · ".join(x for x in (_nice_id_name(q.get("dungeon")),
                                  _nice_id_name(q.get("quest"))) if x)


def _quest_meta(sc):
    """难度与尺寸单独成句，并且把字段名写出来。

    只写"老练 · 中"模型只能猜这两个词各自的含义；写成
    "地牢难度等级：老练，地牢尺寸：中" 它才知道这是关卡参数、不是场面形容词。
    每一拍都挂太重，所以只在出发与结算出现。
    """
    q = sc.get("quest") or {}
    bits = []
    if q.get("difficulty"):
        bits.append("地牢难度等级：%s" % q["difficulty"])
    if q.get("length"):
        bits.append("地牢尺寸：%s" % q["length"])
    return "，".join(bits)


def _effect_lines(sc):
    lines = []
    for e in sc.get("effects") or []:
        what = e.get("what") or ""
        det = e.get("detail") or ""
        who = e.get("who") or ""
        if who:
            lines.append("· %s %s%s" % (who, what, ("（%s）" % det) if det else ""))
        else:
            lines.append("· " + what)
    return lines


def _buff_text(bf):
    """一条 buff → 「精准-20%（2 回合）」。认不出的属性直接丢掉，不写英文。"""
    if not isinstance(bf, dict):
        return ""
    cn = STAT_SUB_CN.get((bf.get("stat_sub_type") or "").strip())
    if not cn:
        return ""
    try:
        amt = float(bf.get("amount"))
    except (TypeError, ValueError):
        return ""
    # 存档里 ±0.x 是"乘算百分比"（-0.2 = -20%），±整数是加算点数（-2 = 速度-2）
    txt = ("%s%+d%%" % (cn, round(amt * 100)) if 0 < abs(amt) <= 1
           else "%s%+d" % (cn, round(amt)))
    d = bf.get("duration")
    if isinstance(d, int) and 0 < d <= 9:
        txt += "（剩 %d 回合）" % d
    return txt


def _slain_merge(window, battle=None):
    """这一拍（可能跨几个回合）倒下的敌人 → [{"guid","name"}]，按 guid 去重。"""
    out, seen = [], set()
    src = [x for rr in window for x in (rr.get("slain") or [])]
    if isinstance(battle, dict):
        src += battle.get("slain_late") or []
    for x in src:
        if isinstance(x, dict):
            g = str(x.get("guid") or "")
            nm = (x.get("name") or "").strip()
        else:
            g, nm = "", str(x).strip()
        if not nm:
            continue
        k = g or nm
        if k in seen:
            continue
        seen.add(k)
        out.append({"guid": g, "name": nm})
    return out


def raid_notes(data, loc=None, heroes=None):
    """从 persist.raid.json 里挑出这一拍真能用的东西。

    这个文件每回合都在更新，但 2.6MB、解一次两秒半，所以只在后台低频解一次，
    这里只取"看一眼就有用"的几个量（都在 base_root 下）：
      battle.enemies[].data.actor  current_hp / stunned / buff_group / damage_source_data
      battle.party_surprised / monsters_surprised   谁被谁伏击
      torchlight                                    火把亮度 0–100（float 位模式）
      battle.round                                  第几回合
      raid_instance                                 这一趟的任务（类型/地牢/难度/长度）
      party.inventory                               背包里还剩什么
    """
    if not isinstance(data, dict):
        return {}
    out = {}
    inst = data.get("raid_instance") or {}
    if isinstance(inst, dict) and inst.get("id"):
        out["quest"] = {k: inst.get(k) for k in
                        ("id", "type", "dungeon", "difficulty", "length")
                        if inst.get(k) not in (None, "", 0)}

    # guid → 名字：英雄先铺一遍，敌人在下面遍历时补
    names = {}
    if isinstance(heroes, dict):
        for g, h in heroes.items():
            if isinstance(h, dict) and h.get("name"):
                names[str(g)] = h["name"]

    b = data.get("battle") or {}
    if isinstance(b, dict):
        if b.get("round"):
            out["round"] = b.get("round")
        if b.get("monsters_surprised"):
            out["surprise"] = "敌方被我们打了措手不及"
        elif b.get("party_surprised"):
            out["surprise"] = "我方被伏击了"
        foes, hits, foe_ids = [], {}, []
        for v in (b.get("enemies") or {}).values():
            if not isinstance(v, dict):
                continue
            d = v.get("data") or {}
            a = d.get("actor") or {}
            nm = (a.get("name") or "").strip()
            if not nm:
                continue
            if d.get("battle_guid"):
                names.setdefault(str(d["battle_guid"]), nm)
            if v.get("is_hero"):
                continue
            if d.get("battle_guid"):
                foe_ids.append(str(d["battle_guid"]))
            bits = []
            hp = a.get("current_hp")
            if isinstance(hp, (int, float)):
                bits.append("剩 %.0f 点血" % hp)
            if a.get("stunned"):
                bits.append("被眩晕")
            tips = list(dict.fromkeys(
                t for t in (_buff_text(x) for x in
                            (a.get("buff_group") or {}).values()) if t))
            if tips:
                bits.append("、".join(tips[:2]))
            foes.append("%s（%s）" % (nm, "；".join(bits)) if bits else nm)
        if foes:
            out["foes"] = foes[:6]
        if foe_ids:
            out["foe_ids"] = foe_ids      # 还在场上的怪：出现在这里就说明它没真死
        # 谁打的谁：每个单位身上记着"最后一次伤害来源"的 guid。
        # 只能还原"谁挨了谁的打"，给不出伤害数字。
        for v in (b.get("enemies") or {}).values():
            if not isinstance(v, dict):
                continue
            a = (v.get("data") or {}).get("actor") or {}
            nb = (a.get("name") or "").strip()
            src = a.get("damage_source_data")
            if not nb or not src:
                continue
            who = names.get(str(src))
            if who and who != nb:
                hits.setdefault(who, []).append(nb)
        if hits:
            out["hits"] = {k: v[:4] for k, v in hits.items()}
        # 反过来：敌人的伤害落在哪个英雄身上（英雄的 damage_source 在名册里）
        if isinstance(heroes, dict):
            for h in heroes.values():
                if not isinstance(h, dict) or h.get("status") != 1:
                    continue        # 只算正在出击的，镇上的人有旧伤记录，别串进来
                nb = (h.get("name") or "").strip()
                src = h.get("damage_source")
                if not nb or not src:
                    continue
                who = names.get(str(src))
                if who and who != nb:
                    hits.setdefault(who, []).append(nb)
            if hits:
                out["hits"] = {k: list(dict.fromkeys(v))[:4] for k, v in hits.items()}

    torch = _as_float(data.get("torchlight"))
    if torch is not None and -1 < torch <= 100.0:
        out["torch"] = int(round(torch))
    # 背包：食物/铲子这些还剩多少（名字走本地化，补给品的键是 supply<id>）
    try:
        items = ((data.get("party") or {}).get("inventory") or {}).get("items") or {}
        bagd = {}
        for v in items.values():
            if not isinstance(v, dict):
                continue
            n = v.get("amount") or 0
            if not n:
                continue
            iid = (v.get("id") or "").strip()
            if not iid:
                nm = "食物" if v.get("type") == "provision" else "补给"
            else:
                nm = (loc.item(iid) if loc else "") or iid
                if nm == iid and loc:
                    alt = loc.item("supply" + iid)
                    if alt and alt != "supply" + iid:
                        nm = alt           # shovel → supplyshovel → 铲子
            bagd[nm] = bagd.get(nm, 0) + n   # 同名的几堆合并
        if bagd:
            out["bag"] = ["%s×%d" % (k, v) for k, v in bagd.items()][:8]
    except Exception:
        pass
    return out


def fight_rosters(sc, loc, with_foes=True):
    """卡尾的名单：【玩家队伍角色】每个场景都给，【敌方】只在战斗里给。

    为什么每拍都重发：模型只看这一张卡。漏一次，它就当这个人/这个敌人没有那些设定
    ——「上一拍还有、下一拍就没了」的观感就是这么来的。玩家明确要求每回合都给。

    队伍段里每个人一行：名字：职业 - 职业介绍 - 怪癖（带说明）- 装备饰品（带说明）
    ｜血量、压力。职业介绍（公会界面那段，如「幻术的本质是欺骗…」）以前在
    user 模板里另起一段【玩家队伍角色】重复发，已经并到这里，模板里那段撤掉了。
    """
    out = []

    def flat(s, cap=120):
        """把词条正文压成一行。游戏原文里全是 \\t 换行，直接塞进卡里会断行。"""
        s = " ".join((s or "").replace("\t", " ").split())
        return s[:cap].rstrip("，、； ") if len(s) > cap else s

    def qbit(q, qid):
        """一个怪癖：名（说明）。说明优先玩家手写，其次游戏自带"""
        body = ((getattr(loc, "quirk_doc", {}) or {}).get(qid)
                or loc.quirk_desc(qid) or "")
        body = flat(body)
        return "%s（%s）" % (q, body) if body else q

    def gear(p):
        bits = []
        for tid, nm in zip(p.get("trinket_ids") or (), p.get("trinkets") or ()):
            # 玩家在「世界知识」里写的饰品正文优先；没写过才用自动效果还原
            body = ((getattr(loc, "trinket_doc", {}) or {}).get(tid) or "").strip()
            if body:
                bits.append("%s（%s）" % (nm, flat(body, 160)))
                continue
            eff = [e for e in (loc.trinket_effects(tid) or []) if e]
            bits.append("%s（%s）" % (nm, "、".join(eff[:3])) if eff else nm)
        return bits

    party = sc.get("ctx") or []
    if party:
        out.append("【玩家队伍角色】")
        for p in party:
            # 玩家定的形式：角色职业 - 怪癖（带说明） - 装备饰品（说明优先手写）
            seg = []
            # 职业介绍：公会界面那段原文。名字已写在行首，正文以职业名开头时
            # 不再重复挂一个（职业）
            intro = flat(loc.class_intro(p.get("class_id") or "", "")
                         or loc.class_intro(p.get("class") or "", ""), 300)
            if intro:
                seg.append(intro)
            dids = set(p.get("disease_ids") or ())
            # 疾病在名册里也是怪癖 id：这里剔掉，免得同一件事既算特性又算疾病。
            # 同名去重（mod 里同一个怪癖可能挂两条 id，读起来像"神之子、神之子"）
            qs, seen_q = [], set()
            for q, qid in zip(p.get("quirks") or (), p.get("quirk_ids") or ()):
                if qid in dids or not q or q in seen_q:
                    continue
                seen_q.add(q)
                qs.append(qbit(q, qid))
            if qs:
                seg.append("怪癖：" + "、".join(qs))
            if p.get("diseases"):
                # 疾病同理：名（说明），说明同样优先玩家手写
                ds = [qbit(d, did) for d, did in zip(p.get("diseases") or (),
                                                     p.get("disease_ids") or ())]
                seg.append("疾病：" + "、".join(ds))
            eq = gear(p)
            if eq:
                seg.append("装备饰品：" + "、".join(eq))
            tail = []
            if p.get("hp") is not None:
                tail.append("血量 %d" % round(p["hp"]))
            if p.get("stress") is not None:
                tail.append("压力 %d" % round(p["stress"]))
            if p.get("affliction"):
                tail.append("已陷入" + p["affliction"])
            if p.get("fallen"):
                tail.append("已倒下")
            line = "· %s：%s" % (p.get("name") or "", p.get("class") or "")
            if seg:
                line += " - " + " - ".join(seg)
            if tail:
                line += "｜" + "、".join(tail)
            out.append(line)
    foes, shown = [], set()
    docs = sc.get("enemy_docs") or {}
    for cid in (sc.get("enemy_ids") or []):
        if not with_foes:
            break                    # 非战斗：敌方段整段不出现
        nm = safe_name(loc.monster(cid) or cid)
        body = (docs.get(cid) or "").strip()
        if body:
            if body in shown:
                continue        # 同一角色的几个形态共用一份正文：只列一次
            shown.add(body)
            info = "；".join(x.strip() for x in body.splitlines() if x.strip())
        else:
            sk = loc.monster_skills(cid) or loc.monster_skills_by_name(nm)
            info = "、".join(sk) if sk else ""
        foes.append("· %s：%s" % (nm, info) if info else "· %s（暂无资料）" % nm)
    if foes:
        out.append("【敌方】")
        out += foes
    if not out:
        return []
    out.append("（以上是双方此刻的设定，只作参考；这一拍谁出了手、谁倒下，"
               "以上面的回合记录为准）" if foes else
               "（以上是队伍此刻的设定，只作参考；这一拍谁出了手、谁倒下，"
               "以上面的记录为准）")
    return [""] + out


def _scene_body(sc, loc, lean=False):
    tag = _quest_tag(sc)
    meta = _quest_meta(sc)

    if sc["kind"] == "depart":
        lines = ["【出发" + (" · " + tag if tag else "") + "】"]
        if meta:
            lines.append(meta)
        rl = sc.get("raid_live") or {}
        q = rl.get("quest") or {}
        goal = GOAL_CN.get((q.get("type") or "").strip())
        if goal:
            lines.append("这一趟要做的事：" + goal)
        if sc.get("party"):
            lines.append("这一趟的同伴：" + "、".join(sc["party"]))
        else:
            lines.append("这一趟的同伴：尚未读到（不要编人名）")
        # 这里原来写的是"接下来请描述每一个回合发生的事情"，模型会当成
        # "把整趟冒险开场写出来"，于是刚进地牢就安排敌人/遭遇。
        # 出发这一拍只交代事实：人在入口，什么都还没碰上。
        lines.append("（地牢入口，队伍刚进来。这一拍没有遭遇敌人，也没有拾得。）")
        return "\n".join(lines)

    if sc["kind"] == "death":
        lines = ["【阵亡" + (" · " + tag if tag else "") + "】"]
        if sc.get("where"):
            lines.append("此刻在：%s" % sc["where"])
        lines.append("英雄 %s（%s）倒下了，希望这不是永别。"
                     % (sc["name"], sc["class"]))
        f = sc.get("field") or {}
        if f.get("enemy"):
            lines.append("当时还站着的对手：" + "、".join(f["enemy"]))
        elif sc.get("enemies"):
            lines.append("当时在场的对手：" + "、".join(
                safe_name(x) for x in sc["enemies"][:6]))
        if sc.get("party"):
            lines.append("还站着的同伴：" + "、".join(sc["party"]))
        lines += _effect_lines(sc)
        return "\n".join(lines)

    if sc["kind"] == "combat_round":
        # 一拍只写 focus 那一回合；更早的回合只出现在下面那行"上一回合概况"里。
        # 标题必须直说「战斗回合」，模型才认得出这是一次回合推进，不是一场景物描写。
        focus = sc.get("focus_round") or sc["round_to"]
        head = "【战斗回合 · 第 %d 回合" % focus
        lines = [head + (" · " + tag if tag else "") + "】",
                 "现在正处于战斗之中！"]
        if sc.get("where"):
            lines.append("此刻在：%s" % sc["where"])

        # ① 场上单位与站位（含尸体）
        f = sc.get("field") or {}
        if f.get("hero"):
            lines.append("我方站位（1 号位在最前）：" + "、".join(f["hero"]))
        elif sc.get("ctx"):
            lines.append("我方：" + "、".join(
                ("%s（%s）" % (p["name"], p["class"])) for p in sc["ctx"]))
        elif sc.get("party"):
            lines.append("我方：" + "、".join(sc["party"]))
        if f.get("enemy"):
            lines.append("敌方站位（1 号位在最前）：" + "、".join(f["enemy"]))
        elif sc["enemies"]:
            lines.append("当前的对手：" + "、".join(
                safe_name(x) for x in sc["enemies"][:8]))
        else:
            lines.append("当前的对手：无（这一回合没有可交手的目标）")
        if f.get("corpse"):
            lines.append("地上的尸体（占着格子、挡走位，不是活敌）："
                         + "、".join(f["corpse"][:6]))
        elif sc.get("corpses"):
            lines.append("地上的尸体（占着格子、挡走位，不是活敌）："
                         + "、".join(sc["corpses"][:6]))
        if f.get("enemy"):
            lines.append("（站位表是从画面读到的；这一拍真正出手的敌人以"
                         "「敌方出手」为准，两边都没有的敌人不要自己加）")
        elif sc["enemies"]:
            lines.append("（这一回合的对手就是这些：不要加名单外的，"
                         "也不要把没出手的写成出手）")

        # 存档里每个单位记着"最后一次伤害来源"，据此把这一下落到具体目标上。
        # 只有命中次数 > 0 才写，免得把上一拍残留的来源写成本拍的战果。
        tgt_map = (sc.get("raid_live") or {}).get("hits") or {}

        def line(a):
            who = safe_name(a["actor"])
            bits = []
            rolls = a.get("rolls") or []
            hits = sum(1 for r in rolls if r["hit"])
            if rolls:
                bits.append("命中 %d/%d" % (hits, len(rolls)))
                if len(rolls) > 1:
                    bits.append("打向 %d 个目标" % len(rolls))
            if a.get("crit") and (hits > 0 or not rolls):
                # 一次技能可能连出好几记暴击，写次数；方向决定用哪句
                crit = a["crit"]
                crit = int(crit) if isinstance(crit, int) else (1 if crit else 0)
                if a.get("side") == "hero":
                    bits.append("其中%d次是暴击，大快人心！" % crit)
                else:
                    bits.append("其中%d次是暴击，情况真是急转直下啊！" % crit)
            if a.get("heal"):
                bits.append("治疗同伴 %d 次（日志不记治的是谁）" % a["heal"])
            tgt = tgt_map.get(a.get("actor"))
            if tgt and hits > 0:
                bits.append("打在 " + "、".join(tgt))
            if not bits:
                bits.append("出手但没打中，也没治人")
            return "· " + who + "：" + "，".join(bits).replace("！，", "！ ")

        # ② 这一拍里谁出手、中没中、谁倒下/崩溃/觉醒
        older = [a for a in sc["actions"] if a.get("round", focus) < focus]
        newest = [a for a in sc["actions"] if a.get("round", focus) == focus]
        if older:
            agg = {}
            for a in older:
                hits = sum(1 for r in a.get("rolls", []) if r["hit"])
                agg[a["actor"]] = agg.get(a["actor"], 0) + hits
            agg_txt = "、".join("%s 命中%d" % (safe_name(k), v) for k, v in agg.items())
            lines.append("（上一回合概况，只用于理解局势，禁止写进正文：" + agg_txt + "）")
        lines.append("（这一回合发生的事，仅限描写此处内容）")
        hero_acts = [a for a in newest if a.get("side") == "hero"]
        # unknown 不算敌人：以前把认不出的 mod 英雄写在"敌方出手"里，
        # 看起来就是我方在打自己人。宁可这一条不出，也不写错阵营。
        foe_acts = [a for a in newest if a.get("side") == "enemy"]
        if hero_acts:
            lines.append("我方出手：")
            lines += [line(a) for a in hero_acts]
        if foe_acts:
            lines.append("敌方出手：")
            lines += [line(a) for a in foe_acts]
        # 倒下的敌人单独一行：日志不说"谁杀的"，所以不给任何出手者记击杀，
        # 否则会出现"犁马放倒 1 个"这种把敌人写成刽子手的句子。
        # slain 现在是 [{"guid","name"}]（_slain_merge 的产物），不再是纯字符串列表。
        # 名字只在这一处算一次，下面"还活着的敌人"也复用，避免两套取值口径打架。
        names = []
        if sc.get("slain"):
            # 存档里还在场上的 guid 不算真死：boss 血量归零会打一条 death start，
            # 过一会儿又站起来（阎罗王就是），只看日志会把它写成"倒下两次"。
            ids = {str(x) for x in ((sc.get("raid_live") or {}).get("foe_ids") or [])}
            for x in sc["slain"]:
                nm = (x.get("name") if isinstance(x, dict) else str(x)) or ""
                g = str(x.get("guid") or "") if isinstance(x, dict) else ""
                if ids and g and g in ids:
                    continue
                if nm:
                    names.append(nm)
            if names:
                cnt = Counter(names)
                lines.append("这一拍倒下的敌人："
                             + "、".join("%s×%d" % (n, c) if c > 1 else n
                                         for n, c in list(cnt.items())[:6]))
        rl = sc.get("raid_live") or {}
        if rl.get("surprise") and (sc.get("round_from") or 0) <= 1:
            lines.append("开打那一刻：" + rl["surprise"])
        if rl.get("foes"):
            # 快照可能比这一拍旧十几秒：只留"这一拍还在场上的"，免得写出已经倒下的
            alive = set(sc.get("enemies") or [])
            dead = set(names)
            foes = [f for f in rl["foes"]
                    if (not alive or f.split("（")[0] in alive)
                    and f.split("（")[0] not in dead]
            if foes:
                lines.append("敌方当前血量：" + "、".join(foes))
        if rl.get("torch") is not None:
            lines.append("火把亮度：%d/100" % rl["torch"])
        if not (hero_acts or foe_acts):
            lines.append("（无人有效出手）")

        eff = _effect_lines(sc)
        if eff:
            lines.append("这一拍里发生的事（只在这一拍有效，下一拍不再提）：")
            lines += eff

        # 队伍状态与背包：以前这里每人只写前 3 个怪癖、饰品只在第 1 回合报，
        # 现在统一挪到卡尾的【玩家队伍角色】，全量列、每拍都列（见 fight_rosters）
        if not lean:
            rlb = sc.get("raid_live") or {}
            if rlb.get("bag"):
                lines.append("背包：" + "、".join(rlb["bag"]))
        return "\n".join(lines)

    if sc["kind"] == "map_area":
        kind = "房间" if sc["area_kind"] == "room" else "走廊"
        lines = ["【探索回合 · %s%s】" % (kind, (" · " + tag) if tag else "")]
        if sc.get("ctx"):
            lines.append("同行：" + "、".join(p["name"] for p in sc["ctx"]))
        if sc["loot"]:
            parts = []
            for it in sc["loot"]:
                if isinstance(it, dict):
                    d = clean_markup(it.get("desc") or "").strip()
                    parts.append("%s（%s）" % (it["name"], d[:42]) if d else it["name"])
                else:
                    parts.append(str(it))
            lines.append("拾得（谁捡的未知，不要指名）：" + "、".join(parts))
        evs = [e for e in (sc["events"] or []) if e not in ("拾取", "loot")]
        if evs:
            lines.append("发生：" + "、".join(evs))
        rl = sc.get("raid_live") or {}
        if rl.get("torch") is not None:
            lines.append("火把亮度：%d/100" % rl["torch"])
        # 空拍最容易出事：模型想凑戏，就凭空给你捡一袋金币。
        # 有拾得时上面已经列了；没有就明确写"也没有拾得"，别只拦战斗。
        if sc["loot"]:
            lines.append("（路上没有触发战斗：不要出现敌人，也不要写交手）")
        else:
            lines.append("（这一拍没有战斗，也没有拾得："
                         "不要出现敌人，不要写交手，也不要写捡到任何东西）")
        return "\n".join(lines)

    if sc["kind"] == "curio":
        where = sc.get("where") or ("走廊" if (sc.get("area") or "").startswith("co")
                                   else "房间")
        name = sc.get("curio") or ""
        head = "【探索回合 · 奇物互动 · %s" % where
        lines = [head + (" · " + tag if tag else "") + "】"]
        if name:
            d = (sc.get("desc") or "").strip()
            lines.append("动的东西：%s%s" % (name, ("——" + d[:46]) if d else ""))
        else:
            lines.append("动的东西：某件东西（不知道是什么，不要替它编名字）")
        lines.append("结果：%s" % (sc.get("result") or "结果不明"))
        if sc.get("hero"):
            bits = []
            if sc.get("hp_delta"):
                bits.append("血量%+g" % sc["hp_delta"])
            if sc.get("stress_delta"):
                bits.append("压力%+d" % sc["stress_delta"])
            if sc.get("quirk_gain"):
                bits.append("新增怪癖：" + "、".join(sc["quirk_gain"]))
            lines.append("动手的人：%s%s" % (sc["hero"],
                                            ("（" + "，".join(bits) + "）") if bits else ""))
        else:
            lines.append("动手的人：不明（不要指名，用动作和环境来写）")
        lines.append("这是路上的一次停顿，不是战斗，也不是拾取。"
                     "（没有敌人，不要写交手；下一拍不会再提这件事）")
        return "\n".join(lines)

    if sc["kind"] == "town":
        lines = ["【城镇回合 · 回到城镇 · %s】" % sc["t"][11:],
                 "小队离开的这一周，镇上发生了这些："]
        lines += ["· " + x for x in (sc.get("items") or [])[:12]]
        if sc.get("ctx"):
            lines.append("回镇的队伍：" + "、".join("%s（%s）" % (p["name"], p["class"])
                                                 for p in sc["ctx"]))
        lines.append("（队伍回到了小镇，根据地牢结算情况，"
                     "决定队员各自的性格展开动作与神态描写。）")
        return "\n".join(lines)

    if sc["kind"] == "camp":
        lines = ["【扎营回合" + (" · " + tag if tag else "") + "】"]
        if sc.get("ctx"):
            lines.append("同行：" + "、".join("%s（%s）" % (p["name"], p["class"])
                                             for p in sc["ctx"]))
        ch = sc.get("changes") or []
        if ch:
            parts = []
            for c in ch[:6]:
                bits = []
                if c.get("stress"):
                    bits.append("压力%+d（现%d）" % (c["stress"], c.get("stress_now") or 0))
                if c.get("hp"):
                    bits.append("血量%+g（现%g）" % (c["hp"], c.get("hp_now") or 0))
                parts.append("%s %s" % (c["name"], "、".join(bits)))
            lines.append("休整结果：" + "；".join(parts))
        else:
            lines.append("休整结果：没有明显变化（或在读不到存档的情况下进行的）")
        lines.append("说明：日志不记录用了哪些扎营技能，只知道他们停下来休整过。")
        return "\n".join(lines)

    if sc["kind"] == "settlement":
        c = sc.get("quest") or {}
        lines = ["【结算回合 · 任务结束" + (" · " + tag if tag else "") + "】"]
        if meta:
            lines.append(meta)
        if not tag:
            if c.get("dungeon"):
                lines.append("地点：%s" % c["dungeon"])
            if c.get("quest"):
                lines.append("任务：%s" % c["quest"])
        lines.append("结果：%s" % (sc.get("result")
                                  or ("任务完成" if sc.get("success") else "任务未完成")))
        names = [n for n in (sc.get("party_names")
                             or [p["name"] for p in sc.get("party") or []])
                 if n not in (sc.get("deaths") or [])]
        if names:
            lines.append("回来的人：" + "、".join(names))
        ci = sc.get("camp_inline") or {}
        if ci.get("changes"):
            parts = []
            for c in ci["changes"][:6]:
                bits = []
                if c.get("stress"):
                    bits.append("压力%+d（现%d）" % (c["stress"], c.get("stress_now") or 0))
                if c.get("hp"):
                    bits.append("血量%+g（现%g）" % (c["hp"], c.get("hp_now") or 0))
                if bits:
                    parts.append("%s %s" % (c.get("name"), "、".join(bits)))
            if parts:
                lines.append("途中休整：" + "；".join(parts))
        if sc.get("events"):
            ev = Counter(sc["events"])
            lines.append("途中：" + "、".join(
                "%s×%d" % (k, v) if v > 1 else k for k, v in ev.items()))
        if sc.get("loot"):
            lines.append("带回：" + "、".join(sc["loot"][:12]))
        else:
            lines.append("带回：无（或未记录到）")

        def fmt(block, label):
            if not block:
                return
            items = block.get("items") if isinstance(block, dict) else block
            more = block.get("more", 0) if isinstance(block, dict) else 0
            if not items:
                return
            txt = "、".join("%s—%s" % (q["hero"], q["quirk"]) for q in items)
            if more:
                txt += "，另有 %d 项" % more
            lines.append(label + txt)

        fmt(sc.get("quirks_gained"), "新增怪癖：")
        fmt(sc.get("diseases"), "染上疾病：")
        fmt(sc.get("quirks_lost"), "克服或治愈：")
        te = sc.get("town_event") or {}
        if te.get("title") or te.get("desc"):
            lines.append("小镇事件：%s%s" % (te.get("title") or "",
                                            ("——" + te["desc"][:90]) if te.get("desc") else ""))
        else:
            lines.append("小镇事件：本趟没有触发")
        if sc.get("partial"):
            lines.append("（这一趟是在中途才接入记录的，带回物资与人物变化可能不全）")
        return "\n".join(lines)

    return json.dumps(sc, ensure_ascii=False)




def scene_to_facts(sc, loc, lean=False):
    """事实卡 + 卡尾名单。

    名单不再只挂在战斗分支上：出场、走廊、战斗、扎营、结算、回城都要看到
    「这是我的队伍、他们各自是什么人」——玩家要的是**每个场景**都带，
    否则模型写回城那段时会把四个人的性格和装备忘干净。
    敌方只在战斗里给（非战斗给敌人设定，模型就会凭空写出交手）。
    """
    body = _scene_body(sc, loc, lean)
    rosters = fight_rosters(sc, loc, with_foes=(sc.get("kind") == "combat_round"))
    if rosters:
        body += "\n" + "\n".join(rosters)
    return body
