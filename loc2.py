"""Darkest Dungeon 的 .loc2 本地化文件读取。

格式完全由文件结构反推得到（未引用任何第三方实现）。全部整数小端：

    偏移 0    u32  T2    索引表位置
    偏移 4    u32  VT    值表位置
    偏移 8    u32  POOL  字符串池位置
    12 .. 4108           4096 字节的块描述区，查表用不到，跳过
    4108      ...        索引表：n = (T2-4108)//12 条，每条 12 字节
                             (u32 hash, u32 序号, u32 恒为 1)
                          按 hash 升序 → 可以二分
    T2        ...        值表目录：n 条 × 8 字节 (u32 值下标, u32 标志)
    VT        ...        值表：m = (POOL-VT)//12 条 × 12 字节
                             (u32 池内字节偏移, u32 长度含结尾 \\0, u32 256)
    POOL      ...        UTF-8、以 \\0 结尾的字符串池

键名不落盘，只存 32 位哈希：h = (h * 53 + utf8 字节) & 0xFFFFFFFF。

读取方式：read(path) 返回 {hash: 文本}，查询时用 hash_key(键名) 去取。
"""

import re
import struct

ENTRY_BASE = 4108            # 索引表固定起点（12 字节头 + 4096 字节块描述区）
ENTRY_SIZE = 12
DIR_SIZE = 8
VAL_SIZE = 12

# 颜色标记：`<c>` 后面跟 6 个字节的颜色码，彩色文字一直持续到 `</c>`。
# 那 6 个字节不保证是合法 UTF-8（实测有 \x80、\x7f），所以必须在字节层面
# 先剥掉再解码，否则会解出替换字符。
_COLOR_OPEN_RE = re.compile(rb"<c>.{6}", re.S)
_COLOR_CLOSE = b"</c>"
_COLOR_OPEN_TEXT_RE = re.compile(r"<c>.{6}", re.S)
_TAG_RE = re.compile(r"\{[^{}]*\}")
_PLACEHOLDER_RE = re.compile(r"[¤¦]+")


def hash_key(key):
    """游戏里把「字符串键」折成 32 位哈希的算法。"""
    h = 0
    for b in key.encode("utf-8"):
        h = (h * 53 + b) & 0xFFFFFFFF
    return h


def clean(text):
    """去掉颜色标记、{colour_start|…} 之类的富文本标签。"""
    if not text:
        return text
    text = text.replace("</c>", "")
    text = _COLOR_OPEN_TEXT_RE.sub("", text)
    return _PLACEHOLDER_RE.sub("", _TAG_RE.sub("", text)).strip()


def _u32(buf, pos):
    return struct.unpack_from("<I", buf, pos)[0]


def read_map(path):
    """读一个 .loc2，返回 {hash: 文本}。

    结构对不上（旧版 .loc、被截断、根本不是这个格式）时返回 None，
    由调用方决定怎么兜底，不抛异常。
    """
    try:
        buf = open(path, "rb").read()
    except OSError:
        return None
    if len(buf) < ENTRY_BASE + ENTRY_SIZE:
        return None

    t2, vt, pool_at = _u32(buf, 0), _u32(buf, 4), _u32(buf, 8)
    if not (ENTRY_BASE <= t2 <= vt <= pool_at <= len(buf)):
        return None
    if (t2 - ENTRY_BASE) % ENTRY_SIZE:
        return None
    n = (t2 - ENTRY_BASE) // ENTRY_SIZE
    nval = (pool_at - vt) // VAL_SIZE
    # 三段必须严丝合缝地接在一起，否则不是这个格式
    if t2 + n * DIR_SIZE != vt or vt + nval * VAL_SIZE != pool_at:
        return None

    pool = buf[pool_at:]
    out = {}
    for i in range(n):
        vidx = _u32(buf, t2 + i * DIR_SIZE)
        if vidx >= nval:
            continue
        vpos = vt + vidx * VAL_SIZE
        off, ln = _u32(buf, vpos), _u32(buf, vpos + 4)
        if ln < 1 or off + ln > len(pool):
            continue
        raw = pool[off:off + ln - 1]
        if b"<c>" in raw:
            raw = _COLOR_OPEN_RE.sub(b"", raw.replace(_COLOR_CLOSE, b""))
        try:
            out[_u32(buf, ENTRY_BASE + i * ENTRY_SIZE)] = raw.decode("utf-8")
        except UnicodeDecodeError:
            out[_u32(buf, ENTRY_BASE + i * ENTRY_SIZE)] = raw.decode("utf-8", "replace")
    return out


LANGS = ("schinese", "english", "brazilian", "czech", "french", "german",
         "italian", "japanese", "koreana", "polish", "russian", "spanish",
         "tchinese", "portuguese", "turkish", "ukrainian")


def lang_of(path):
    """`EosHitomi_schinese.loc2` → schinese；`english.loc2` → english。"""
    stem = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if stem.endswith(".loc2"):
        stem = stem[:-5]
    low = stem.lower()
    for ln in LANGS:
        if low == ln or low.endswith("_" + ln):
            return ln
    return ""


def read_pref(paths, lang="schinese", fallback="english"):
    """按给定顺序读一批 .loc2，返回 (语言表, 英文兜底表)。

    后读的覆盖先读的（和游戏加载顺序一致）。
    """
    zh, en = {}, {}
    for p in paths:
        m = read_map(p)
        if not m:
            continue
        ln = lang_of(p)
        if ln == lang:
            zh.update(m)
        elif ln == fallback:
            en.update(m)
        elif not ln:
            # 没写语言后缀的按其内容当主语言
            zh.update(m)
    return zh, en
