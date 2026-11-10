# -*- coding: utf-8 -*-
"""共用底层：存档解码、正则、文本清洗、小工具。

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


__all__ = ['decode_save', 'first', 'is_corpse', 'safe_name', '_txt', '_nice_id_name', 'clean_markup', 'fix_mojibake', 'load_json_tolerant', '_clip_recap', '_as_float', 'strip_markdown', 'RE_TS', 'RE_STATE', 'RE_ACTOR', 'RE_CRIT', 'RE_NARR', 'RE_RERANK', 'RE_LOOT', 'RE_CHANCE', 'RE_ROLL', 'RE_AREA', 'RE_TILE', 'RE_QUEST_REWARD', 'RE_DEATH', 'RE_TRAIT', 'RE_VO', 'VO_DUNGEONS', 'VO_QUESTS', 'NOISE', 'NARR_CN', 'BAD_NAMES', 'CORPSE_WORDS', 'ITEM_PREFIXES', 'MARKUP_RE', 'PLACEHOLDER_RE', 'STAT_SUB_CN', 'GOAL_CN', 'has_cjk', 'UNNAMED_ENEMY', 'UNNAMED_ENEMY_ONE', 'UNNAMED_ENEMY_MANY']

# ------------------------------------------------------------------ 存档解码
try:
    import savedec as _savedec
except Exception:
    _savedec = None


def decode_save(jar, src, dst, names=None, timeout=40):
    """解码一份存档并返回 dict（失败返回 None）。

    走 savedec：它会把中文路径的存档搬到 ASCII 临时目录再交给 java，
    否则放在中文目录里的工具在 Java 8 下永远拿不到文件。
    """
    if _savedec is None:
        return None
    try:
        return _savedec.load(jar, src, dst, names=names, timeout=timeout)
    except Exception:
        return None


# ------------------------------------------------------------------ 正则
RE_TS = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]")
RE_STATE = re.compile(r"Battle: state change to (bs_[a-z_0-9]+)")
RE_ACTOR = re.compile(r"check pCurrentBattleActor #1:\s*(.+?)\s+\d+\s*$")
RE_CRIT = re.compile(r"'(.+?)' landed a crit")
RE_NARR = re.compile(r"Narration: entry type: (\w+)(?: audio event type: (\S+))?")
RE_RERANK = re.compile(r"\[CB\] RERANK-POS guid=(\d+) \((\S+?)\) spacingIndex=\d+ rank=(\S+) pos=(\d+)")
RE_LOOT = re.compile(r"Loot: Rolled ItemEntry:(\d+) (\S+) in LootTable:(\S+)")
RE_CHANCE = re.compile(r"Chance to hit:\s*([\d.]+)")
RE_ROLL = re.compile(r"Roll to hit:\s*([\d.]+)")
RE_AREA = re.compile(r"move to area '([^']+)', tile (\d+)")
RE_TILE = re.compile(r"Moved onto areatile (\d+)")
RE_QUEST_REWARD = re.compile(r"Quest (\S+) Rewards: (\w+), (\d+)")
# 死亡：
#   Actor with GUID 441 and name 莉法 : 莉薇娅 death start 14136
#   Actor with GUID 441 and name 莉法 death finish
# 敌方单位也会打这一行，所以拿到 GUID 后要去名册里认领。
RE_DEATH = re.compile(r"Actor with GUID (\d+) and name (.+?)(?:\s*:\s*(.+?))?\s+death start")
# 特质：折磨/美德会打一行带名字的，这是唯一能拿到"是谁崩溃/觉醒"的地方
#   雨宫优子: I have aquired the trait: Scourge_Affliction
#   兰博库尔: I have aquired the trait: EosHitomi_V
RE_TRAIT = re.compile(r"([^\[\]]+?): I have aquired the trait: (\S+)")
# 任务语音：/vo/neutral/weald_cleanse、/vo/good/weald_success_cleanse_01
# 这是唯一能在"中途"就知道当前地牢与任务类型的来源（存档里那条记录要下周才写）
RE_VO = re.compile(r"/vo/[a-z_]+/([A-Za-z_0-9]+)")

# 语音里出现的地牢段名（与本地化键 dungeon_name_<id> 对齐）
VO_DUNGEONS = ("weald", "warrens", "crypts", "cove", "farm", "town",
               "dungeon", "darkest", "manor", "tower")
# 语音里的任务段名。探索类在农庄叫 explore_farm
VO_QUESTS = ("cleanse", "explore_farm", "explore", "gather", "kill_boss",
             "inventory_activate", "wave")

NOISE = ("Random uniform", "Random int range", "Random float", "Get seed",
         "colour-markup decode", "TextureFont", "Invalid Colour Id",
         "returning error colour entry", "has undefined buffs",
         "Couldn't find bone", "RemoveGameCommandHandler",
         "RemoveConnectionStateChangedHandler", "cursor (event.edit",
         "UnpauseBurndownTime")

NARR_CN = {
    "quest_start": "启程", "quest_end_completed": "任务结束", "victory": "战斗结束",
    "kill_monster": "击杀", "crit_monster": "暴击", "crit_hero": "被暴击",
    "heal": "治疗", "buff": "增益", "debuff": "减益",
    "stress_dot_applied": "压力侵蚀", "afflicted": "精神崩溃", "virtue": "显现美德",
    "deaths_door": "濒死", "death": "阵亡", "loot": "拾取", "trap": "陷阱",
    "torchlight_out": "火把熄灭", "torchlight_full": "火把炽盛",
    "camp": "扎营", "recruit_hero": "招募", "town_visit_start": "返回城镇",
    "upgrade_building": "升级建筑", "enter_building": "进入建筑",
    "battle_retreat_fail": "撤退失败",
    # 以前没映射的（不补的话卡里会原样冒出英文 entry_type）
    "combat_start": "遭遇战开始", "wave_transition": "下一波敌人",
    "obstacle": "路上有障碍", "hunger_starve": "饥饿",
    "inventory_full": "背包满了", "kill_hero": "同伴倒下",
    "change_monster_class": "怪物异变", "dismiss_hero": "遣散同伴",
    "quest_end_not_completed": "任务未完成", "enter_hallway": "进入走廊",
    "half_health_half_stress": "半血半压",
}


def first(v):
    return v[0] if isinstance(v, list) else (v or "")


BAD_NAMES = {"nullptr", "None", "null", "", "None_", "###"}
CORPSE_WORDS = ("残骸", "尸骸", "尸体", "骸骨堆")

# 物品 id 的类目前缀：日志里掉落行写全了（heirloom-crest），任务结算行只写
# 裸 id（crest），而本地化键一律带前缀（str_inventory_title_heirloomcrest）。
# 裸 id 查不到时按这个顺序补前缀再查。
ITEM_PREFIXES = ("heirloom", "supply", "quest_item", "gem", "estate", "trinket")

# mod 没给单位写名字（没汉化 / 只有英文 / 根本没写）时的占位显示名。
# 不编号（"未具名敌人 1/2"读起来像名字）；裸 id 和英文原名只进日志，不上卡。
UNNAMED_ENEMY = "未具名敌人"            # 通用兜底
UNNAMED_ENEMY_ONE = "那个敌人"          # 本场战斗只有一种未具名敌人
UNNAMED_ENEMY_MANY = "未具名的敌人之一"  # 本场战斗有两种以上


def has_cjk(s):
    """显示名里有没有汉字：没有就说明这不是中文名（是裸 id 或英文原名）。"""
    return bool(re.search(r"[\u3400-\u9fff]", s or ""))


def is_corpse(cls):
    """尸体单位：类名含 corpse（含 corpse_sword 这类 mod 变体）。"""
    return "corpse" in (cls or "").lower()


def safe_name(n):
    # mod 的单位名偶尔是数字 id，这里统一按字符串处理（不然 .strip() 会抛）
    n = n if isinstance(n, str) else ("" if n is None else str(n))
    return "无名之影" if n.strip() in BAD_NAMES else n


def _txt(v):
    """把可能不是字符串的字段转成字符串。

    存档里 mod 的地牢 / 任务 id 有时是整数（如 dungeon_type=17418668、
    quest=657224992），直接塞进 " · ".join() 会抛
    `TypeError: sequence item 0: expected str instance, int found` ——
    整个进程就崩在出文那一行。所有拼字符串的地方都先过这一道。
    """
    if v is None:
        return ""
    return v if isinstance(v, str) else str(v)


def _nice_id_name(v):
    """id 查不到名字时的兜底：`###warrens` 这类还能当名字用，
    纯数字的 mod 哈希 id 对人没有意义，宁可空着（不编、也不拿数字凑）。"""
    v = _txt(v)
    return "" if v.isdigit() else v


MARKUP_RE = re.compile(r"\{[^{}]*\}")      # {colour_start|xxx}、{?hero_names}
PLACEHOLDER_RE = re.compile(r"[¤¦]+")        # 目标位置占位符


def clean_markup(s):
    """去掉游戏文本里的富文本标记：{colour_start|MaiGreen}、{colour_end}、{?hero_names} 等。"""
    if not s:
        return s
    return PLACEHOLDER_RE.sub("", MARKUP_RE.sub("", s)).strip()


def fix_mojibake(s):
    """部分 mod 的本地化文件编码存错，会出现「鐤戞儜」这类乱码，尝试救回。"""
    if not s:
        return s
    marker = set("鐤戞儜鍓嶆柟浣犱滑鎴戜竴")
    if sum(1 for ch in s if ch in marker) >= 2:
        try:
            return s.encode("gbk", errors="strict").decode("utf-8", errors="strict")
        except Exception:
            return s
    return s


def load_json_tolerant(path):
    """读取 JSON，容忍手写配置常见的尾逗号。"""
    raw = open(path, encoding="utf-8").read()
    try:
        return json.loads(raw)
    except Exception:
        fixed = re.sub(r",\s*([}\]])", r"\1", raw)
        try:
            data = json.loads(fixed)
            print("[提示] %s 有多余的逗号，已自动忽略（建议改掉）。" % os.path.basename(path))
            return data
        except Exception as e:
            print("[配置错误] %s 不是合法 JSON：%s" % (path, e))
            raise


# ------------------------------------------------------------------ 解析器
_SENT_RE = re.compile(r"[^。！？…\n]*[。！？…]+|[^。！？…\n]+$")


def _clip_recap(text, per=150):
    """把一段旁白压成「开头几句 + 结尾一句」，只在句末断开。"""
    s = " ".join((text or "").split())
    if len(s) <= per:
        return s
    parts = [p for p in _SENT_RE.findall(s) if p.strip()]
    if len(parts) < 2:
        return s[:per]
    head, i = "", 0
    while i < len(parts) and len(head) < per * 0.6:
        head += parts[i]
        i += 1
    tail, j = "", len(parts)
    while j > i and len(tail) < per * 0.3:
        j -= 1
        tail = parts[j] + tail
    if j <= i:
        return head
    return head.rstrip() + "……" + tail.lstrip()


def _as_float(v):
    """游戏把 float 存成 32 位位模式（1120403456 → 100.0），也可能直接给 float。"""
    if isinstance(v, float):
        return v
    if isinstance(v, int):
        try:
            return struct.unpack("<f", struct.pack("<I", v & 0xFFFFFFFF))[0]
        except Exception:
            return None
    return None


# 存档 buff_group 里的 stat_sub_type → 中文（对应本地化的
# buff_stat_tooltip_combat_stat_* 那批键）
STAT_SUB_CN = {
    "attack_rating": "精准", "crit_chance": "暴击率",
    "damage_low": "伤害", "damage_high": "伤害",
    "defense_rating": "闪避", "protection_rating": "防御",
    "max_hp": "最大生命", "speed_rating": "速度",
    "stun_chance": "眩晕几率", "bleed_chance": "流血几率",
    "blight_chance": "腐蚀几率", "move_chance": "位移几率",
    "debuff_chance": "减益几率", "stress_dmg": "压力伤害",
    "hp_dodge": "闪避", "riposte_on_hit_chance": "反击几率",
    "riposte_on_miss_chance": "反击几率",
}


# 任务类型 → 这一趟要做什么（raid_instance.type）
GOAL_CN = {
    "explore": "把这层地牢探到底",
    "explore_farm": "在农庄里一路推进",
    "kill_boss": "找到并击杀这一层的头目",
    "gather": "把指定的东西带回来",
    "cleanse": "清除这一层的污染",
    "wave": "在无尽波次里尽可能撑得久",
    "inventory_activate": "用任务道具完成目标",
}


def strip_markdown(text):
    """去掉模型自作主张加的标题与加粗标记。

    覆盖窗是纯文本，`## 夜归` 和 `**强调**` 会原样显示成符号。
    只处理行首标题与成对的星号/下划线，不改动正文词句。
    """
    if not text:
        return text
    out = []
    for line in text.splitlines():
        t = line.strip()
        if re.match(r"^#{1,6}\s*", t):        # 整行都是标题：直接丢掉
            continue
        out.append(line)
    txt = "\n".join(out).strip()
    txt = re.sub(r"\*\*(.+?)\*\*", r"\1", txt)
    txt = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"\1", txt)
    return txt.strip()


