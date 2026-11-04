# -*- coding: utf-8 -*-
"""覆盖窗的各个页面：设置台、路径、世界知识、提示词、调试、日志导出。

（从 overlay.py 拆出）
"""
import os
import re
import json
import time
import threading
import traceback
import urllib.error
import urllib.request
import tkinter as tk
from tkinter import font as tkfont

from ov_common import *      # noqa: F401,F403


class OverlayPages:
    def _reuse(self, key):
        """这一页已经开着就抬到最前，返回 True（调用方直接 return）。

        以前每点一次按钮就新开一个窗口，能同时开出三四个「设置」互相压着，
        改动在各自的内存副本里，保存时互相覆盖。现在一页一窗，重复点只是置顶。
        """
        w = self.wins.get(key)
        if not self._alive(w):
            self.wins.pop(key, None)
            return False
        try:
            if w.state() == "withdrawn":
                w.deiconify()
            self._sync_topmost()         # 重排一次：关掉的那个窗口可能还占着队尾
            self._flash_front(w)
            print(tr("[窗口] 「%s」已经开着，抬到最前") % (w.title() or key))
        except Exception:
            pass
        return True

    def _own(self, key, win):
        """登记一个自建的设置窗。

        设置窗登记进 dialogs 后，由 _sync_topmost 按「旁白三层 → 设置窗（旧→新）」
        的顺序统一重压：它排在旁白层之上，后开的排在先开的之上，全程都置顶。
        """
        self.wins[key] = win
        self.dialogs.append(win)
        # 先藏起来：Toplevel 默认是白底，而这几十个控件要建几十毫秒，
        # 这期间露出来的就是一块白窗 —— 用户看到的就是"闪一下白"。
        # after(0) 排在本轮事件处理末尾：那时控件已经建完，再显示。
        try:
            win.withdraw()
        except Exception:
            pass
        self._sync_topmost()
        try:
            win.bind("<Destroy>", lambda e, w=win: self._on_dialog_destroy(e, w), add="+")
        except Exception:
            pass
        try:
            win.after(0, lambda w=win: self._reveal_dialog(w))
        except Exception:
            pass
        return win

    def _reveal_dialog(self, win):
        """构建完成后才把设置窗露出来：deiconify → 排版 → 顶到最前。"""
        if not self._alive(win):
            return
        try:
            win.deiconify()
            win.update_idletasks()      # 先把首帧画出来
        except Exception:
            return
        # 无边框窗口默认不在任务栏，压下去就找不回来；这里给它一个入口
        show_in_taskbar(win, True)
        self._sync_topmost(force=True)
        # 置顶 + 抢焦点放到下一拍：focus_force 会等窗口激活，
        # 放在显示路径上会把"见到窗口"这件事拖后 200~300ms。
        try:
            win.after(20, lambda w=win: self._flash_front(w))
        except Exception:
            pass

    def _flash_front(self, win):
        """把刚打开（或重复点开）的设置窗排到最上，并让它拿到焦点。

        设置窗开着期间一直是置顶的（见 _sync_topmost），层级按开窗顺序排：
        旁白三层 < 先开的设置窗 < 后开的设置窗。这里做两件事：
        把它挪到队尾（最新 = 最上），按序重压一遍，再抢焦点。
        """
        self._raise_dialog(win)
        try:
            win.focus_force()
        except Exception:
            pass

    def _on_dialog_destroy(self, e, w):
        """最后一个设置窗关掉后，把旁白窗的置顶还回去。"""
        if e.widget is not w:
            return
        try:
            self.root.after(80, self._sync_topmost)
        except Exception:
            pass

    # ---------------- 路径设置
    def open_paths(self):
        """让玩家把「游戏 / 存档 / 工坊 / mod」四个目录对上。

        为什么需要手动：游戏可能装在任意盘、可能不是 Steam 版（就没有 userdata
        和 workshop），也可能把 mod 放在别处。自动探测覆盖大多数情况，剩下的
        用这个窗口指一下就好，结果写进 paths.json，下次启动直接读。
        """
        if self._reuse("paths"):
            return
        try:
            import paths as paths_mod
        except Exception as e:
            print(tr("[路径] paths.py 读不到：%s") % e)
            return

        ui = T.ui()
        cur = paths_mod.resolve()

        win = tk.Toplevel(self.root)
        win.title("DarkestTalk · 路径")
        win.configure(bg=ui["bg"])
        win.geometry("%dx%d+%d+%d" % (820 + 2 * T.PAD, 400 + 2 * T.PAD, max(20, self.cfg["x"] - 40),
                                        max(20, self.cfg["y"] + 30)))
        win.resizable(False, False)
        T.shell(win, "DarkestTalk · 路径", win.destroy, 820 + 2 * T.PAD, 400 + 2 * T.PAD)
        body = T.content(win, 820, 366)
        self._own("paths", win)
        self.make_editable(body)

        tk.Label(body, text="这四个目录决定工具能不能读到游戏数据。留空=自动探测；改完保存，重启工具后生效。",
                 bg=ui["bg"], fg=ui["dim"], font=T.body(9)
                 ).place(x=16, y=12)

        rows = [("game", "游戏目录", "里面有 DarkestDungeon.exe / app.log"),
                ("save", "存档目录", "profile_0，里面有 persist.game.json"),
                ("workshop", "创意工坊", "steamapps\\workshop\\content\\262060（非 Steam 版留空）"),
                ("mods", "本地 mod", "一般是 <游戏目录>\\mods")]

        entries = {}
        y = 44
        for key, label, tip in rows:
            tk.Label(body, text=label, bg=ui["bg"], fg=ui["ink"],
                     font=T.body(10)).place(x=16, y=y + 4)
            e = T.entry(body, 110, y, 560, 26, cur.get(key) or "", T.mono(9))
            entries[key] = e
            tk.Label(body, text=tip, bg=ui["bg"], fg=ui["dim"],
                     font=T.body(8)).place(x=110, y=y + 27)

            def browse(k=key, ent=e):
                from tkinter import filedialog
                d = filedialog.askdirectory(initialdir=ent.get() or os.path.expanduser("~"),
                                            title="选择目录")
                if d:
                    ent.delete(0, "end")
                    ent.insert(0, os.path.normpath(d))
                    check()
            T.button(body, 678, y, 64, 26, "浏览…", browse, "plate", 9)
            y += 58
        # 设置台里的「存档选择」改档时，把这个窗口的输入框一起改掉
        self._paths_entries = entries

        status = tk.Label(body, text="", bg=ui["bg"], fg=ui["dim"], justify="left",
                          font=T.body(9))
        status.place(x=16, y=y + 6)

        def read_entries():
            return {k: e.get().strip() for k, e in entries.items()}

        def check(*_a):
            v = read_entries()
            bits = []
            if v["game"]:
                bits.append((tr("游戏目录") + ("✓" if paths_mod.looks_like_game(v["game"]) else "✗"),
                             paths_mod.looks_like_game(v["game"])))
            else:
                bits.append(("游戏目录：自动", None))
            if v["save"]:
                bits.append((tr("存档目录") + ("✓" if paths_mod.looks_like_save(v["save"]) else "✗"),
                             paths_mod.looks_like_save(v["save"])))
            else:
                bits.append(("存档目录：自动", None))
            bad = [t for t, ok in bits if ok is False]
            msg = "  ".join(t for t, _ in bits)
            if bad:
                msg += "\n打 ✗ 的目录里没有该有的文件，检查一下是不是选到了上一级。"
            status.config(text=msg, fg=T.CRIMSON_HI if bad else ui["dim"])
            return not bad

        def autodetect():
            r = paths_mod.resolve()
            for k, e in entries.items():
                e.delete(0, "end")
                if r.get(k):
                    e.insert(0, r[k])
            check()

        def save():
            if not check():
                return
            v = read_entries()
            try:
                paths_mod.save_json_config(v["game"], v["save"], v["workshop"], v["mods"])
            except Exception as e:
                status.config(text=tr("保存失败：%s") % e, fg=T.CRIMSON_HI)
                return
            status.config(text="已保存到 paths.json · 重启工具后生效", fg=T.GOLD)

        def btn(x, width, text, cmd, primary=False):
            T.button(body, x, y + 54, width, 30, text, cmd,
                     "red" if primary else "plate", 10)

        btn(16, 110, "自动检测", autodetect)
        btn(136, 110, "保存", save, primary=True)
        btn(256, 90, "关闭", win.destroy)
        tk.Label(body, text="非 Steam 版：工坊那行留空即可，本地 mod 仍然会读。",
                 bg=ui["bg"], fg=ui["dim"], font=T.body(8)
                 ).place(x=360, y=y + 60)

        check()
        win.lift()
        win.focus_force()
        win.bind("<Escape>", lambda e: win.destroy())

    # ---------------- 世界知识
    def open_knowledge(self):
        """世界知识：左边一条条列出来，点哪条就改哪条的介绍正文。

        标题与方括号里的关键词是拿去和存档 id 匹配的，只读；
        正文改动写进 knowledge_overrides.json（独立的覆盖层），
        重建知识库、换 mod 都不会把它冲掉。
        """
        if self._reuse("knowledge"):
            return
        base = os.path.join(DATA, "world", "default")
        try:
            import knowledge as KB
        except Exception:
            KB = None

        win = tk.Toplevel(self.root)
        win.title("DarkestTalk · 世界知识")
        self._own("knowledge", win)
        win.geometry("%dx%d+%d+%d" % (1024 + 2 * T.PAD, 758 + 2 * T.PAD,
                                      max(20, self.cfg["x"] - 160), self.cfg["y"] + 20))
        win.configure(bg=T.BG)
        T.shell(win, "DarkestTalk · 世界知识", win.destroy,
                1024 + 2 * T.PAD, 758 + 2 * T.PAD)
        body = T.content(win, 1024, 700)
        try:
            for w in (self.root, win):
                w.update_idletasks()
                h = ctypes.windll.user32.GetParent(w.winfo_id()) or w.winfo_id()
                st = ctypes.windll.user32.GetWindowLongW(h, GWL_EXSTYLE)
                ctypes.windll.user32.SetWindowLongW(h, GWL_EXSTYLE, st & ~WS_EX_NOACTIVATE)
        except Exception:
            pass

        # 顶部：这份库是什么时候、按本机多少个 mod 生成的
        head = "由已安装 mod 的本地化生成 · ★ 表示被 mod 覆盖过的译名"
        try:
            man = json.load(open(os.path.join(base, "manifest.json"), encoding="utf-8"))
            head = tr("本机生成于 %s · %s 个 mod · ★ 表示被 mod 覆盖过的译名") % (
                str(man.get("built_at") or "")[5:16] or "?", man.get("mod_count") or 0)
        except Exception:
            pass
        tk.Label(body, text=head, bg=T.BG, fg=T.INK,
                 font=T.body(10), anchor="w").place(x=16, y=6, width=690)

        count = tk.Label(body, text="", bg=T.BG, fg=T.DIM,
                         font=T.body(9), anchor="e")
        count.place(x=680, y=8, width=328)

        # 搜索框 + 分类（用 StringVar 跟踪，输入法/粘贴都能触发）
        e_search = T.entry(body, 16, 34, 300, 26)
        qvar = tk.StringVar()
        e_search.configure(textvariable=qvar)
        state = {"kind": "all", "q": ""}
        KINDS = [("all", "全部"), ("heroes", "英雄"), ("diseases", "疾病"),
                 ("monsters", "敌人"), ("items", "物品"), ("trinkets", "饰品")]
        kind_btns = []

        def paint_kinds():
            for b, k in kind_btns:
                b.set_kind("sel" if state["kind"] == k else "plate")

        for i, (k, label) in enumerate(KINDS):
            # 六个分类挤一行：起点左移、步长收紧，右端停在计数标签之前
            b = T.button(body, 318 + i * 60, 34, 56, 26, label, None, "plate", 9)
            def pick(kk=k):
                state["kind"] = kk
                paint_kinds()
                rebuild()
            b._cmd = pick
            kind_btns.append((b, k))
        paint_kinds()

        # 左：条目列表（带滚动条）
        lb = tk.Listbox(body, bg=T.PANEL, fg=T.INK, bd=0, highlightthickness=0,
                        activestyle="none", font=T.body(10),
                        exportselection=False,   # 不让别的控件抢走选中（见 current()）
                        selectbackground=T.CRIMSON, selectforeground=T.INK_HI)
        lb.place(x=16, y=72, width=320, height=488)
        sb = T.scroll(body, lb.yview)
        sb.place(x=338, y=72, width=11, height=488)
        lb.configure(yscrollcommand=sb.set)

        # 右：详情 / 编辑
        lb_title = tk.Label(body, text="", bg=T.BG, fg=T.INK, font=T.head(13),
                            anchor="w", justify="left")
        lb_title.place(x=360, y=70, width=648)
        lb_tags = tk.Label(body, text="", bg=T.BG, fg=T.DIM, font=T.body(9),
                           anchor="w", justify="left", wraplength=640)
        lb_tags.place(x=360, y=98, width=648)
        tk.Label(body, text="介绍正文（可改；标题与方括号关键词用于匹配存档，只读）",
                 bg=T.BG, fg=T.DIM, font=T.body(9), anchor="w"
                 ).place(x=360, y=124, width=648)
        txt = tk.Text(body, bg=T.PANEL, fg=T.INK, bd=0, insertbackground=T.INK,
                      wrap="word", font=T.body(10), padx=10, pady=8,
                      selectbackground="#4d0407", selectforeground=T.INK_HI)
        txt.place(x=360, y=148, width=632, height=412)
        sb2 = T.scroll(body, txt.yview)
        sb2.place(x=994, y=148, width=11, height=412)
        txt.configure(yscrollcommand=sb2.set)

        status = tk.Label(body, text="", bg=T.BG, fg=T.DIM,
                          font=T.body(9), anchor="w")
        status.place(x=360, y=614, width=648)

        items, view = [], []
        cur = {"key": None, "idx": None, "dirty": False}

        def row_text(it):
            mark = "✎ " if it.get("edited") else ""
            t = it["title"]
            if len(t) > 18:
                t = t[:18] + "…"
            tag = it["tags"][0] if it["tags"] else ""
            return "%s%s  [%s]" % (mark, t, tag)

        def rebuild(keep=None):
            q = state["q"].strip().lower()
            kind = state["kind"]
            view.clear()
            for i, it in enumerate(items):
                if kind != "all" and it["kind"] != kind:
                    continue
                if q and q not in (it["title"] + " " + " ".join(it["tags"]) + " "
                                   + it["body"]).lower():
                    continue
                view.append(i)
                if len(view) >= 1200:
                    break
            lb.delete(0, "end")
            for i in view:
                lb.insert("end", row_text(items[i]))
            n_all = len(items)
            if len(view) >= 1200:
                count.config(text=tr("共 %d 条 · 仅显示前 1200 条") % n_all)
            else:
                count.config(text=tr("共 %d 条 · 当前 %d 条") % (n_all, len(view)))
            if keep:
                for row, i in enumerate(view):
                    if items[i]["key"] == keep:
                        lb.selection_clear(0, "end")
                        lb.selection_set(row)
                        lb.see(row)
                        break
            elif view:
                # 搜索/换分类之后自动选中第一条，右边立刻跟着换
                lb.selection_clear(0, "end")
                lb.selection_set(0)
                lb.see(0)
                show_item(items[view[0]], quiet=True)
            else:
                lb_title.config(text="")
                lb_tags.config(text="")
                txt.configure(state="normal")
                txt.delete("1.0", "end")
                txt.configure(state="disabled")

        def current():
            """当前要保存的条目。

            以 Listbox 的选中为准；选中被系统或别的控件清掉时（焦点切换、
            输入法取走 selection），退回 cur["key"] —— 也就是右边正文框里
            正在显示的那一条。否则「打字后点保存」会静默失败。
            """
            sel = lb.curselection()
            if sel and sel[0] < len(view):
                return items[view[sel[0]]]
            if cur["key"]:
                for it in items:
                    if it["key"] == cur["key"]:
                        return it
            return None

        def show_item(it, quiet=False):
            cur["key"] = it["key"]
            cur["dirty"] = False
            lb_title.config(text=it["title"])
            lb_tags.config(text=tr("关键词（只读）：%s") % "、".join(it["tags"]))
            txt.configure(state="normal")
            txt.delete("1.0", "end")
            txt.insert("1.0", it["body"])
            txt.mark_set("insert", "1.0")       # 光标回到开头，点一下就能改
            if not quiet:
                status.config(text=tr("已编辑过 · 点「还原」可回到自动生成")
                              if it.get("edited") else "", fg=T.DIM)

        def save_current(silent=False, it=None):
            it = it or current()
            if it is None:
                if not silent:
                    status.config(text=tr("先在左边选一条，再保存"), fg=T.GOLD)
                return
            if KB is None:
                if not silent:
                    status.config(text=tr("knowledge 模块不可用，只能查看"), fg="#d4232a")
                return
            # Listbox 的选中如果掉过，保存前补回来，界面上也别让它看起来"没选中"
            if not lb.curselection():
                for row, i in enumerate(view):
                    if items[i]["key"] == it["key"]:
                        lb.selection_set(row)
                        lb.see(row)
                        break
            body_txt = txt.get("1.0", "end-1c").strip()
            try:
                if body_txt:
                    KB.save_override(base, it["key"], body_txt, it["title"])
                    it["body"] = body_txt
                    it["edited"] = True
                    t = it["title"]
                    if len(t) > 14:
                        t = t[:14] + "…"
                    msg = tr("已保存「%s」· 重建知识库也不会丢") % t
                    # 只刷新这一行的行首标记，不重建列表（否则会丢掉刚点的选中项）。
                    # delete/insert 会触发 <<ListboxSelect>>，临时解绑，免得回调又把
                    # 正文重设一遍（光标会跳回开头）。
                    lb.unbind("<<ListboxSelect>>")
                    try:
                        for row, i in enumerate(view):
                            if items[i]["key"] == it["key"]:
                                lb.delete(row)
                                lb.insert(row, row_text(items[i]))
                                lb.selection_set(row)   # delete 会清掉选中，补回来
                                break
                    finally:
                        lb.bind("<<ListboxSelect>>", on_select)
                    cur["dirty"] = False
                else:
                    KB.drop_override(base, it["key"])
                    msg = tr("正文为空 → 已恢复自动生成")
                    reload_all(keep=it["key"], quiet=True)
                if not silent:
                    status.config(text=msg, fg=T.GOLD)
            except Exception as e:
                status.config(text=tr("保存失败：%s") % e, fg="#d4232a")

        def restore_current():
            it = current()
            if it is None or KB is None:
                return
            try:
                KB.drop_override(base, it["key"])
                reload_all(keep=it["key"], quiet=True)
                status.config(text=tr("已还原为自动生成的内容"), fg=T.INK)
            except Exception as e:
                status.config(text=tr("还原失败：%s") % e, fg="#d4232a")

        def reload_all(keep=None, quiet=False):
            nonlocal items
            items = KB.load_items(base) if KB else []
            rebuild(keep=keep)
            if keep:
                for row, i in enumerate(view):
                    if items[i]["key"] == keep:
                        lb.selection_clear(0, "end")
                        lb.selection_set(row)
                        show_item(items[i], quiet=quiet)
                        break

        def on_select(_evt=None):
            it = current()
            if it is None:
                return          # 选中被清空：保持正文框原样，等用户重新点一条
            # 切走前先把上一条存了。不看 dirty 标记，直接比文本 ——
            # 输入法上屏、粘贴、鼠标删除都不一定触发 KeyRelease。
            prev = next((x for x in items if x["key"] == cur["key"]), None) \
                if cur["key"] else None
            if prev is not None and prev["key"] != it["key"]:
                now = txt.get("1.0", "end-1c").strip()
                if now != (prev["body"] or "").strip():
                    save_current(silent=True, it=prev)
            show_item(it)

        def on_edit(_evt=None):
            cur["dirty"] = True

        def on_search(*_a):
            job = getattr(on_search, "job", None)
            if job:
                try:
                    win.after_cancel(job)
                except Exception:
                    pass
            def fire():
                state["q"] = qvar.get()
                rebuild()
            on_search.job = win.after(180, fire)

        lb.bind("<<ListboxSelect>>", on_select)
        txt.bind("<KeyRelease>", on_edit)
        qvar.trace_add("write", on_search)

        T.button(body, 360, 574, 120, 30, "保存", lambda: save_current(), "red", 10)
        T.button(body, 488, 574, 140, 30, "还原为自动生成", restore_current, "plate", 9)
        T.button(body, 636, 574, 116, 30, "打开文件夹",
                 lambda: os.startfile(base), "plate", 9)
        T.button(body, 888, 574, 100, 30, "关闭", win.destroy, "ghost", 10)

        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Control-s>", lambda e: save_current())

        if KB is None:
            status.config(text=tr("knowledge 模块不可用，只能查看"), fg="#d4232a")
        reload_all()
        if view:
            lb.selection_set(0)
            show_item(items[view[0]])
        else:
            txt.configure(state="normal")
            txt.insert("1.0", tr("还没有生成知识库。首次启动会自动按你启用的 mod 建一次。"))
            txt.configure(state="disabled")

        win.lift()
        win.focus_force()

    # ---------------- 提示词编辑
    # ---------------- 配置读写（各编辑器共用）
    def user_cfg_path(self):
        return os.path.join(DATA, "config.json")

    def load_user_cfg(self):
        p = self.user_cfg_path()
        try:
            raw = open(p, encoding="utf-8").read()
        except Exception:
            return {}                         # 没文件 → 空配置，正常
        try:
            return json.loads(raw)
        except Exception:
            pass
        try:
            raw2 = open(p, encoding="gbk", errors="replace").read()
            return json.loads(raw2)           # 用户用记事本存成 GBK
        except Exception:
            pass
        try:
            return json.loads(re.sub(r",\s*([}\]])", r"\1", raw))   # 尾逗号
        except Exception:
            return {"__broken__": True}       # 真坏了：标记一下，两个编辑器顶部亮红灯

    def save_user_cfg(self, cfg):
        p = self.user_cfg_path()
        # 先备份：万一玩家的 config 里有我们没显示的键，不能让一次保存把它们抹掉
        if os.path.exists(p):
            try:
                import shutil
                shutil.copyfile(p, p + ".bak")
            except Exception:
                pass
        json.dump(cfg, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        # 读回验证：写坏了要立刻让用户知道，不能装没事
        back = json.load(open(p, encoding="utf-8"))
        for k in ("system_prompt", "world_bible", "api_key", "model"):
            if k in cfg and cfg[k] != back.get(k):
                raise IOError(tr("写盘校验失败：%s 没写进去") % k)
        return True

    def update_user_cfg(self, changes):
        """只改传进来的键。

        每次都重新读盘再写：窗口打开时拿的是一份副本，整份写回会把别的窗口
        （或热重载期间）刚写进去的内容冲掉。
        """
        cur = self.load_user_cfg()
        if not isinstance(cur, dict):
            cur = {}
        cur.pop("__broken__", None)
        cur.update(changes)
        self.save_user_cfg(cur)
        return cur

    def make_editable(self, win):
        """Tk 的子窗不继承主窗的 WS_EX_NOACTIVATE（已实测），所以不用碰窗口标志，
        只需要把它提到前面并给焦点。主窗保持不可激活 —— 不能抢游戏的焦点。"""
        try:
            win.update_idletasks()
            win.lift()
            win.focus_force()
        except Exception:
            pass

    # ---------------- 知识库状态
    def pack_summary(self):
        """(manifest 内容, 人话原因, 是否需要重建)。读不到也不抛异常。"""
        mf = os.path.join(DATA, "world", "default", "manifest.json")
        info = None
        if os.path.exists(mf):
            try:
                info = json.load(open(mf, encoding="utf-8"))
            except Exception:
                info = None
        try:
            import launch
            stale, why = launch.pack_status()
        except Exception as e:
            return info, tr("无法检查：%s") % e, True
        return info, why, bool(stale)

    def rebuild_pack(self):
        """重建映射库（会扫当前启用的 mod）。返回 (成功, 提示文字)。"""
        old = os.getcwd()
        try:
            os.chdir(HERE)
            import launch
            rc = launch.build_pack()
        except Exception as e:
            return False, tr("重建失败：%s") % e
        finally:
            try:
                os.chdir(old)
            except Exception:
                pass
        if rc != 0:
            return False, tr("重建失败（代码 %s），继续用旧库。详见 out/dd_scribe.log") % rc
        info, why, stale = self.pack_summary()
        if stale:
            return False, tr("重建完成但状态仍不对：%s") % why
        return True, tr("%s 个 mod · 建于 %s\n%s") % (info.get("mod_count", 0),
                                                info.get("built_at", "?"), why)

    # ---------------- 设置台
    def open_prompt_editor(self):
        if self._reuse("setup"):
            return
        if not self.cfg.get("hint_seen"):
            self.cfg["hint_seen"] = True
            self.apply_hint()
            self.save_geometry()
        ui = T.ui()
        cfg = self.load_user_cfg()
        win = tk.Toplevel(self.root)
        win.title(tr("%s · 设置") % APP_TITLE)
        self._own("setup", win)
        if cfg.get("__broken__"):
            tk.Label(body, text="⚠ config.json 解析失败（可能手改坏了），"
                     "现在按空配置显示；保存时会先备份到 config.json.bak",
                     bg="#2a0a0e", fg="#ebebd5", font=("Microsoft YaHei", 9)
                     ).place(x=16, y=14)
        win.geometry("%dx%d+%d+%d" % (900 + 2 * T.PAD, 624 + 2 * T.PAD, max(10, self.cfg["x"] + 40),
                                        max(10, self.cfg["y"] + 40)))
        win.configure(bg=ui["bg"])
        T.shell(win, tr("%s · 设置") % APP_TITLE, win.destroy, 900 + 2 * T.PAD, 624 + 2 * T.PAD)
        body = T.content(win, 900, 590)
        self.make_editable(win)
        def cap(x, y, t, fg=None, size=10):
            tk.Label(body, text=t, bg=ui["bg"], fg=fg or ui["ink"],
                     font=T.body(size)).place(x=x, y=y)

        def sect(x, y, t):
            T.header(body, x, y, t, width=886 - x)

        # ---- 开关按钮（开着=深红金边小牌，关着=暗灰，跟游戏里的 toggle 一个意思）
        def toggle(x, y, text, key, default=True, tip=""):
            on = bool(cfg.get(key, default))
            state = [on]
            b = T.button(body, x, y, 66, 26, "● 开" if on else "○ 关", None,
                         "red" if on else "plate", 9)

            def flip():
                state[0] = not state[0]
                b._text = "● 开" if state[0] else "○ 关"
                b.set_kind("red" if state[0] else "plate")

            b._cmd = flip
            tk.Label(body, text=text, bg=ui["bg"], fg=ui["ink"],
                     font=T.body(10)).place(x=x + 78, y=y + 3)
            if tip:
                tk.Label(body, text=tip, bg=ui["bg"], fg=ui["dim"],
                         font=T.body(8), anchor="w", justify="left",
                         wraplength=300).place(x=x + 78, y=y + 25, width=300)
            return state

        # ---- 分段按钮：选中的那格金线更亮、字变金
        # label_w：标签离按钮区左边多远（要和左栏的滑条对齐时改它）
        # fill_w ：整组分段铺满多宽（每格均分），不传就按文字宽度排
        def seg(x, y, label, key, opts, default, w=78, on_pick=None, init=None,
                label_w=172, fill_w=0):
            tk.Label(body, text=label, bg=ui["bg"], fg=ui["ink"],
                     font=T.body(10)).place(x=x - label_w, y=y + 5)
            state = [init if init is not None else cfg.get(key, default)]
            if not any(v == state[0] for _, v in opts):
                state[0] = default
            btns = []

            def paint():
                for b, v in btns:
                    b.set_kind("sel" if v == state[0] else "plate")

            def pick(v):
                state[0] = v
                paint()
                if on_pick:
                    on_pick(v)

            # 按文字实际宽度排：英文比中文长，固定 78px 会被截断
            try:
                fnt = tkfont.Font(font=T.body(9))
                widths = [max(w, fnt.measure(lab) + 20) for lab, _ in opts]
            except Exception:
                widths = [w] * len(opts)
            if fill_w:
                n = len(opts)
                widths = [max(40, (fill_w - 4 * (n - 1)) // n)] * n
            cx = x
            for i, (lab, val) in enumerate(opts):
                b = T.button(body, cx, y, widths[i], 28, lab, None, "plate", 9)
                b._cmd = (lambda v=val: pick(v))
                btns.append((b, val))
                cx += widths[i] + 4
            paint()
            return state

        # ---- 左栏：开关与节奏
        sect(24, 16, "① 开关")
        st_know = toggle(24, 44, "相关背景（队伍档案）", "knowledge_on", True,
                         "关掉后只发事实卡")
        st_tri = toggle(24, 92, "饰品名", "trinket_effects_on", True,
                        "只给名字；+15精准这类数值不发（会写成战报）")
        st_wb = toggle(24, 140, "世界观补充", "world_bible_on", True,
                       "内容点下面「世界观」写；这里只开关")
        st_curio = toggle(24, 188, "奇物互动", "curio_on", True,
                          "书堆、祭坛这类东西被翻动时单独出一段")

        sect(24, 236, "② 节奏")
        st_sal = seg(196, 260, "旁白密度", "salience",
                     [("沉默", 4.5), ("适中", 2.5), ("密集", 0.0)], 2.5)
        st_win = seg(196, 308, "回看几回合", "window",
                     [("1 回合", 1), ("2 回合", 2), ("3 回合", 3)], 2)
        st_emit = seg(196, 356, "每隔几回合", "emit_every",
                      [("每回合", 1), ("每 2 回合", 2), ("每 3 回合", 3)], 1)

        # ---- 右栏：覆盖窗外观（字数/温度不再暴露，走 config.json 的默认值）
        # 每行 44px（控件 30 + 间隔 14），五行正好在 236 之前收尾 ——
        # 和左栏 ① 的底边、右栏 ④ 的标题线对齐（见 ④ 处的 sect(486, 236)）。
        sect(486, 16, "③ 覆盖窗")
        tk.Label(body, text="底板不透明度", bg=ui["bg"], fg=ui["ink"],
                 font=T.body(10)).place(x=486, y=46)
        v_bg = T.slider(body, 590, 38, 300, 30,
                        float(self.cfg.get("bg_alpha", 0.42)))
        tk.Label(body, text="文字不透明度", bg=ui["bg"], fg=ui["ink"],
                 font=T.body(10)).place(x=486, y=86)
        v_txt = T.slider(body, 590, 78, 300, 30,
                         float(self.cfg.get("text_alpha", 0.95)))
        # 字号：拖动即时生效（重排一遍再重画），点「保存并生效」才写进 overlay.json
        tk.Label(body, text="输出字体大小", bg=ui["bg"], fg=ui["ink"],
                 font=T.body(10)).place(x=486, y=126)
        v_size = T.slider(body, 590, 118, 300, 30,
                          int(self.cfg.get("size", 17)),
                          command=self.set_font_size, fmt="%.0f", lo=10, hi=34)

        # 文字动画：两套互斥，选哪个就只跑哪个（点了立刻生效，不用等保存）。
        # 和上面三条滑条同一列、同样 300 宽，不再压到「④ 知识库」上。
        seg(590, 160, "文字动画", "anim_mode",
            [("逐字渐入", "char"), ("整行渐入", "line")], "char",
            on_pick=self.set_anim_mode, init=self._anim_mode,
            label_w=104, fill_w=300)

        # 置顶：游戏切全屏、别的置顶程序闪一下，都会把旁白窗的置顶顶掉；
        # 打开这个开关就每 2 秒重新压一次（立即生效，不用等「保存并生效」）
        v_top = [bool(self.cfg.get("force_topmost", True))]
        top_btn = T.button(body, 486, 198, 66, 26,
                           "● 开" if v_top[0] else "○ 关", None,
                           "red" if v_top[0] else "plate", 9)

        def flip_top():
            v_top[0] = not v_top[0]
            top_btn._text = "● 开" if v_top[0] else "○ 关"
            top_btn.set_kind("red" if v_top[0] else "plate")
            self.set_force_topmost(v_top[0])

        top_btn._cmd = flip_top
        tk.Label(body, text="旁白窗置顶", bg=ui["bg"], fg=ui["ink"],
                 font=T.body(10)).place(x=562, y=202)
        # 说明并到同一行，省掉原来那两行小字，③ 才收得进 236
        tk.Label(body, text="每 2 秒重压一次 · 设置页会压在其上",
                 bg=ui["bg"], fg=ui["dim"], font=T.body(8), anchor="w"
                 ).place(x=644, y=205, width=242)

        # ---- 接口
        sect(24, 396, "⑤ 接口")
        def entry(x, y, w, val, show=None):
            return T.entry(body, x, y, w, 26, val or "", show=show)

        cap(24, 428, "base_url", ui["dim"], 9)
        e_url = entry(96, 424, 300, cfg.get("base_url", "https://api.deepseek.com"))
        cap(410, 428, "model", ui["dim"], 9)
        e_model = entry(458, 424, 150, cfg.get("model", "deepseek-chat"))
        cap(24, 464, "api_key", ui["dim"], 9)
        # 密钥按星号显示：截图发出去也不会把 key 带出去
        e_key = entry(96, 460, 512, cfg.get("api_key", ""), show="*")

        status = tk.Label(body, text="改完点「保存并生效」，1–2 秒后主程序自动重载",
                          bg=ui["bg"], fg=ui["dim"], font=("Microsoft YaHei", 9))
        status.place(x=24, y=500)

        def test_api():
            url = (e_url.get().strip().rstrip("/") + "/chat/completions")
            key = e_key.get().strip()
            model = e_model.get().strip()
            if not key:
                status.config(text="没填 api_key", fg="#d4232a")
                return
            status.config(text=tr("正在测试 %s …") % model, fg=ui["dim"])

            def run():
                body = json.dumps({"model": model,
                                   "messages": [{"role": "user", "content": "回复：1"}],
                                   "max_tokens": 16, "stream": False}).encode()
                req = urllib.request.Request(url, data=body, headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + key})
                try:
                    t0 = time.time()
                    with urllib.request.urlopen(req, timeout=40) as r:
                        d = json.loads(r.read().decode("utf-8"))
                    dt = time.time() - t0
                    msg = (d["choices"][0]["message"].get("content") or "").strip()
                    if msg:
                        out = (tr("连接正常 · %.1f 秒 · 返回「%s」") % (dt, msg[:12]), "#a9b58f")
                    else:
                        out = ("接口通了但正文为空——多半是推理型模型（如 *-reasoner/flash），"
                               "换成 deepseek-chat 之类", "#cfc9ae")
                except urllib.error.HTTPError as e:
                    out = ("HTTP %s：%s" % (e.code, e.read().decode("utf-8", "replace")[:80]),
                           "#d4232a")
                except Exception as e:
                    out = (tr("失败：%s") % str(e)[:80], "#d4232a")
                win.after(0, lambda: status.config(text=out[0], fg=out[1]))

            threading.Thread(target=run, daemon=True).start()

        def save():
            # 以磁盘上的最新内容为底：别的编辑器刚写的东西不能被这个窗口的陈旧副本抹掉
            disk = self.load_user_cfg() or {}
            merged = dict(disk)
            for k, v in cfg.items():          # 只补上磁盘没有的键（例如 _说明）
                if k not in merged and not k.startswith("_"):
                    merged[k] = v
            merged.pop("__broken__", None)
            merged["knowledge_on"] = bool(st_know[0])
            merged["trinket_effects_on"] = bool(st_tri[0])
            merged["world_bible_on"] = bool(st_wb[0])
            merged["curio_on"] = bool(st_curio[0])
            merged["salience"] = float(st_sal[0])
            merged["window"] = int(st_win[0])
            merged["emit_every"] = int(st_emit[0])
            merged["base_url"] = e_url.get().strip() or "https://api.deepseek.com"
            merged["api_key"] = e_key.get().strip()
            merged["model"] = e_model.get().strip() or "deepseek-chat"
            merged.setdefault("system_prompt", "")
            try:
                self.save_user_cfg(merged)
            except Exception as e:
                status.config(text=tr("保存 config 失败：%s") % e, fg="#d4232a")
                return
            # 覆盖窗透明度 / 字号：立即生效并写回 overlay.json
            try:
                self.cfg["bg_alpha"] = round(float(v_bg.get()), 2)
                self.cfg["text_alpha"] = round(float(v_txt.get()), 2)
                self.set_font_size(int(round(float(v_size.get()))))
                self.root.attributes("-alpha", self.cfg["bg_alpha"])
                self.txt_win.attributes("-alpha", self.cfg["text_alpha"])
                # 改完 alpha 必须补回扩展样式，否则穿透/不抢焦点会被 Tk 冲掉
                self._restyle_layers()
                self.save_geometry()
            except Exception:
                pass
            status.config(text="已保存 · 主程序会在 1–2 秒内重载", fg="#a9b58f")

        def reset():
            for k, v in (("knowledge_on", True), ("trinket_effects_on", True),
                         ("world_bible_on", True), ("curio_on", True),
                         ("salience", 2.5), ("window", 2),
                         ("emit_every", 1), ("max_tokens", 1200), ("temperature", 0.9)):
                cfg[k] = v
            try:
                self.save_user_cfg(cfg)
            except Exception:
                pass
            win.destroy()
            self.open_prompt_editor()

        def btn(x, y, w, t, cmd, primary=False):
            # 主操作 = 深红填充金边（游戏里的确认键），其余是近黑金线底板
            return T.button(body, x, y, w, 30, t, cmd,
                            "red" if primary else "plate", 10)

        # ---- 知识库（映射库）：状态 + 重建
        # 这份库决定「游戏里的东西叫什么名字」：它必须跟当前启用的 mod 一致，
        # 否则会出现物品名对不上、人物名不对、甚至读到别人机器上的译名。
        sect(486, 236, "④ 知识库")
        kb_line = tk.Label(body, text="读取中……", bg=ui["bg"], fg=ui["dim"],
                           font=("Microsoft YaHei", 9), justify="left")
        kb_line.place(x=486, y=270)

        def kb_refresh():
            info, why, stale = self.pack_summary()
            if info:
                kb_line.config(
                    text=tr("%d 个 mod · 建于 %s\n%s")
                         % (info.get("mod_count", 0), info.get("built_at", "?"),
                            (tr("需要重建：") + why) if stale else why),
                    fg="#d4232a" if stale else ui["dim"])
            else:
                kb_line.config(text=why or "库尚未生成，点右边重建", fg="#d4232a")

        def kb_rebuild():
            kb_line.config(text="正在扫描已启用的 mod，重建中……\n"
                                "这一步可能要几十秒，期间游戏里名字会暂时读取旧库",
                           fg=ui["dim"])
            win.update_idletasks()

            def work():
                ok, msg = self.rebuild_pack()
                try:
                    self.root.after(0, lambda: kb_line.config(
                        text=msg, fg=ui["dim"] if ok else "#d4232a"))
                except Exception:
                    pass

            threading.Thread(target=work, daemon=True).start()

        # ---- 存档槽：一局里交替玩 1–10 号档（profile_0…9）时自动跟最近的；
        # 这里也可以手动锁一个。写进 paths.json 的 save，跟随进程 20 秒内换过来。
        def pick_save(new_path):
            try:
                import paths as pm
                cur = pm.load_json_config()
                pm.save_json_config(cur.get("game", ""), new_path or "",
                                    cur.get("workshop", ""), cur.get("mods", ""))
            except Exception as e:
                kb_line.config(text=tr("保存失败：%s") % e, fg="#d4232a")
                return
            # 「路径…」窗口开着的话，存档那一格一起改过来
            ents = getattr(self, "_paths_entries", None)
            if ents and "save" in ents:
                try:
                    ents["save"].delete(0, "end")
                    if new_path:
                        ents["save"].insert(0, new_path)
                except Exception:
                    pass
            name = os.path.basename(os.path.normpath(new_path)) if new_path else "自动"
            kb_line.config(text=tr("存档已设为 %s · 跟随进程最多 20 秒后换过来") % name,
                           fg="#a9b58f")
            try:
                win.after(4500, kb_refresh)
            except Exception:
                pass

        def show_save_menu(anchor):
            """自绘下拉：tk.Menu 在 Windows 上自带一圈白边框和系统字体，和这套皮肤不搭。"""
            try:
                import paths as pm
                cur = (pm.load_json_config().get("save") or "").strip()
                now = cur
                if not now:
                    try:
                        now = pm.resolve().get("save") or ""
                    except Exception:
                        now = ""
                slots = pm.profile_slots(now)

                rows = [("%s 自动（跟随最近使用的档）" % ("●" if not cur else "　"),
                         "", True)]
                for n, p, t, ok in slots:
                    picked = os.path.normcase(p) == os.path.normcase(now)
                    when = (time.strftime("%m-%d %H:%M", time.localtime(t))
                            if t else "空档")
                    rows.append(("%s %d 号 · profile_%d · %s"
                                 % ("●" if picked else "　", n + 1, n, when),
                                 p, ok))
                if len(rows) == 1:
                    rows.append(("　这个目录下没有 profile_0…9", None, False))

                x = anchor.winfo_rootx()
                y = anchor.winfo_rooty() + anchor.winfo_height() + 2
                pop = tk.Toplevel(win)
                pop.overrideredirect(True)
                pop.attributes("-topmost", True)
                pop.withdraw()
                pop.configure(bg=T.LINE_END)       # 1px 暗铜外框，不要系统白边
                inner = tk.Frame(pop, bg=T.PLATE)
                inner.pack(fill="both", expand=True, padx=1, pady=1)

                def close(_e=None):
                    try:
                        pop.grab_release()
                    except Exception:
                        pass
                    try:
                        pop.destroy()
                    except Exception:
                        pass

                def choose(path):
                    close()
                    pick_save(path)

                for label, path, ok in rows:
                    row = tk.Label(inner, text=label, anchor="w",
                                   bg=T.PLATE, fg=T.INK if ok else T.DIM,
                                   font=T.body(10), padx=14, pady=5)
                    row.pack(fill="x")
                    if ok and path is not None:
                        row.bind("<Enter>", lambda e, r=row: r.config(
                            bg=T.CRIMSON, fg=T.GOLD))
                        row.bind("<Leave>", lambda e, r=row: r.config(
                            bg=T.PLATE, fg=T.INK))
                        row.bind("<Button-1>", lambda e, p=path: choose(p))

                def outside(e):
                    x0, y0 = pop.winfo_rootx(), pop.winfo_rooty()
                    if not (x0 <= e.x_root < x0 + pop.winfo_width()
                            and y0 <= e.y_root < y0 + pop.winfo_height()):
                        close()
                pop.bind("<Button-1>", outside)
                pop.bind("<Escape>", lambda e: close())

                pop.update_idletasks()
                pop.geometry("%dx%d+%d+%d"
                             % (330, inner.winfo_reqheight() + 2, x, y))
                pop.deiconify()
                force_topmost(pop, True)           # 设置窗是置顶的，它得再高一档
                try:
                    pop.grab_set()
                    pop.focus_force()
                except Exception:
                    pass
            except Exception as e:
                kb_line.config(text=tr("读不到存档槽：%s") % e, fg="#d4232a")

        save_btn = btn(486, 340, 88, "存档选择", None)
        save_btn._cmd = lambda: show_save_menu(save_btn)
        btn(582, 340, 90, "路径…", self.open_paths)
        btn(680, 340, 116, "重建知识库", kb_rebuild)
        # 知识库状态要读 manifest，第一次还要 import launch（约 70ms）。
        # 放到窗口出来之后再做，不压在打开的那一瞬间。
        try:
            win.after(60, kb_refresh)
        except Exception:
            pass

        # 底部一行八颗，24 起到 836 收，间距统一 8
        btn(24, 534, 124, "保存并生效", save, primary=True)
        btn(156, 534, 92, "恢复默认", reset)
        btn(256, 534, 96, "提示词", self.open_prompt_suite)
        btn(360, 534, 92, "世界知识", self.open_knowledge)
        btn(460, 534, 96, "调试记录", self.open_debug)
        btn(564, 534, 92, "导出日志", self.export_logs)
        btn(664, 534, 92, "编辑窗口", self.enter_edit_mode)
        btn(764, 534, 72, "关闭", win.destroy)
        btn(700, 422, 96, "测试连接", test_api)

        tk.Label(body, text="%s（build %s）" % (APP_TITLE, BUILD or "dev"),
                 bg=ui["bg"], fg=ui["dim"], font=T.body(8)).place(x=24, y=568)

        win.lift()
        win.focus_force()
        win.bind("<Escape>", lambda e: win.destroy())

    # ---------------- 调试窗口：最近几次 prompt
    def open_debug(self):
        if self._reuse("debug"):
            return
        ui = T.ui()
        path = os.path.join(OUT, "debug.jsonl")

        entries = read_jsonl_tail(path, 40)
        entries.reverse()                      # 最新在最上面

        win = tk.Toplevel(self.root)
        win.title(tr("DarkestTalk · 调试（最近 %d 次）") % len(entries))
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        ww = min(1180, sw - 80)
        hh = min(920, sh - 100)
        wx = max(10, min(self.cfg["x"] - 60, sw - ww - 20))
        wy = max(10, min(self.cfg["y"] - 40, sh - hh - 50))
        win.geometry("%dx%d+%d+%d" % (ww + 2 * T.PAD, hh + T.Shell.BAR_H + 2 * T.PAD, wx, wy))
        win.minsize(720, 480)
        win.resizable(True, True)
        win.configure(bg=ui["bg"])
        sh = T.shell(win, "DarkestTalk · 调试记录", win.destroy,
                     ww + 2 * T.PAD, hh + T.Shell.BAR_H + 2 * T.PAD)
        self._own("debug", win)
        self.make_editable(win)
        body = T.content(win, ww, hh)

        bar = tk.Frame(body, bg=ui["bg"])
        bar.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(bar, text="折叠=只看输出；「展开」看完整内容，框内可滚动、可选中复制、可右键复制全部",
                 bg=ui["bg"], fg=ui["dim"], font=T.body(9)).pack(side="left")

        def small(text, cmd, kind="plate"):
            b = T.Btn(bar, text, cmd, 96, 26, kind, 9)
            b.configure(width=96, height=26)
            b.pack(side="right", padx=(6, 0))
            return b

        small("关闭", lambda: close_debug())
        small("打开文件夹", lambda: os.startfile(OUT))
        def open_runlog():
            """打开这一次的日志。

            每次启动都会把上一份挤成 .prev，所以 dd_scribe.log 就是当前的；
            本次还没写出内容时退回 .prev，避免打开一个空文件让人以为没日志。
            """
            for name in ("dd_scribe.log", "dd_scribe.log.prev"):
                p = os.path.join(OUT, name)
                try:
                    if os.path.exists(p) and os.path.getsize(p) > 0:
                        os.startfile(p)
                        return
                except Exception:
                    pass
            os.startfile(OUT)
        small("运行日志", open_runlog)

        def reload_list():
            win.destroy()
            self.open_debug()
        small("刷新", reload_list)

        def toggle_max():
            cur = win.geometry()
            full = "%dx%d+%d+%d" % (sw - 20, sh - 80, 10, 30)
            if cur.split("+")[0] == "%dx%d" % (sw - 20, sh - 80):
                win.geometry("%dx%d+%d+%d" % (ww + 2 * T.PAD,
                                             hh + T.Shell.BAR_H + 2 * T.PAD, wx, wy))
            else:
                win.geometry(full)
        small("最大化", toggle_max)

        # 滚动区
        outer = tk.Frame(body, bg=ui["bg"])
        outer.pack(fill="both", expand=True, padx=(14, 6), pady=(0, 12))
        canvas = tk.Canvas(outer, bg=ui["bg"], highlightthickness=0, bd=0)
        sb = T.scroll(outer, canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        inner = tk.Frame(canvas, bg=ui["bg"])
        wid = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        # 让内层跟着画布宽度走，不然记录卡片只占左边一小条
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(wid, width=e.width))

        def wheel(e):
            try:
                canvas.yview_scroll(int(-e.delta / 120), "units")
            except Exception:
                pass
        canvas.bind_all("<MouseWheel>", wheel)

        def close_debug():
            try:
                canvas.unbind_all("<MouseWheel>")   # 全局绑定要收掉
            except Exception:
                pass
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close_debug)
        try:
            sh.close_btn._cmd = close_debug      # 自绘标题栏的 × 也要走同一套收尾
        except Exception:
            pass

        if not entries:
            tk.Label(inner, text="记录会出现在这里：跑一段旁白，再点齿轮 →「调试记录」刷新。",
                     bg=ui["bg"], fg=ui["dim"], font=T.body(10)
                     ).pack(pady=40, padx=20, anchor="w")

        kind_cn = {"combat_round": tr("战斗回合"), "map_area": tr("地图"),
                   "camp": tr("扎营"), "settlement": tr("关卡结算"),
                   "town": tr("回到城镇"), "curio": tr("奇物互动")}

        # 折行宽度估算一次就够：正文 10 号雅黑，卡片内宽约等于窗口宽减两侧留白
        try:
            _fnt = tkfont.Font(font=T.body(10))
            _per = max(14, max(200, ww - 110) // max(6, _fnt.measure("字")))
        except Exception:
            _per = 46

        for i, e in enumerate(entries):
            out = (e.get("output") or "").strip()
            meta = "%s · %s" % (e.get("t", ""),
                                kind_cn.get(e.get("kind", ""), e.get("kind", "")))
            edge = tk.Frame(inner, bg=T.GOLD_DK)
            edge.pack(fill="x", pady=5, padx=2)
            card = tk.Frame(edge, bg=ui["card"])
            card.pack(fill="both", expand=True, padx=1, pady=1)

            head = tk.Frame(card, bg=ui["card"])
            head.pack(fill="x", padx=10, pady=(8, 2))
            tk.Label(head, text=meta, bg=ui["card"], fg=ui["line"],
                     font=T.body(9, True)).pack(side="left")
            tk.Label(head, text="  %s" % e.get("model", ""), bg=ui["card"],
                     fg=ui["dim"], font=T.body(8)).pack(side="left")

            state = {"open": False}
            # 文本 + 自己的滚动条：内容比框长时能看全，也能整段选中复制
            box = tk.Frame(card, bg=ui["card"])
            body = tk.Text(box, bg=ui["card"], fg=ui["ink"], bd=0, wrap="word",
                           font=T.body(10), height=4,
                           padx=10, pady=6, insertbackground=ui["ink"],
                           highlightthickness=0, spacing1=2, spacing3=3)
            vsb = T.scroll(box, body.yview)
            body.configure(yscrollcommand=vsb.set)
            body.pack(side="left", fill="both", expand=True)

            def body_wheel(ev, body=body):
                body.yview_scroll(int(-ev.delta / 120), "units")
                return "break"          # 别让外层列表跟着滚
            body.bind("<MouseWheel>", body_wheel)

            def copy_text(which="all", body=body, e=e, out=out):
                if which == "sel":
                    try:
                        txt = body.get("sel.first", "sel.last")
                    except Exception:
                        return
                else:
                    txt = ("【系统提示词】\n" + (e.get("system") or "")
                           + "\n\n【输入】\n" + (e.get("user") or "")
                           + "\n\n【输出】\n" + out)
                win.clipboard_clear()
                win.clipboard_append(txt)

            menu = tk.Menu(win, tearoff=0, bg=ui["panel"], fg=ui["ink"],
                           activebackground=ui["line"], activeforeground=T.BG,
                           bd=0, font=T.body(9))
            menu.add_command(label="复制选中", command=lambda: copy_text("sel"))
            menu.add_command(label="复制这一条的全文", command=lambda: copy_text("all"))
            body.bind("<Button-3>", lambda ev, m=menu: m.tk_popup(ev.x_root, ev.y_root))

            def fill(body=body, e=e, out=out, state=state, vsb=vsb):
                body.configure(state="normal")
                body.delete("1.0", "end")
                if state["open"]:
                    body.insert("end", "【系统提示词】\n" + (e.get("system") or ""))
                    body.insert("end", "\n\n【输入】\n" + (e.get("user") or ""))
                    body.insert("end", "\n\n【输出】\n" + out)
                    # 展开时让框长到内容的高度（按实际换行后的显示行数算），
                    # 这样外层列表滚到底就能看完整段，不必在两个滚动条之间来回找。
                    body.configure(height=18)
                    body.update_idletasks()
                    n = None
                    try:
                        got = body.count("1.0", "end", "displaylines")
                        n = got[0] if got else None
                    except Exception:
                        n = None
                    if not n:
                        n = (len(e.get("system") or "") + len(e.get("user") or "")
                             + len(out)) // 52
                    body.configure(height=max(10, min(int(n) + 1, 120)))
                    vsb.pack(side="right", fill="y")
                else:
                    body.insert("end", out or "（空）")
                    # 这里**不能** update_idletasks：每张卡都冲刷一次整窗布局，
                    # 40 张卡就是 O(n²)，实测点开要卡近 2 秒。
                    # 折行宽度按窗口宽度估一个就够（差一两行无所谓）。
                    n = len(out) // _per + out.count("\n") + 1
                    body.configure(height=max(3, min(10, n + 1)))
                    vsb.pack_forget()
                body.configure(state="disabled")
                body.yview_moveto(0)

            btn = T.Btn(head, "展开", None, 56, 22, "plate", 8)
            btn.configure(width=56, height=22)

            def refresh_scroll():
                try:
                    inner.update_idletasks()
                    canvas.configure(scrollregion=canvas.bbox("all"))
                except Exception:
                    pass

            def toggle(body=body, btn=btn, state=state, fill=fill,
                       refresh=refresh_scroll):
                state["open"] = not state["open"]
                btn.set_text("收起" if state["open"] else "展开")
                fill()
                refresh()

            btn._cmd = toggle
            btn.pack(side="right", padx=(4, 0))
            cp = T.Btn(head, "复制", None, 56, 22, "plate", 8)
            cp.configure(width=56, height=22)

            def do_copy():
                copy_text("all")
                cp.set_text("已复制")
                win.after(1200, lambda: cp.set_text("复制"))

            cp._cmd = do_copy
            cp.pack(side="right")
            box.pack(fill="x", padx=(10, 10), pady=(0, 8))
            fill()                          # 默认全部折叠：先能一眼扫完最近几条

        # 全部卡片建完只冲刷一次布局，省掉每张卡一次的全窗重排
        try:
            win.update_idletasks()
            canvas.configure(scrollregion=canvas.bbox("all"))
        except Exception:
            pass
        win.lift()
        win.focus_force()
        win.bind("<Escape>", lambda e: win.destroy())

    # ---------------- 导出日志（给测试者反馈用）
    def export_logs(self):
        """把本次日志 + 完整的模型请求/返回 + 环境信息导出到程序目录，并打开它。

        传 DATA（数据目录）而不是 HERE（程序目录）：日志与 debug.jsonl 都在数据目录，
        传错只会导出一个空壳包（calls=0、files=[]）。
        """
        try:
            import logexport
            path = logexport.export(DATA, open_after=True)
            print(tr("[日志] 已导出：%s") % path)
            return path
        except Exception as e:
            print(tr("[日志] 导出失败：%s") % e)
            try:
                from tkinter import messagebox
                messagebox.showerror("导出失败", str(e))
            except Exception:
                pass
            return None

    # ---------------- 提示词总面板（世界观 / 文风 / 角色状态）
    def open_prompt_suite(self):
        """三段提示词放在一个窗口里：世界观、文风、角色状态。

        每一段都按它所在的位置命名（system / user），因为这两层的作用不一样：
        system 是规矩，user 是这一场的数据；改错层会得到完全不同的结果。
        """
        if self._reuse("prompt"):
            return
        ui = T.ui()
        cfg = self.load_user_cfg()
        win = tk.Toplevel(self.root)
        win.title("DarkestTalk · 提示词")
        self._own("prompt", win)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        ww = min(980, sw - 80)
        hh = min(880, sh - 90)
        win.geometry("%dx%d+%d+%d" % (ww + 2 * T.PAD, hh + T.Shell.BAR_H + 2 * T.PAD,
                                      max(10, min(self.cfg["x"] - 40, sw - ww - 20)),
                                      max(10, min(self.cfg["y"] + 10, sh - hh - 40))))
        win.minsize(760, 520)
        win.configure(bg=ui["bg"])
        sh_prompt = T.shell(win, "DarkestTalk · 提示词", win.destroy,
                ww + 2 * T.PAD, hh + T.Shell.BAR_H + 2 * T.PAD)
        body = T.content(win, ww, hh)
        self.make_editable(win)
        if cfg.get("__broken__"):
            tk.Label(body, text="⚠ config.json 解析失败，按空配置显示；保存时会先备份",
                     bg="#2a0a0e", fg="#ebebd5", font=("Microsoft YaHei", 9)
                     ).place(x=16, y=8)

        # 顶部说明 + 底部按钮条固定，中间是可滚动的三段
        tk.Label(body, text="三段提示词：世界观与文风进 system，角色状态进 user。改完点保存，1–2 秒内生效。",
                 bg=ui["bg"], fg=ui["ink"], font=("Microsoft YaHei", 10)
                 ).place(x=16, y=10)
        tk.Label(body, text="角色状态里 {{同伴}} / {{背景}} / {{变化}} 是数据插入点；删掉哪个，那一块就不发。",
                 bg=ui["bg"], fg=ui["dim"], font=("Microsoft YaHei", 9)
                 ).place(x=16, y=34)

        body_h = hh - 165
        canvas = tk.Canvas(body, bg=ui["bg"], bd=0, highlightthickness=0)
        canvas.place(x=0, y=58, width=ww - 12, height=body_h)
        page_sb = T.scroll(body, canvas.yview)
        page_sb.place(x=ww - 14, y=58, height=body_h)
        canvas.configure(yscrollcommand=page_sb.set)

        inner = tk.Frame(canvas, bg=ui["bg"])
        wid = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(wid, width=e.width))

        # 世界观：存过什么就显示什么——包括你把它删空后的 ""。
        # 只有从来没存过（键不存在）时才铺一份骨架，方便第一次写。
        wb = (cfg.get("world_bible") or "").strip()
        if "world_bible" not in cfg:
            md = os.path.join(DATA, "world", "default", "world_bible.md")
            wb = ""
            if os.path.exists(md):
                try:
                    wb = open(md, encoding="utf-8").read().strip()
                except Exception:
                    wb = ""
            wb = wb or WORLD_TEMPLATE
        style_txt = (cfg.get("system_prompt") or "").strip() or DEFAULT_STYLE
        role_txt = (cfg.get("user_template") or "").strip() or DEFAULT_USER_TEMPLATE

        boxes = {}

        def section(key, title, hint, value, height, action=None):
            head = tk.Frame(inner, bg=ui["bg"])
            head.pack(fill="x", padx=16, pady=(14, 0))
            tk.Label(head, text=title, bg=ui["bg"], fg=T.GOLD,
                     font=T.head(11)).pack(side="left")
            if action:
                # 小按钮：把内置骨架插到光标处（不动你已经写的内容）
                ab = T.Btn(head, action[0], action[1], 92, 22, "plate", 8)
                ab.configure(width=92, height=22)
                ab.pack(side="right")
            tk.Label(inner, text=hint, bg=ui["bg"], fg=ui["dim"],
                     font=T.body(9), justify="left",
                     wraplength=ww - 70).pack(anchor="w", padx=16)
            # 金边 + 内层近黑：跟输入框、面板同一套层次
            edge = tk.Frame(inner, bg=T.GOLD_DK)
            edge.pack(fill="x", padx=16, pady=(6, 2))
            fr = tk.Frame(edge, bg=ui["panel"])
            fr.pack(fill="both", expand=True, padx=1, pady=1)
            box = tk.Text(fr, bg=ui["panel"], fg=ui["ink"], bd=0, wrap="word",
                          insertbackground=T.GOLD, font=T.body(10),
                          selectbackground="#4a3a22", selectforeground=T.INK_HI,
                          padx=10, pady=8, height=height, undo=True)
            sb = T.scroll(fr, box.yview)
            sb.pack(side="right", fill="y")
            box.pack(side="left", fill="both", expand=True)
            box.config(yscrollcommand=sb.set)
            box.insert("1.0", value)
            boxes[key] = box

        def restore(key, value, name):
            """把某一块恢复成内置（只动这一块，另外两块一个字都不碰）。"""
            box = boxes.get(key)
            if not box:
                return
            box.delete("1.0", "end")
            box.insert("1.0", value.strip())
            status.config(text=tr("已把【%s】恢复为内置文本 · 点「保存」写入") % name,
                          fg=ui["dim"])

        section("world", "【世界观-system】",
                "优先级最高。写角色来历、人物关系、哪些名字容易被误解。"
                "留空 = 只用游戏事实；模板可以随意删改。",
                wb, 9, action=("恢复内置", lambda: restore("world", WORLD_TEMPLATE, "世界观-system")))
        section("style", "【文风-system】",
                "只管「怎么写」，不管「发生了什么」。写场景、句式、语域与硬约束。"
                "留空 = 用内置。",
                style_txt, 12,
                action=("恢复内置", lambda: restore("style", DEFAULT_STYLE, "文风-system")))
        section("role", "【角色状态-user】",
                "跟着每一场的事实一起发。标题、说明文字、结尾那句都归这里；"
                "{{同伴}} 是队伍档案，{{背景}} 是状态补充，{{变化}} 是这一趟刚发生的变化。",
                role_txt, 10,
                action=("恢复内置", lambda: restore("role", DEFAULT_USER_TEMPLATE, "角色状态-user")))

        status = tk.Label(body, text="", bg=ui["bg"], fg=ui["dim"],
                          font=("Microsoft YaHei", 9))
        status.place(x=16, y=hh - 58)

        def save():
            world = boxes["world"].get("1.0", "end-1c").strip()
            style = boxes["style"].get("1.0", "end-1c").strip()
            role = boxes["role"].get("1.0", "end-1c").strip()
            changes = {
                "world_bible": world,          # 你写什么就存什么，一个字都不改
                "system_prompt": "" if style == DEFAULT_STYLE.strip() else style,
                "user_template": "" if role == DEFAULT_USER_TEMPLATE.strip() else role,
            }
            if world:
                changes["world_bible_on"] = True
            try:
                self.update_user_cfg(changes)
            except Exception as e:
                status.config(text=tr("保存失败：%s") % e, fg="#d4232a")
                return
            back = self.load_user_cfg()
            def same(key, val):
                got = back.get(key)
                if isinstance(val, bool):
                    return bool(got) == val
                return ((got or "").strip() == str(val).strip())
            if not all(same(k, v) for k, v in changes.items()):
                status.config(text="读回校验不一致（config.json 可能只读）", fg="#d4232a")
                return
            status.config(text=tr("已保存：世界观 %d 字 / 文风 %d 字 / 角色状态 %d 字 · "
                                  "1–2 秒内生效") % (len(world), len(style), len(role)),
                          fg="#a9b58f")

        def btn(x, y, w, t, cmd, primary=False):
            T.button(body, x, hh - 92, w, 30, t, cmd,
                     "red" if primary else "plate", 10)

        btn(16, hh - 92, 120, "保存", save, primary=True)
        btn(144, hh - 92, 100, "关闭", lambda: close())

        # 滚轮：指针在文本框里就滚文本框，否则滚整页
        def on_wheel(ev):
            w = win.winfo_containing(ev.x_root, ev.y_root)
            while w is not None and w is not win:
                if isinstance(w, tk.Text):
                    return
                w = w.master
            try:
                canvas.yview_scroll(int(-ev.delta / 120), "units")
            except Exception:
                pass
        win.bind_all("<MouseWheel>", on_wheel)

        def close():
            try:
                win.unbind_all("<MouseWheel>")
            except Exception:
                pass
            win.destroy()
        # 自绘标题栏的 × 也走同一套收尾（否则全局滚轮绑定会留在死窗口上）
        try:
            sh_prompt.close_btn._cmd = close
        except Exception:
            pass
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())
        win.bind("<Control-s>", lambda e: save())

        win.lift()
        win.focus_force()
        win.after(150, lambda: boxes["world"].focus_set())

    # ---------------- 旧的两个独立编辑器（不再挂到界面；入口已合并为 open_prompt_suite）
    def open_world_editor(self):
        if self._reuse("world"):
            return
        ui = T.ui()
        cfg = self.load_user_cfg()
        win = tk.Toplevel(self.root)
        win.title("DarkestTalk · 世界观")
        self._own("world", win)
        win.geometry("%dx%d+%d+%d" % (880 + 2 * T.PAD, 620 + T.Shell.BAR_H + 2 * T.PAD,
                                       max(10, self.cfg["x"] - 20),
                                       max(10, self.cfg["y"] + 20)))
        win.configure(bg=ui["bg"])
        T.shell(win, "DarkestTalk · 世界观", win.destroy, 880 + 2 * T.PAD,
                620 + T.Shell.BAR_H + 2 * T.PAD)
        body = T.content(win, 880, 620)
        self.make_editable(win)
        if cfg.get("__broken__"):
            tk.Label(body, text="⚠ config.json 解析失败，按空配置显示；保存时会先备份",
                     bg="#2a0a0e", fg="#ebebd5", font=("Microsoft YaHei", 9)
                     ).place(x=16, y=10)

        tk.Label(body,
                 text="世界观补充：优先级最高。写 mod 角色的来历、人物之间的关系、哪些名字容易被误解。",
                 bg=ui["bg"], fg=ui["ink"], font=("Microsoft YaHei", 10)
                 ).place(x=16, y=34)
        tk.Label(body,
                 text="写「事实」比写「形容词」有用；这里的名字必须和日志里出现的一致。Ctrl+S 保存。",
                 bg=ui["bg"], fg=ui["dim"], font=("Microsoft YaHei", 9)
                 ).place(x=16, y=58)

        box = tk.Text(body, bg=ui["panel"], fg=ui["ink"], bd=0, insertbackground=ui["ink"],
                      wrap="word", font=("Microsoft YaHei", 10), padx=10, pady=8)
        box.place(x=16, y=82, width=812, height=418)
        bar = T.scroll(body, box.yview)
        bar.place(x=828, y=82, height=418)
        box.config(yscrollcommand=bar.set)

        # 世界观：存过就用存的（空也算存过），没存过才铺骨架
        wb = (cfg.get("world_bible") or "").strip()
        if "world_bible" not in cfg:
            md = os.path.join(DATA, "world", "default", "world_bible.md")
            if os.path.exists(md):
                try:
                    wb = open(md, encoding="utf-8").read().strip()
                except Exception:
                    wb = ""
        # 存过就显示存的（空也照显示），没存过才给骨架
        box.insert("1.0", wb if "world_bible" in cfg else (wb or WORLD_TEMPLATE))

        status = tk.Label(body, text="", bg=ui["bg"], fg=ui["dim"],
                          font=("Microsoft YaHei", 9))
        status.place(x=16, y=580)

        def save():
            txt = box.get("1.0", "end-1c").strip()
            cfg.pop("__broken__", None)
            # 模板原样保存等于没写——存空串，避免占位符进 prompt
            cfg["world_bible"] = "" if txt == template.strip() else txt
            cfg["world_bible_on"] = True
            try:
                self.save_user_cfg(cfg)
                status.config(text="已保存（%d 字符）→ 读回验证 ✓ · 1–2 秒内生效"
                              % len(txt), fg="#a9b58f")
            except Exception as e:
                status.config(text=tr("保存失败：%s") % e, fg="#d4232a")

        def btn(x, y, w, t, cmd, primary=False):
            T.button(body, x, y, w, 30, t, cmd, "red" if primary else "plate", 10)

        btn(16, 512, 120, "保存", save, primary=True)
        btn(144, 512, 100, "关闭", win.destroy)

        win.lift()
        win.focus_force()
        win.after(150, box.focus_set)
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Control-s>", lambda e: save())

    # ---------------- 文风编辑器
    def open_style_editor(self):
        if self._reuse("style"):
            return
        ui = T.ui()
        cfg = self.load_user_cfg()
        win = tk.Toplevel(self.root)
        win.title("DarkestTalk · 文风")
        self._own("style", win)
        win.geometry("%dx%d+%d+%d" % (880 + 2 * T.PAD, 620 + T.Shell.BAR_H + 2 * T.PAD,
                                       max(10, self.cfg["x"] - 20),
                                       max(10, self.cfg["y"] + 20)))
        win.configure(bg=ui["bg"])
        T.shell(win, "DarkestTalk · 文风", win.destroy, 880 + 2 * T.PAD,
                620 + T.Shell.BAR_H + 2 * T.PAD)
        body = T.content(win, 880, 620)
        self.make_editable(win)
        if cfg.get("__broken__"):
            tk.Label(body, text="⚠ config.json 解析失败（可能手改坏了），"
                     "现在按空配置显示；保存时会先备份到 config.json.bak",
                     bg="#2a0a0e", fg="#ebebd5", font=("Microsoft YaHei", 9)
                     ).place(x=16, y=34)

        tk.Label(body, text="你要的文风与规矩都写在这里。留空 = 使用内置。保存后 1–2 秒内生效。",
                 bg=ui["bg"], fg=ui["ink"], font=("Microsoft YaHei", 10)
                 ).place(x=16, y=10)
        tk.Label(body, text="事实清单不给你的东西，写进这里也没用；这里只管「怎么写」，不管「发生了什么」。",
                 bg=ui["bg"], fg=ui["dim"], font=("Microsoft YaHei", 9)
                 ).place(x=16, y=34)

        box = tk.Text(body, bg=ui["panel"], fg=ui["ink"], bd=0, insertbackground=ui["ink"],
                      wrap="word", font=("Microsoft YaHei", 10), padx=10, pady=8)
        box.place(x=16, y=60, width=812, height=440)
        bar = T.scroll(body, box.yview)
        bar.place(x=828, y=60, height=440)
        box.config(yscrollcommand=bar.set)
        box.insert("1.0", (cfg.get("system_prompt") or "").strip() or DEFAULT_STYLE)

        status = tk.Label(body, text="", bg=ui["bg"], fg=ui["dim"],
                          font=("Microsoft YaHei", 9))
        status.place(x=16, y=580)

        def save():
            txt = box.get("1.0", "end-1c").strip()
            # 与内置完全一致时存空串：以后内置改了，玩家这里自动跟着更新
            cfg["system_prompt"] = "" if txt == DEFAULT_STYLE.strip() else txt
            try:
                self.save_user_cfg(cfg)
                status.config(text="已保存（%d 字符）→ 读回验证 ✓ · 主程序 1–2 秒内自动重载"
                              % len(txt), fg="#a9b58f")
            except Exception as e:
                status.config(text=tr("保存失败：%s") % e, fg="#d4232a")

        def use_builtin():
            box.delete("1.0", "end")
            box.insert("1.0", DEFAULT_STYLE)
            status.config(text="已载入内置提示词，点保存生效", fg=ui["dim"])

        def load_preset(name):
            box.delete("1.0", "end")
            box.insert("1.0", PRESETS[name])
            status.config(text=tr("已载入「%s」，可以继续改，点保存生效") % name, fg=ui["dim"])

        def btn(x, y, w, t, cmd, primary=False):
            T.button(body, x, y, w, 30, t, cmd, "red" if primary else "plate", 10)

        btn(16, 512, 120, "保存", save, primary=True)
        btn(144, 512, 108, "载入内置", use_builtin)
        x = 264
        for name in list(PRESETS)[:3]:
            w = max(96, 18 * len(name))
            if x + w > 700:
                break
            btn(x, 512, w, name, lambda n=name: load_preset(n))
            x += w + 8
        btn(716, 512, 108, "关闭", win.destroy)

        win.lift()
        win.focus_force()
        win.after(150, box.focus_set)
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Control-s>", lambda e: save())

    # ---------------- 文本流
