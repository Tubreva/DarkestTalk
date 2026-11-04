#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""overlay.py —— 覆盖窗入口。

窗口与渲染在 ov_view.py（OverlayView），设置页与世界知识在 ov_pages.py（OverlayPages），
公共常量与 Win32 小工具在 ov_common.py。
"""
from ov_common import *      # noqa: F401,F403
from ov_view import OverlayView
from ov_pages import OverlayPages


class Overlay(OverlayPages, OverlayView):
    """两边的 mixin 合起来就是完整的覆盖窗。"""


DEMO_TEXT = ("御影先动。刀尖在石壁上划出两道白痕，第三下才咬进骨缝。\n"
             "碎屑落下来的时候，那具骸骨官僚还保持着举臂的姿势。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(DATA, "overlay.json"))
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--duration", type=float, default=0)
    args = ap.parse_args()

    cfg_path = args.config if os.path.isabs(args.config) else os.path.join(DATA, args.config)
    ov = Overlay(cfg_path)
    if args.demo:
        ov.queue += DEMO_TEXT
    if args.duration:
        ov.root.after(int(args.duration * 1000), ov.root.destroy)
    print("[覆盖窗] DarkestTalk 已启动 · 点右上角齿轮打开设置")
    # 每次都把「这份代码是什么时候写的」打进日志：改了 overlay.py 却没重启进程时，
    # 日志里的代码时间会明显早于这次启动，一眼就能看出跑的是旧的。
    try:
        _mt = time.strftime("%m-%d %H:%M",
                            time.localtime(os.path.getmtime(os.path.abspath(__file__))))
        print("[覆盖窗] 代码 %s · 层级 旁白常驻置顶 / 设置窗压其上 · pid %d"
              % (_mt, os.getpid()))
    except Exception:
        pass
    try:
        ov.root.mainloop()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
