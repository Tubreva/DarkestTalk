#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
overlay.py —— DarkestTalk 覆盖窗

两个窗口叠在一起：
  1. 底板层：半透明色块，透明度 bg_alpha 单独可调（嫌挡视野就调低）
  2. 文字层：背景用键控色抠成透明，只有字，透明度 text_alpha 单独可调

设置入口是右上角控制栏里、× 左边的齿轮按钮。
其余功能都是设置台里的按钮：世界观、文风、世界知识、编辑窗口。

用法
  python overlay.py
  python overlay.py --demo
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sys
import urllib.error
import urllib.request
import threading
import time
import traceback
import tkinter as tk
from tkinter import font as tkfont
import theme as T

try:
    from version import VERSION, BUILD
except Exception:                     # 单文件运行时也别崩
    VERSION, BUILD = "0.0", ""
APP_TITLE = "DarkestTalk %s" % VERSION

HERE = os.path.dirname(os.path.abspath(__file__))
# 玩家数据（配置 / 译名库 / 日志）都在数据目录里，见 datadir.py
try:
    import datadir
    DATA = datadir.get()
except Exception:
    DATA = HERE
OUT = os.path.join(DATA, "out")

# 界面多语言：语言包在 lang/*.json，缺键回落中文
import i18n
i18n.init()
i18n.install()
from i18n import tr

# Win32 调用必须写死参数类型：64 位下句柄是 8 字节，按默认的 int 传进去
# 上 32 位是垃圾，SetWindowPos 会直接返回 0 而不报错（置顶一直在静默失败）。
_user32 = ctypes.windll.user32
try:
    _user32.GetParent.argtypes = [wt.HWND]
    _user32.GetParent.restype = wt.HWND
    _user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
    _user32.SetWindowLongW.restype = ctypes.c_long
    _user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    _user32.SetWindowPos.restype = wt.BOOL
except Exception:                # 非 Windows 平台上跑语法检查时不至于炸
    pass
DEFAULT = {
    "text_file": os.path.join(DATA, "out", "live.txt"),
    "x": 640, "y": 44, "width": 860, "height": 210,
    "bg_alpha": 0.42,
    "text_alpha": 0.95,
    "bg": "#000000", "fg": "#ebebd5", "accent": "#b00d12",
    "font": "Microsoft YaHei", "size": 17,
    "padding": 18,
    "char_delay_ms": 22,
    "click_through": True,
    "fade_after_sec": 0,
    "anim_mode": "char",         # char = 打字机逐字淡入 / line = 整行一次淡入
    "force_topmost": True,       # 每 2 秒把窗口重新压回最上层
}

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020
KEY_COLOR = "#010203"
CHAR_ANIM_SEC = 0.3  # 「逐字」模式下单个字由暗到亮的时长（秒）
LINE_ANIM_SEC = 0.5  # 「整行」模式下一整行由暗到亮的时长（秒）
ANIM_PX = 16         # 保留：旧的行滑入动画用，现在只做颜色渐入
# SetWindowPos 的几颗常量：只改 Z 序，不动位置和大小、不抢焦点
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200

# 右侧控制栏配色与尺寸：底板用深炭色，外圈一道金线，跟覆盖窗同一套色
RAIL_BG = "#050508"
RAIL_HOVER = "#1a1a22"
RAIL_INK = "#c9c6b6"
RAIL_INK_ON = "#ebebd5"
RAIL_DONE_BG = "#8a0a0e"          # 「完成」= 深红填充，跟设置台的主操作同一档
RAIL_DONE_FG = "#ebebd5"
RAIL_DONE_HOVER = "#b00d12"
RAIL_CLOSE = "#c9c6b6"
RAIL_CLOSE_HOVER = "#d4232a"
RAIL_EDGE = "#6d6757"
RAIL_W_EDIT = 58
RAIL_W_IDLE = 26
RAIL_MARGIN = 4


def window_handle(win):
    """Tk 窗口 → 真正的顶层 HWND（overrideredirect 时 winfo_id 本身就是）。"""
    win.update_idletasks()
    return _user32.GetParent(win.winfo_id()) or win.winfo_id()


def read_jsonl_tail(path, limit=40, max_bytes=512 * 1024):
    """只读文件尾巴的 JSONL。

    调试记录能涨到好几 MB（一次战斗就上千行），以前整份 read 再 splitlines，
    点一下就卡快两秒。这里按字节定位到尾部，最多解析 512KB。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    try:
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()                 # 丢掉可能被截断的半行
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out[-limit:]


def apply_exstyle(win, click_through):
    try:
        hwnd = window_handle(win)
        style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= (WS_EX_LAYERED | WS_EX_NOACTIVATE)
        if click_through:
            style |= WS_EX_TRANSPARENT
        else:
            style &= ~WS_EX_TRANSPARENT
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception as e:
        print(tr("[警告] 设置窗口样式失败：%s") % e)


def show_in_taskbar(win, on=True):
    """给无边框窗口加/去任务栏与 Alt-Tab 入口。

    `overrideredirect(True)` 的窗口默认带 WS_EX_TOOLWINDOW，任务栏和 Alt-Tab
    都看不到。设置窗一旦被别的置顶窗口压下去（或用户切到浏览器），
    就没有任何入口能把它叫回来。换成 WS_EX_APPWINDOW 之后，
    任务栏上会有一个按钮，点一下窗口就回来。
    """
    try:
        hwnd = window_handle(win)
        style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if on:
            style = (style | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW
        else:
            style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        _user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                             SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER |
                             SWP_NOACTIVATE | SWP_FRAMECHANGED)
    except Exception:
        pass


def force_topmost(win, on=True):
    """直接把 HWND 压到 Z 序顶端（或取消），不抢焦点、不动位置。

    Tk 的 -topmost 只在设置的那一刻起作用：游戏切全屏、换分辨率、或被别的
    置顶窗口（播放器、录屏工具）顶一下，标志就掉了，之后再也回不来。
    SetWindowPos(HWND_TOPMOST) 每次调用都会把窗口重新排到最前面，
    所以隔几秒重设一次就能一直压住。
    """
    try:
        hwnd = window_handle(win)
        _user32.SetWindowPos(
            hwnd, wt.HWND(HWND_TOPMOST if on else HWND_NOTOPMOST), 0, 0, 0, 0,
            SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
    except Exception:
        pass


try:
    from prompts import (DEFAULT_STYLE, PRESETS, WORLD_TEMPLATE,
                         DEFAULT_USER_TEMPLATE)
except Exception:
    DEFAULT_STYLE = "你是《暗黑地牢》的旁白。写这一小段现场，3–6句，只写事实清单里的名字。"
    PRESETS = {"旁白机（内置）": DEFAULT_STYLE}
    WORLD_TEMPLATE = "# 世界设定（玩家自填）\n\n在这里写你自己的世界。\n"
    DEFAULT_USER_TEMPLATE = ("【这一趟的同伴】\n{{同伴}}\n\n"
                             "【相关背景】\n{{背景}}\n\n"
                             "【这一趟里刚发生的变化】\n{{变化}}\n\n"
                             "只写这一段旁白。")





# 本模块被 ov_view / ov_pages 星号导入：把当前命名空间里所有公开名都导出
__all__ = [n for n in dir() if not n.startswith('_')]
