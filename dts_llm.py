# -*- coding: utf-8 -*-
"""提示词组装与模型调用。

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
from dts_facts import *      # noqa: F401,F403

# 提示词来源：prompts.py 内置那份，玩家在 config.json 里覆盖。
# 独立拷走单个文件时也不能崩，所以留一套最小兜底。
try:
    from prompts import DEFAULT_STYLE as SYS_STYLE
    from prompts import system_prompt as _resolve_style
    from prompts import user_template as _resolve_user_tpl
except Exception:
    SYS_STYLE = (
        "你是《暗黑地牢》的旁白。把刚刚发生的几十秒写成一小段现场：3–6句，80–180字。"
        "以动作为主线，写动作、声音、气味、光线与身体的反应；允许短对话；句式要变。"
        "只能使用事实清单里出现的名字，不编造没发生的事，不写游戏术语，不复述统计。")

    def _resolve_style(cfg):
        return ((cfg or {}).get("system_prompt") or "").strip() or SYS_STYLE

    def _resolve_user_tpl(cfg):
        return ((cfg or {}).get("user_template") or "").strip()



def _fill_template(tpl, values):
    """把 {{同伴}} 这类占位符换成数据；没有数据的块连标题一起撤掉。

    注意要按**模板里实际出现的**占位符来遍历：没有数据时 values 里根本没有这个键，
    只遍历 values 会留下 {{背景}} 这种原文。
    """
    out = tpl or ""
    for key in set(re.findall(r"\{\{([^{}]+)\}\}", out)):
        ph = "{{%s}}" % key
        val = (values or {}).get(key) or ""
        if val:
            out = out.replace(ph, val)
            continue
        lines = out.splitlines()
        for i, ln in enumerate(lines):
            if ph in ln:
                # 占位符独占一行、上一行是【…】标题时，标题也一起删
                if ln.strip() == ph and i > 0 and lines[i - 1].strip().startswith("【"):
                    lines[i - 1] = ""
                lines[i] = ""
                break
        out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def build_prompt(sc, loc, cfg, pack="", bible=None, changes=(), recap=""):
    """system 只放"规则"（文风、世界观）；队伍状态与事实放 user。

    这样分工的理由：system 是给模型看的规矩，越稳定越好；队伍里谁戴着什么、
    谁刚染了病，是**这一场的数据**，会随游戏进行变化。混进 system 有两个坏处：
    一是每换一次装、每得一个怪癖，指令块就整段变一次，模型每次都要重新"读规矩"；
    二是以后想加东西（更多队员信息、更多场景知识）很容易把 system 越堆越长，
    真正要紧的约束反而被稀释。数据跟着事实走，规矩留在上面，各归各的。
    """
    try:
        sys_p = _resolve_style(cfg)
    except Exception:
        sys_p = cfg.get("system_prompt") or SYS_STYLE
    # 世界观原样进 prompt：玩家改过模板就按他改的来，不猜、不裁
    wb = ((cfg.get("world_bible") or "") if bible is None else (bible or "")).strip()
    if wb and cfg.get("world_bible_on", True):
        sys_p += "\n\n【世界设定（玩家提供，优先级最高）】\n" + wb

    user = "刚刚发生（唯一事实来源）：\n" + scene_to_facts(sc, loc, lean=bool(pack))

    # 前情：模型自己前几段写出来的原文（压缩过）。位置放在事实卡之后、
    # 队伍档案之前——它是"接着刚才那段往下写"的锚，不是新的事实。
    if recap:
        user += ("\n\n【前情（你自己前几段写的旁白，只用来接上，不要复述）】\n"
                 + recap
                 + "\n（接着往下写：不要重复前情里的句子和情节）")

    blocks = {}
    if pack and cfg.get("knowledge_on", True):
        blocks["同伴"] = pack
    if changes:
        blocks["变化"] = "\n· ".join(changes[:8])

    if cfg.get("knowledge_on", True):
        # 有了队伍档案，每场只补"当下状态"，怪癖和饰品不再重复发
        kb = knowledge_block(sc, loc, int(cfg.get("knowledge_budget", 400)),
                             bool(cfg.get("trinket_effects_on", True)),
                             only=("affliction",) if pack else None)
        if kb:
            blocks["背景"] = "\n".join(kb)

    # user 段的说明文字与结尾那句都由玩家写（见 prompts.DEFAULT_USER_TEMPLATE）。
    # {{同伴}} / {{背景}} / {{变化}} 是数据插入点；某块没有数据时，
    # 连同它上面那行【…】标题一起消失，不留空标题。
    tpl = _resolve_user_tpl(cfg)
    body = _fill_template(tpl, blocks)
    if body:
        user += "\n\n" + body
    return sys_p, user


# ------------------------------------------------------------------ 输出
class Sink:
    # 单个数据文件超过这个大小就滚动：本份留作 .prev，上一份删掉
    ROLL_BYTES = 2 * 1024 * 1024

    def __init__(self, out):
        os.makedirs(out, exist_ok=True)
        self.dir = out
        self.scene_path = os.path.join(out, "scenes_v2.jsonl")
        self.fact_path = os.path.join(out, "facts_v2.md")
        self.scenes = open(self.scene_path, "a", encoding="utf-8")
        self.facts = open(self.fact_path, "a", encoding="utf-8")
        self.live = os.path.join(out, "live.txt")
        open(self.live, "w", encoding="utf-8").close()
        self._writes = 0

    def _roll(self):
        """跑久了把数据文件滚一次，避免一个文件涨到几十兆。"""
        self._writes += 1
        if self._writes % 40:
            return
        try:
            import housekeeping
        except Exception:
            return
        for attr, path in (("scenes", self.scene_path), ("facts", self.fact_path)):
            try:
                if os.path.getsize(path) <= self.ROLL_BYTES:
                    continue
                getattr(self, attr).close()
                housekeeping.rotate(path)
                setattr(self, attr, open(path, "a", encoding="utf-8"))
                print("[清理] %s 已滚动，上一份留在 %s.prev"
                      % (os.path.basename(path), os.path.basename(path)))
            except Exception:
                pass

    def write_scene(self, sc, facts):
        self.scenes.write(json.dumps(sc, ensure_ascii=False) + "\n")
        self.scenes.flush()
        self.facts.write("---\n" + facts + "\n")
        self.facts.flush()
        self._roll()

    def push_live(self, text):
        with open(self.live, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n\n")

    def push_debug(self, scene, sys_p, user, output, cfg):
        """把最近几次完整 prompt 落盘，供设置台的调试窗查看。滚动保留 300 条。"""
        if not cfg.get("debug_on", True):
            return
        try:
            path = os.path.join(os.path.dirname(self.live), "debug.jsonl")
            rec = {"t": time.strftime("%H:%M:%S"),
                   "kind": scene.get("kind", ""),
                   "model": cfg.get("model", ""),
                   "system": sys_p, "user": user, "output": output}
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            # 太长就截掉前面的
            if os.path.getsize(path) > 3 * 1024 * 1024:
                lines = open(path, encoding="utf-8").read().splitlines()[-300:]
                open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
        except Exception:
            pass


def call_llm(sys_p, user, cfg):
    import urllib.error
    import urllib.request
    # max_tokens 太小会把正文拦腰截断：300 token ≈ 380 个汉字，正好停在句子中间
    # （"……尾巴尖" 那种）。这里给个下限，配置里写得更小就按 1200 发并提示一次。
    try:
        mt = int(cfg.get("max_tokens") or 0)
    except Exception:
        mt = 0
    if mt < 800:
        if mt:
            print("  [提示] config.json 的 max_tokens=%s 太小，正文会被截断；本次按 1200 发"
                  % mt)
        mt = 1200
    payload = {"model": cfg.get("model", "deepseek-chat"),
               "messages": [{"role": "system", "content": sys_p},
                            {"role": "user", "content": user}],
               "temperature": cfg.get("temperature", 0.9),
               "max_tokens": mt,
               "stream": False}
    # 思考开关。默认什么都不发：deepseek-chat 本身就不思考，多送字段只是徒增
    # 被网关判成非法参数的风险。要显式关掉（或压低）时，在 config.json 里写：
    #   "reasoning_effort": "none"        → OpenAI 兼容的通用写法（none/minimal/low/medium/high）
    #   "thinking": false                 → 部分接口（DeepSeek、若干网关）认这个
    #   "extra_payload": {"enable_thinking": false}   → 任意私有字段，原样并进请求体
    effort = str(cfg.get("reasoning_effort") or "").strip()
    if effort:
        payload["reasoning_effort"] = effort
    th = cfg.get("thinking")
    if th is False or (isinstance(th, str)
                       and th.strip().lower() in ("off", "disabled", "none", "false")):
        payload["thinking"] = {"type": "disabled"}
    extra = cfg.get("extra_payload")
    if isinstance(extra, dict):
        for k, v in extra.items():
            if k in ("model", "messages", "stream"):
                continue          # 结构字段不许被覆盖
            payload[k] = v
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg["api_key"]})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            d = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError("HTTP %s：%s" % (e.code, body))

    choice = (d.get("choices") or [{}])[0] or {}
    msg = strip_markdown((choice.get("message") or {}).get("content") or "")
    if not msg.strip():
        used = (d.get("usage") or {}).get("completion_tokens_details") or {}
        if used.get("reasoning_tokens"):
            raise RuntimeError(
                "模型把 %s 个 token 全花在推理上，正文为空。"
                "旁白需要非推理模型：把 config.json 的 model 改成 deepseek-chat，"
                "或在 config.json 里加 \"reasoning_effort\": \"none\" 关掉思考，"
                "或把 max_tokens 提到 800 以上。" % used.get("reasoning_tokens"))
        raise RuntimeError("模型返回空正文（finish_reason=%s）" %
                           choice.get("finish_reason"))
    if choice.get("finish_reason") == "length":
        print("  [警告] 这次正文撞到 max_tokens=%s 被截断了，"
              "结尾少了一截；把 config.json 的 max_tokens 调大（建议 1200 以上）" % mt)
    return msg



