# -*- coding: utf-8 -*-
"""覆盖窗本体：建窗、排版、逐字动画、置顶、拖拽。

（从 overlay.py 拆出）
"""
import os
import re
import json
import time
import threading
import traceback
import tkinter as tk
from tkinter import font as tkfont

from ov_common import *      # noqa: F401,F403


class OverlayView:
# 旁白全文都留着，一个字都不删；开销与总字数无关（见 _build_text_layer 的注释）。
    LINE_GAP = 3                   # 行距：字号行高之外再多几个像素

    def __init__(self, cfg_path):
        # 覆盖窗日志也每次换一份，旧的那份留 .prev
        try:
            import housekeeping
            housekeeping.rotate_overlay_log(OUT)
        except Exception:
            pass
        self.cfg_path = cfg_path
        self.cfg = dict(DEFAULT)
        self.cfg_mtime = 0
        self.load_cfg(force=True)

        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.cfg["bg"])
        self.root.attributes("-alpha", self.cfg["bg_alpha"])

        self.dialogs = []          # 自己开的设置窗口，编辑模式只清这些
        self.wins = {}             # 页名 → 窗口：同一页只留一个
        self._top_state = None     # 旁白层当前是否置顶（None=还没同步过）
        self.editing = False
        self._drag = None
        self._rs = None

        # 旁白缓冲：全文保留（_buf 只增不减），_lines 是排好版的行，
        # _partial 是最后那行还没排满的残行
        self._buf, self._lines, self._partial = "", [], ""
        # 每个字一个 Canvas item：_char_items[i][k] 是第 i 行第 k 个字，
        # _char_born[i][k] 是它的出生时间（逐字模式用）
        self._char_items, self._row_texts, self._rows = [], [], 0
        self._char_born, self._partial_born = [], []
        # 整行模式用：一行一个出生时间，整行一起由暗到亮（不逐字）
        self._row_born, self._partial_row_born = [], 0.0
        self._anim_mode = "line" if self.cfg.get("anim_mode") == "line" else "char"
        self._last_append = 0.0
        self._job_relayout = None

        self._build_text_layer()

        self.hint = tk.Label(self.root, text="点右上角齿轮打开设置",
                             bg=self.cfg["bg"], fg="#8b887a",
                             font=("Microsoft YaHei", 8))

        self.apply_geometry()
        self.root.after(30, self.setup_windows)
        self.root.after(1500, self.maybe_onboard)

        self.offset = None            # None = 首轮 poll 时才对齐（见 poll）
        self.queue = ""
        self.typing = False
        self._lines = getattr(self, "_lines", [])
        self._anim_job = None
        self.last_change = time.time()
        self._started_at = time.time()
        self._next_line_at = 0.0     # 下一行最早什么时候放（一秒一行）
        self.root.after(180, self.poll)

    # ---------------- 配置
    def load_cfg(self, force=False):
        if not os.path.exists(self.cfg_path):
            if force:
                json.dump(DEFAULT, open(self.cfg_path, "w", encoding="utf-8"),
                          ensure_ascii=False, indent=1)
            return
        m = os.path.getmtime(self.cfg_path)
        if not force and m == self.cfg_mtime:
            return
        self.cfg_mtime = m
        try:
            cfg = json.load(open(self.cfg_path, encoding="utf-8"))
            self.cfg.update({k: v for k, v in cfg.items() if k in DEFAULT})
        except Exception as e:
            print(tr("[警告] 配置读取失败：%s") % e)

    def save_geometry(self):
        try:
            raw = {}
            if os.path.exists(self.cfg_path):
                raw = json.load(open(self.cfg_path, encoding="utf-8"))
            raw.update({"x": self.cfg["x"], "y": self.cfg["y"],
                        "width": self.cfg["width"], "height": self.cfg["height"],
                        "bg_alpha": self.cfg["bg_alpha"],
                        "text_alpha": self.cfg["text_alpha"],
                        "size": int(self.cfg.get("size", 17)),
                        "anim_mode": "line" if self.cfg.get("anim_mode") == "line" else "char",
                        "force_topmost": bool(self.cfg.get("force_topmost", True)),
                        "hint_seen": bool(self.cfg.get("hint_seen"))})
            json.dump(raw, open(self.cfg_path, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
            self.cfg_mtime = os.path.getmtime(self.cfg_path)
            print(tr("[配置] 位置 %s,%s 尺寸 %sx%s 已保存") %
                  (self.cfg["x"], self.cfg["y"], self.cfg["width"], self.cfg["height"]))
        except Exception as e:
            print(tr("[警告] 保存失败：%s") % e)

    def apply_hint(self):
        """一行小提示：进过一次设置之后就不再显示。"""
        try:
            if self.cfg.get("hint_seen"):
                self.hint.place_forget()
            else:
                self.hint.place(x=9, rely=1.0, y=-3, anchor="sw")
                self.hint.lift()
        except Exception:
            pass

    def apply_geometry(self):
        c = self.cfg
        self.root.geometry("%dx%d+%d+%d" % (c["width"], c["height"], c["x"], c["y"]))
        self.apply_hint()
        pad = c["padding"]
        # 文字列右边给控制栏让出一条：栏宽 + 贴边 4 + 与文字留 12
        inset = self._rail_width() + RAIL_MARGIN + 12
        self.txt_win.geometry("%dx%d+%d+%d" % (
            max(40, c["width"] - pad - inset), max(30, c["height"] - 2 * pad),
            c["x"] + pad, c["y"] + pad))
        self._place_rail()
        # 宽度变了要重新折行：拖拽时 Configure 连发，攒 120ms 再排一次
        self._queue_relayout()

    # ---------------- 置顶
    def _overlay_wins(self):
        """三层窗口：底板、文字、右侧控制栏（齿轮是栏里的第一格）。"""
        return [w for w in (self.root, getattr(self, "txt_win", None),
                            getattr(self, "rail", None)) if self._alive(w)]

    def _settings_open(self):
        """有没有设置窗正开着（设置台、提示词、世界知识……都算）。"""
        for w in list(self.dialogs):
            if not self._alive(w):
                continue
            try:
                if w.state() != "withdrawn":
                    return True
            except Exception:
                pass
        return False

    def _z_order(self):
        """从下往上：旁白三层 → 设置窗（先开的在下，后开的在上）。"""
        seq = list(self._overlay_wins())
        for w in list(self.dialogs):
            if not self._alive(w):
                continue
            try:
                if w.state() == "withdrawn":
                    continue
            except Exception:
                pass
            seq.append(w)
        return seq

    def _sync_topmost(self, force=False):
        """旁白三层常驻置顶；设置窗开着时压在旁白层之上，后开的压先开的。

        0.2.3 那版是「有设置窗就把旁白层降下来」，但设置窗自己也不置顶，
        结果两边一起沉到游戏 / 浏览器下面，而它们又不在任务栏里，
        只能靠再点一次按钮叫回来。现在的规则：

          旁白三层  永远置顶（受「旁白窗置顶」开关控制）
          设置窗    打开期间也置顶，并且排在旁白层上面
          Z 序      SetWindowPos 是「后调用的在上」，所以先压旁白层，
                    再按开窗顺序压设置窗 —— 顺序本身就是层级

        用户正在操作我们某个窗口时不重排：那会打断输入，还会把父窗盖回子窗上。
        """
        on = bool(self.cfg.get("force_topmost", True))
        seq = self._z_order()
        overlay = self._overlay_wins()

        if not force:
            try:
                fg = _user32.GetForegroundWindow()
            except Exception:
                fg = 0
            if fg and any(window_handle(w) == fg for w in seq):
                return
            if not on and not self._settings_open() and getattr(self, "_top_state", None) is False:
                return                   # 已经全降下来了，不必每 2 秒再 SetWindowPos 一次

        for w in seq:
            top = on if w in overlay else True
            try:
                w.attributes("-topmost", bool(top))
            except Exception:
                pass
            force_topmost(w, bool(top))
        self._top_state = on

    def _raise_dialog(self, win):
        """把某个设置窗排到最上：先移到队尾，再整组按序重压。"""
        try:
            self.dialogs.remove(win)
        except ValueError:
            pass
        self.dialogs.append(win)
        self._sync_topmost(force=True)
        try:
            win.lift()
            T.raise_win(win)
        except Exception:
            pass

    def set_force_topmost(self, on):
        """开关「始终置顶」：只作用于旁白三层窗口，并写回 overlay.json。"""
        self.cfg["force_topmost"] = bool(on)
        self._top_state = None           # 强制重新同步一次
        # 点开关时前台就是设置窗，普通同步会直接返回 → 必须 force
        self._sync_topmost(force=True)
        self.save_geometry()
        print(tr("[覆盖窗] 始终置顶 %s") % ("开启" if on else "关闭"))

    def keep_on_top(self):
        """每 2 秒重新压一次 Z 序（只压旁白窗，不碰设置窗）。

        游戏切全屏、换分辨率、别的置顶窗口闪一下，都会把「置顶」标志顶掉，
        掉了之后 Tk 自己不会补。定时重设是目前不往游戏里注入 DLL、
        又能在无边框全屏下稳定压住的做法。
        """
        if self.cfg.get("force_topmost", True):
            self._sync_topmost()
        try:
            self.root.after(2000, self.keep_on_top)
        except Exception:
            pass

    def _build_text_layer(self):
        """文字层单独一个窗口（键控色抠底）。销毁后可以重建。

        这里用的是 Canvas 自绘、不是 tk.Text：Text 每次插入都要把整段内容重排，
        实测 1500 字时插入一次 + see() 要 130ms、3000 字 400ms、6000 字 1.2 秒，
        想"不限制字数"就一定会卡死。改成自己按宽度折行、只画窗口里那几行之后，
        开销就跟总字数无关了（每拍 1~2ms），全文一律保留、不做任何截断。
        """
        self.txt_win = tk.Toplevel(self.root)
        self.txt_win.overrideredirect(True)
        self.txt_win.attributes("-topmost", True)
        self.txt_win.configure(bg=KEY_COLOR)
        try:
            self.txt_win.attributes("-transparentcolor", KEY_COLOR)
        except Exception:
            pass
        try:
            self.txt_win.attributes("-alpha", self.cfg["text_alpha"])
        except Exception:
            pass
        self._sync_font()
        self.text = tk.Canvas(self.txt_win, bd=0, highlightthickness=0,
                              bg=KEY_COLOR, cursor="arrow")
        self.text.pack(fill="both", expand=True)
        self._char_items, self._row_texts, self._rows = [], [], 0
        self._char_born, self._partial_born = [], []
        self._last_append = 0.0
        self.apply_geometry()
        self._relayout()               # 缓冲里已有的文字（如重建之前收到的）立刻补画

    # ---------------- 文字排版（Canvas 版）

    def _sync_font(self):
        """按当前配置重建字体对象（字号滑条 / overlay.json 改动都走这里）。"""
        size = max(8, min(48, int(self.cfg.get("size", 17))))
        self.cfg["size"] = size
        self.f = tkfont.Font(family=self.cfg.get("font", "Microsoft YaHei"), size=size)
        self._wcache = {}              # 单字宽度缓存：换字体/字号就作废

    def _char_w(self, ch):
        w = self._wcache.get(ch)
        if w is None:
            w = self._wcache[ch] = self.f.measure(ch)
        return w

    def _text_area(self):
        """文字区实际宽高（窗口还没映射时按配置算）。"""
        c = self.cfg
        try:
            w, h = self.text.winfo_width(), self.text.winfo_height()
        except Exception:
            w = h = 0
        if w < 60 or h < 40:
            pad = c["padding"]
            w = max(40, c["width"] - pad - (self._rail_width() + RAIL_MARGIN + 12))
            h = max(30, c["height"] - 2 * pad)
        return w, h

    def _wrap_into(self, text, max_w, out):
        """把 text 按宽度折行追加到 out，返回最后那行没排满的残行。

        中日文按字断行；碰到英文/数字尽量整词断（比如英雄名、mod 名）。
        """
        cur, w = "", 0.0
        for ch in text:
            if ch == "\r":             # CRLF 的 \r 直接丢掉，免得每行尾巴多一个空位
                continue
            if ch == "\n":
                if cur:                # 空行不占位：连续换行只当一次
                    out.append(cur)
                cur, w = "", 0.0
                continue
            cw = self._char_w(ch)
            if cur and w + cw > max_w:
                if ch.isascii() and ch.isalnum() and cur[-1:].isascii() and cur[-1:].isalnum():
                    sp = cur.rfind(" ")
                    if 0 < sp and len(cur) - sp <= 16:
                        out.append(cur[:sp])
                        cur = cur[sp + 1:]
                    else:
                        out.append(cur)
                        cur = ""
                else:
                    out.append(cur)
                    cur = ""
                w = self.f.measure(cur) if cur else 0.0
            cur += ch
            w += cw
        return cur

    def _append_text(self, chunk):
        """追加一小段并重画。全文都留着（self._buf 只增不减）。

        两种渐入模式各自只记一种出生时间，绝不叠加：
          char  每个字一个出生时间，_render 让它在新字自己的 CHAR_ANIM_SEC 里变亮
          line  一行一个出生时间，整行在 LINE_ANIM_SEC 里一起变亮
        """
        if not chunk:
            return
        self._buf += chunk
        w, _ = self._text_area()
        old_partial = self._partial
        old_pb = list(self._partial_born)
        before = len(self._lines)
        self._partial = self._wrap_into(old_partial + chunk, max(40, w - 2),
                                        self._lines)
        now = time.time()
        added = self._lines[before:]

        # 整行时间两种模式都维护（切模式时不用重排整段）
        self._row_born.extend([now] * len(added))
        del self._row_born[len(self._lines):]
        while len(self._row_born) < len(self._lines):
            self._row_born.append(0.0)

        if self._anim_mode == "line":
            # 整行模式：新出现的完整行整行一起渐入；行内的字不再逐个重播。
            # 残行只在"第一次出现"时记一次，之后往里塞字不重置 ——
            # 否则每来一个字这行就重新亮一遍。
            if self._partial and not old_partial:
                self._partial_row_born = now
            elif not self._partial:
                self._partial_row_born = 0.0
        else:
            # 逐字模式：把「老残行 + 这一批新字」按字符切给新行。
            # 换行那一刻这行里绝大多数字早就渐入完了，只有这一批新到的字
            # 才该从 now 开始；以前整行一律记 now，于是收尾时整行又亮一遍。
            src = old_partial + chunk
            srcb = old_pb + [now] * len(chunk)
            pos = 0
            for ln in added:
                j = src.find(ln, pos) if ln else -1
                if j >= 0:
                    borns = srcb[j:j + len(ln)]
                    if len(borns) < len(ln):
                        borns += [0.0] * (len(ln) - len(borns))
                    pos = j + len(ln)
                else:
                    borns = [0.0] * len(ln)   # 对不上就当"早画完了"，宁可不动
                self._char_born.append(borns)
            del self._char_born[len(self._lines):]
            while len(self._char_born) < len(self._lines):
                self._char_born.append([0.0] * len(self._lines[len(self._char_born)]))
            # 残行：长度会变，沿用老时间、只给新字记 now
            j = src.find(self._partial, pos) if self._partial else -1
            if j >= 0:
                pb = srcb[j:j + len(self._partial)]
                if len(pb) < len(self._partial):
                    pb += [now] * (len(self._partial) - len(pb))
            else:
                pb = [now] * len(self._partial)
            self._partial_born = pb
            if self._partial and not old_partial:
                self._partial_row_born = now
            elif not self._partial:
                self._partial_row_born = 0.0

        self._last_append = now
        self._render()
        self._start_anim()

    def _start_anim(self):
        """有字还在渐入就起一个 16ms 的重绘循环（≈60fps）。"""
        if getattr(self, "_anim_job", None):
            return
        try:
            self._anim_job = self.root.after(16, self._anim_tick)
        except Exception:
            self._anim_job = None

    def _anim_tick(self):
        self._anim_job = None
        self._render()
        # 字还在陆续到达时循环就继续；停手一个淡入时长后自然结束
        if time.time() - getattr(self, "_last_append", 0) < max(
                CHAR_ANIM_SEC, LINE_ANIM_SEC) + 0.06:
            try:
                self._anim_job = self.root.after(16, self._anim_tick)
            except Exception:
                self._anim_job = None

    def _relayout(self):
        """宽度 / 字号变了：按当前设置把整段重排一遍（防抖后调用）。"""
        self._job_relayout = None
        if not self._alive(getattr(self, "text", None)):
            return
        w, _ = self._text_area()
        self._lines = []
        self._partial = self._wrap_into(self._buf, max(40, w - 2), self._lines)
        # 重排后老内容不再重放动画：出生时间全设 0（按"早已完成"处理）
        self._char_born = [[0] * len(ln) for ln in self._lines]
        self._partial_born = [0] * len(self._partial)
        self._row_born = [0.0] * len(self._lines)
        self._partial_row_born = 0.0
        self._char_items, self._row_texts, self._rows = [], [], 0
        try:
            self.text.delete("all")
        except tk.TclError:
            return
        self._render()

    def _queue_relayout(self, delay=120):
        """改窗口尺寸时 Configure 会连发几十次，攒一下再重排。"""
        job = getattr(self, "_job_relayout", None)
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        try:
            self._job_relayout = self.root.after(delay, self._relayout)
        except Exception:
            self._job_relayout = None

    def _render(self):
        """把窗口里放得下的最后几行画出来。

        每个字一个 Canvas item：新字在 CHAR_ANIM_SEC 里由暗到亮
        （Canvas 没有透明度，用颜色插值近似）。画完的字保持正文色，
        不再重画 —— 开销只跟「可见行数 × 每行字数」有关，跟全文长度无关。
        """
        cv = self.text
        if not self._alive(cv):
            return
        try:
            h = cv.winfo_height()
        except tk.TclError:
            return
        ls = max(8, int(self.f.metrics("linespace"))) + self.LINE_GAP
        if h <= 20:
            return
        rows = max(1, int(h // ls))
        lines = self._lines
        if self._partial:
            lines = lines + [self._partial]
        tail = lines[-rows:]
        if tail != self._row_texts:
            old = self._row_texts
            self._row_texts = list(tail)
            if not self._sync_char_items(tail, ls, old):
                return
        if not self._char_items:
            return

        now = time.time()
        fg = self.cfg["fg"]
        base = len(lines) - len(tail)
        line_mode = self._anim_mode == "line"
        for i, ln in enumerate(tail):
            items = self._char_items[i] if i < len(self._char_items) else []
            if not items:
                continue
            if line_mode:
                # 整行一个出生时间：整行同一个颜色一起变亮，行内不逐字
                b = (self._row_born[base + i]
                     if 0 <= base + i < len(self._row_born)
                     else self._partial_row_born)
                t = (now - b) / LINE_ANIM_SEC if b else 2.0
                if t < 1.0:
                    e = 1 - (1 - max(0.0, t)) ** 3      # 末尾减速
                    try:
                        tone = T._lerp(KEY_COLOR, fg, 0.08 + 0.92 * e)
                        for k in range(min(len(ln), len(items))):
                            cv.itemconfigure(items[k], fill=tone)
                    except tk.TclError:
                        return
                continue
            if 0 <= base + i < len(self._char_born):
                borns = self._char_born[base + i]
            else:
                borns = self._partial_born
            for k in range(min(len(ln), len(items))):
                b = borns[k] if k < len(borns) else 0
                t = (now - b) / CHAR_ANIM_SEC if b else 2.0
                if t < 1.0:
                    e = 1 - (1 - max(0.0, t)) ** 3      # 末尾减速
                    try:
                        cv.itemconfigure(
                            items[k],
                            fill=T._lerp(KEY_COLOR, fg, 0.08 + 0.92 * e))
                    except tk.TclError:
                        return

    def _sync_char_items(self, tail, ls, old):
        """让每行的字 items 跟上 tail：只重建真正变了的那几行。

        打字时每来一个字只有最后一行变，重建一行三十来个 item 大约 3ms，
        远小于 22ms 的吐字间隔；行数变了（滚动）才整屏重来。
        """
        if len(old) != len(tail):
            self._char_items = []
            try:
                self.text.delete("all")
            except tk.TclError:
                return False
            for i, ln in enumerate(tail):
                self._rebuild_row(i, ln, ls)
            return True
        for i, ln in enumerate(tail):
            if i >= len(old) or ln != old[i]:
                self._rebuild_row(i, ln, ls)
        return True

    def _rebuild_row(self, i, ln, ls):
        """重建第 i 行的字 items：删掉旧的，按字宽重新摆。"""
        cv = self.text
        while len(self._char_items) <= i:
            self._char_items.append([])
        for it in self._char_items[i]:
            try:
                cv.delete(it)
            except tk.TclError:
                pass
        row, x = [], 0.0
        try:
            for ch in ln:
                row.append(cv.create_text(x, i * ls, text=ch, anchor="nw",
                                          fill=self.cfg["fg"], font=self.f))
                x += self.f.measure(ch)
        except tk.TclError:
            row = []
        self._char_items[i] = row

    def set_anim_mode(self, mode):
        """切换文字动画：char = 打字机逐字淡入，line = 整行一次淡入。

        两者互斥 —— 切到哪个就只跑哪个，绝不叠加。已经显示过的旧内容会重排
        一遍（出生时间清零），不会因为切换而重播。
        """
        mode = "line" if str(mode) == "line" else "char"
        if mode == self._anim_mode:
            return
        self._anim_mode = mode
        self.cfg["anim_mode"] = mode
        self._relayout()
        self.save_geometry()
        print(tr("[覆盖窗] 文字动画：%s")
              % ("整行渐入" if mode == "line" else "逐字渐入"))

    def set_font_size(self, size, defer=True):
        """字号滑条：立即生效（重排 + 重画），写回文件由 save() 负责。

        拖动时 command 会被连发几十次，每次都整段重排会很顿：攒 140ms 再排。
        """
        size = int(round(float(size)))
        if size == int(self.cfg.get("size", 17)):
            return
        self.cfg["size"] = size
        self._sync_font()
        if defer:
            self._queue_relayout(140)
        else:
            self._relayout()

    def ensure_text_layer(self):
        """文字层没了就重建，别让程序看起来还活着却不出字。"""
        if self._alive(getattr(self, "text", None)):
            return True
        try:
            self._build_text_layer()
            apply_exstyle(self.txt_win, True)
            print("[覆盖窗] 文字层已重建")
            return True
        except Exception as e:
            print(tr("[覆盖窗] 文字层重建失败：%s") % e)
            return False

    # ---------------- 右侧控制栏（退出 / 完成 / 拖动 / 缩放）
    def _rail_width(self):
        # 平时是「齿轮 + ×」两格并排
        return RAIL_W_EDIT if self.editing else RAIL_W_IDLE * 2

    def _rail_metrics(self):
        """控制栏的宽高、每一项的行位，以及分隔线的 y（没有就是 None）。

        第一行永远是「齿轮 + ×」两格并排（齿轮在 × 左边，同一个样式）；
        进入编辑后在下面竖排：完成 → 拖动 → 缩放。窗口压得很矮时收掉分隔线。
        每项是 (key, text, y, h, x, w)。
        """
        if not self.editing:
            w = RAIL_W_IDLE * 2
            return w, 24, [("gear", "", 0, 24, 0, RAIL_W_IDLE),
                           ("close", "×", 0, 24, RAIL_W_IDLE, RAIL_W_IDLE)], None
        compact = self.cfg["height"] < 150
        bh = 22 if compact else 26
        w = RAIL_W_EDIT
        half = w // 2
        rows, y = [], 0
        rows.append(("gear", "", y, bh, 0, half))
        rows.append(("close", "×", y, bh, half, w - half))
        y += bh
        sep = None
        if not compact:
            sep = y + 3               # 给金色分隔线留出空档
            y += 9
        for key, text in (("done", "完成"), ("move", "拖动"), ("resize", "缩放")):
            rows.append((key, text, y, bh, 0, w))
            y += bh
        return w, y, rows, sep

    def _build_rail(self):
        """控制栏是单独一个小窗口。

        主窗和文字层都是"点击穿透"（WS_EX_TRANSPARENT），上面的按钮点不到，
        所以控制栏必须自己开窗：带 NOACTIVATE（不抢焦点），但不带 TRANSPARENT（能点）。
        """
        self.rail = tk.Toplevel(self.root)
        self.rail.overrideredirect(True)
        self.rail.attributes("-topmost", True)
        self.rail.configure(bg=RAIL_EDGE)          # 底板一像素金线 → 描边
        self.rail_body = tk.Frame(self.rail, bg=RAIL_BG, bd=0, highlightthickness=0)
        self.rail_body.pack(fill="both", expand=True, padx=1, pady=1)
        self._style_rail()
        # Toplevel 的 HWND 是懒创建的：刚建好就设样式会落空（点一下还会抢走
        # 游戏焦点），所以映射之后再补一次。
        try:
            self.rail.after(90, self._style_rail)
        except Exception:
            pass
        self._populate_rail()
        self.rail.lift()

    def _rail_alpha(self):
        """平时完全跟随文字透明度；编辑时兜一个 0.7 的下限，按钮才看得清。"""
        a = float(self.cfg.get("text_alpha", 0.95))
        return max(a, 0.7) if self.editing else a

    def _style_rail(self):
        """透明度 + 扩展样式一起设。

        Tk 改 -alpha 时会照它自己缓存的那份样式重写 exstyle，把 NOACTIVATE
        冲掉 —— 结果就是点一下控制栏、焦点从游戏跳走。所以每设一次 alpha
        都得把扩样样式补回来，顺序不能反。
        """
        try:
            self.rail.attributes("-alpha", self._rail_alpha())
        except Exception:
            pass
        apply_exstyle(self.rail, False)

    def _restyle_layers(self):
        """透明度滑块拉动后调用：同样得把三层的扩展样式补回来。"""
        try:
            apply_exstyle(self.root,
                          False if self.editing else self.cfg["click_through"])
            apply_exstyle(self.txt_win, True)
        except Exception:
            pass
        if self._alive(getattr(self, "rail", None)):
            self._style_rail()

    def _populate_rail(self):
        """按当前模式重排内容。切换编辑前后、缩放结束后各调一次。"""
        if not self._alive(getattr(self, "rail", None)):
            return
        try:
            for ch in self.rail_body.winfo_children():
                ch.destroy()
            w, h, rows, sep = self._rail_metrics()
            h = max(24, min(h, self.cfg["height"] - 2 * RAIL_MARGIN))
            self.rail_body.pack_propagate(False)
            self.rail_body.configure(width=w, height=h)
            self._style_rail()
            if sep is not None:
                tk.Frame(self.rail_body, bg=RAIL_EDGE, bd=0, highlightthickness=0
                         ).place(x=9, y=sep, width=max(6, w - 18), height=1)
            for key, text, y, bh, bx, bw in rows:
                if y >= h:
                    continue
                self._rail_btn(key, text, y, min(bh, h - y), bw, bx)
            self._place_rail()
            self.rail.lift()
        except Exception as e:
            print(tr("[覆盖窗] 控制栏重排失败：%s") % e)

    def _place_rail(self):
        """贴在窗口右侧：与上边距 4、与右边距 4，永远压在最上层。"""
        if not self._alive(getattr(self, "rail", None)):
            return
        c = self.cfg
        w, h, _, _ = self._rail_metrics()
        h = max(24, min(h, c["height"] - 2 * RAIL_MARGIN))
        try:
            self.rail.geometry("%dx%d+%d+%d" % (
                w + 2, h + 2,
                c["x"] + c["width"] - w - RAIL_MARGIN, c["y"] + RAIL_MARGIN))
        except Exception:
            pass

    def _rail_btn(self, key, text, y, h, w, x=0):
        """一格按钮：深炭底、悬停亮起；「完成」用暖金底表示这是收尾动作。

        「齿轮」那格不写字，画一个 T.gear 图标；配色与 × 完全一致
        （常态象牙白、悬停参考红），看起来就是同一排里的两枚按钮。
        """
        big = key == "close"
        is_icon = key == "gear"
        base_bg = RAIL_DONE_BG if key == "done" else RAIL_BG
        base_fg = (RAIL_DONE_FG if key == "done"
                   else RAIL_CLOSE if (big or is_icon) else RAIL_INK)
        hover_bg = RAIL_DONE_HOVER if key == "done" else RAIL_HOVER
        hover_fg = RAIL_CLOSE_HOVER if (big or is_icon) else RAIL_INK_ON
        cur = {"move": "fleur", "resize": "size_nw_se"}.get(key, "hand2")

        # 每格左右内缩 3、上下留 1，读起来像几枚独立的按钮，而不是一条色带
        bw, bh = max(8, w - 6), max(6, h - 2)
        f = tk.Frame(self.rail_body, bg=base_bg, bd=0, highlightthickness=0,
                     cursor=cur)
        f.place(x=x + 3, y=y + 1, width=bw, height=bh)

        if is_icon:
            cv = tk.Canvas(f, width=bw, height=bh, bg=base_bg, bd=0,
                           highlightthickness=0, cursor=cur)
            cv.place(x=0, y=0)

            def paint(bg, fg):
                f.configure(bg=bg)
                cv.configure(bg=bg)
                cv.delete("all")
                T.gear(cv, bw // 2, bh // 2, min(9, bh // 2 - 1), fg, bg)

            paint(base_bg, base_fg)
            widgets = (f, cv)
        else:
            lb = tk.Label(f, text=text, bg=base_bg, fg=base_fg,
                          font=("Microsoft YaHei", 13 if big else 9,
                                "bold" if big else "normal"),
                          cursor=cur)
            lb.place(relx=0.5, rely=0.5, anchor="center")

            def paint(bg, fg):
                f.configure(bg=bg)
                lb.configure(bg=bg, fg=fg)

            widgets = (f, lb)

        act = {"close": self.quit_app, "done": self.toggle_edit,
               "gear": self.open_prompt_editor}.get(key)
        for wdg in widgets:
            wdg.bind("<Enter>", lambda e: paint(hover_bg, hover_fg))
            wdg.bind("<Leave>", lambda e: paint(base_bg, base_fg))
            if act is not None:
                wdg.bind("<Button-1>", lambda e, a=act: a())
            elif key == "move":
                wdg.bind("<Button-1>", self._drag_begin)
                wdg.bind("<B1-Motion>", self._drag_move)
                wdg.bind("<ButtonRelease-1>", self._drag_end)
            elif key == "resize":
                wdg.bind("<Button-1>", self._rs_begin)
                wdg.bind("<B1-Motion>", self._rs_move)
                wdg.bind("<ButtonRelease-1>", self._rs_end)

    def quit_app(self):
        """关闭整个工具：给解析器留一个退出标记，然后自己退出。"""
        try:
            with open(os.path.join(OUT, ".quit"), "w",
                      encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S"))
            print("[覆盖窗] 收到关闭请求，正在退出")
            sys.stdout.flush()
        except Exception:
            pass
        for w in (getattr(self, "rail", None), getattr(self, "txt_win", None),
                  self.root):
            try:
                if w is not None and w.winfo_exists():
                    w.destroy()
            except Exception:
                pass
        try:
            self.root.quit()
        except Exception:
            pass
        os._exit(0)              # 还有后台线程（日志/HTTP）在跑，直接收掉

    def setup_windows(self):
        apply_exstyle(self.root, self.cfg["click_through"])
        apply_exstyle(self.txt_win, True)
        self._build_rail()
        self.apply_geometry()        # 建好之后再摆一次位置（创建时还没这个窗口）
        # 窗口第一次映射后 Tk 会把它摆回 0,0，延迟一次再定住
        self.root.after(150, self.apply_geometry)
        self.txt_win.lift()
        self.rail.lift()
        self.bind_drag()
        # 置顶看门狗：游戏切全屏、别的置顶程序闪一下都可能把置顶顶掉
        self.root.after(1200, self.keep_on_top)

    # ---------------- 拖动 / 缩放
    def _drag_begin(self, e):
        if self.editing:
            self._drag = (e.x_root, e.y_root, self.cfg["x"], self.cfg["y"])

    def _drag_move(self, e):
        if not self.editing or not self._drag:
            return
        self.cfg["x"] = self._drag[2] + (e.x_root - self._drag[0])
        self.cfg["y"] = self._drag[3] + (e.y_root - self._drag[1])
        self.apply_geometry()

    def _drag_end(self, e):
        if self.editing and self._drag:
            self._drag = None
            self.save_geometry()

    def _rs_begin(self, e):
        self._rs = (e.x_root, e.y_root, self.cfg["width"], self.cfg["height"])

    def _rs_move(self, e):
        if not self._rs:
            return
        self.cfg["width"] = max(160, self._rs[2] + (e.x_root - self._rs[0]))
        self.cfg["height"] = max(80, self._rs[3] + (e.y_root - self._rs[1]))
        self.apply_geometry()

    def _rs_end(self, e):
        if self._rs:
            self._rs = None
            self.save_geometry()
            self._populate_rail()    # 高度跨过紧凑阈值时重排一次

    def bind_drag(self):
        # 编辑模式下，窗口任意空白处按住也能拖，不必非得抓着「拖动」
        self.root.bind("<Button-1>", self._drag_begin)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.bind("<ButtonRelease-1>", self._drag_end)

    def toggle_edit(self):
        self.editing = not self.editing
        if self.editing:
            apply_exstyle(self.root, False)
            print("[编辑] 拖「拖动」移动窗口，拖「缩放」改大小，点「完成」退出")
        else:
            apply_exstyle(self.root, self.cfg["click_through"])
            self.save_geometry()
            print("[编辑] 已退出，鼠标恢复穿透")
        self._populate_rail()
        self.apply_geometry()

    def enter_edit_mode(self):
        """从设置面板进入拖动/缩放模式。

        只关自己开过的设置窗 —— 以前按 winfo_class 扫 Toplevel，会把
        self.txt_win（文字层）一起销毁，之后打字就报 invalid command name。
        """
        for w in list(self.dialogs):
            try:
                if w.winfo_exists():
                    w.destroy()
            except Exception:
                pass
        self.dialogs = [w for w in self.dialogs if self._alive(w)]
        self.wins = {k: v for k, v in self.wins.items() if self._alive(v)}
        if not self.editing:
            self.toggle_edit()

    def _alive(self, w):
        try:
            return bool(w) and bool(w.winfo_exists())
        except Exception:
            return False

    def maybe_onboard(self):
        """第一次跑、还没填 key 的时候，直接把设置台弹出来。"""
        try:
            uv = self.load_user_cfg()
            if uv.get("api_key"):
                return
            if self.cfg.get("onboarded"):
                return
            self.cfg["onboarded"] = True
            self.save_geometry()
            self.open_prompt_editor()
        except Exception:
            pass

    # ---------------- 设置窗：同一个页面只留一个

    def poll(self):
        """每 160ms 一拍：只处理旁白文本。

        单独一条 after 链，内部抛异常也只在日志里留痕，不会把刷新断掉。
        """
        try:
            self._poll_once()
        except Exception:
            # 一次异常不该让 after 链断掉：断了以后旁白就再也不刷新了
            traceback.print_exc()
        try:
            self.root.after(160, self.poll)
        except Exception:
            pass

    def _poll_once(self):
        self.load_cfg()
        # 手改 overlay.json 里的字号也能跟上（滑条改的中途不会走这条：值已经一致）
        try:
            if int(self.cfg.get("size", 17)) != int(self.f.cget("size")):
                self._sync_font()
                self._queue_relayout(0)
        except Exception:
            pass
        path = self.cfg["text_file"]
        if not os.path.isabs(path):
            path = os.path.join(DATA, path)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if self.offset is None:
            # 首轮：文件如果早于本次启动（>10 秒没动过），那就是上一次会话留下的旁白，
            # 直接跳到末尾 —— 否则会把昨晚整场的内容从头重播一遍（逐字，几十秒停不下来）。
            try:
                stale = os.path.getmtime(path) < self._started_at - 10
            except OSError:
                stale = True
            self.offset = size if stale else 0
            if stale and size:
                print(tr("[覆盖窗] 跳过上一次遗留的旁白（%d 字节）") % size)
        if size < self.offset:
            # 文件被重写 / 被 dd_scribe 清空：跟到新末尾，别倒回去重读
            self.offset = size
        if size > self.offset:
            with open(path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
            self.queue += chunk.decode("utf-8", errors="replace")
            self.last_change = time.time()
            if len(self.queue) > 6000:
                # 一次追进来太多（文件被整段重写）：只留最后一段，
                # 否则逐字播放会把窗口占住好几分钟，看起来像"停不下来"
                print(tr("[覆盖窗] 积压 %d 字，只播放最后 3000 字") % len(self.queue))
                self.queue = self.queue[-3000:]
            if self._alive(self.root) and self.root.state() == "withdrawn":
                self.root.deiconify()
                if self._alive(self.txt_win):
                    self.txt_win.deiconify()

        if self.queue and not self.typing:
            # 打字机：一个字一个字出来，每个字自己 0.3 秒由暗到亮
            self.typing = True
            self.type_next()

        if self.cfg["fade_after_sec"] > 0 and not self.queue:
            if time.time() - self.last_change > self.cfg["fade_after_sec"]:
                try:
                    if self._alive(self.root):
                        self.root.attributes("-alpha", 0.0)
                    if self._alive(self.txt_win):
                        self.txt_win.attributes("-alpha", 0.0)
                    self._faded = True
                except Exception:
                    pass
        elif getattr(self, "_faded", False):
            self._unfade()

    def _unfade(self):
        """从淡出状态回来。以前只设 0 不设回，开了淡出就再也看不见 —— 顺手修掉。"""
        self._faded = False
        try:
            if self._alive(self.root):
                self.root.attributes("-alpha", self.cfg["bg_alpha"])
            if self._alive(self.txt_win):
                self.txt_win.attributes("-alpha", self.cfg["text_alpha"])
        except Exception:
            pass

    def type_next(self):
        if not self.queue:
            self.typing = False
            return
        if not self._alive(self.text):
            if not self.ensure_text_layer():
                self.typing = False
                return

        if self._anim_mode == "line":
            # 整行模式：一次放一整行，行内不再逐字 —— 整行出现后自己整行渐入。
            # 两种动画只在各自的模式里跑，不会「打完一遍再亮一遍」。
            i = self.queue.find("\n")
            n = (i + 1) if i >= 0 else len(self.queue)
            n = max(1, min(n, 240))
            chunk, self.queue = self.queue[:n], self.queue[n:]
            try:
                self._append_text(chunk)
            except tk.TclError:
                self.typing = False
                return
            # 行与行之间留出与逐字模式相当的时间（约一行四十来字）
            delay = max(1, int(self.cfg["char_delay_ms"])) * len(chunk)
            self.root.after(max(60, min(delay, 1200)), self.type_next)
            return

        # 一次吐一小段：正常逐字，积压变多时成段推进（字仍然是一个个出来的）
        q = len(self.queue)
        if q < 60:
            n = 1
        elif q < 200:
            n = 2
        elif q < 500:
            n = 3
        else:
            n = 5
        chunk, self.queue = self.queue[:n], self.queue[n:]
        try:
            self._append_text(chunk)
        except tk.TclError:
            # 窗口在打字途中被关掉（退出、切进程）：安静收尾
            self.typing = False
            return
        delay = max(1, int(self.cfg["char_delay_ms"]))
        last = chunk[-1]
        if last in "。！？…\n":
            delay *= 9
        elif last in "，、；：":
            delay *= 4
        self.root.after(delay, self.type_next)


