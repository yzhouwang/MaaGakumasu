"""规则决策者：不问任何模型，按脚本回答相谈、特别指导、饮料保留与卡牌编辑的逐步请求（GHL 的 docs/maagakumasu/NO_LLM.md §5）。

opus_decider.py --no-llm 用它回答这四种请求；它读请求的截图（visit_screens.py），按访问（请求的 session_key）记住进度，
回答 Agent 现有协议中的候选 id（相谈、饮料保留与卡牌编辑为 tap 加坐标，可附目标文字 expect 供 Agent 的点击守卫核对；
特别指导为其处理器给出的候选），答复的 source 为 "rule"。每个答复带 rule 字段：本次访问的状态，决策者重启后从该会话
最后一个答复恢复。

第一阶段（L0）只安全离开：
- consult：主画面点「終了」；列表、确认框点「キャンセル」；离开后答 done；
- customize：结束（終了），确认框「終了する」；提示条点掉；其余弹窗点「キャンセル」；
- drink_keep：按游戏默认的勾选（手持的三瓶）点「残す」，收到的饮料不保留；
- deck_edit：答 done，由原有的固定流程处理。

未知画面连续 UNKNOWN_LIMIT 次（期间等待）即答 stop：Agent 停止任务、等人处理，不由任何模型接手。
"""

import json
import time
from pathlib import Path

import visit_screens

# 同一访问中未知画面连续这么多次即停止（每次之间 Agent 等待约 1.5 秒加识别时间）
UNKNOWN_LIMIT = 5
# 离开（点了「終了」）后，非相谈画面连续这么多次即视为已离开
LEFT_AFTER = 3
# 访问开始前（尚未见到该种画面）可等待的帧数：进入相谈的过场、开场的 P 道具提示
START_WAITS = 15


class VisitState:
    """一次访问（session_key）的进度。"""

    def __init__(self, kind, session_key, data=None):
        data = data or {}
        self.kind = kind
        self.session_key = session_key
        self.seen = data.get("seen", False)
        self.exiting = data.get("exiting", False)
        self.unknown = data.get("unknown", 0)
        self.waits = data.get("waits", 0)
        self.outside = data.get("outside", 0)
        self.steps = data.get("steps", 0)
        self.log = data.get("log", [])

    def dump(self):
        return {
            "kind": self.kind, "session_key": self.session_key, "seen": self.seen, "exiting": self.exiting, "unknown": self.unknown,
            "waits": self.waits, "outside": self.outside, "steps": self.steps, "log": self.log[-20:],
        }


def tap(box, reason, expect=None):
    x, y = visit_screens.box_center(box)
    answer = {"choice": "tap", "x": x, "y": y, "reason": reason}
    if expect:
        answer["expect"] = expect
    return answer


class RuleDecider:
    """
    Args:
        mailbox: 信箱目录（读截图与已有答复）。
        ocr: ocr(array, roi) -> 文字列表（OfflineVision 的识别）。
        read_image: 路径 -> 画面数组（已归一化为 1280×720）。
    """

    def __init__(self, mailbox, ocr, read_image, mode="leave"):
        self.mailbox = Path(mailbox)
        self.ocr = ocr
        self.read_image = read_image
        self.mode = mode
        self.visits = {}

    # ---------------------------------------------------------------- 状态

    def state_for(self, request):
        context = request.get("context") or {}
        key = context.get("session_key") or f"{request['kind']}-{request['id']}"
        if key not in self.visits:
            self.visits[key] = VisitState(request["kind"], key, self.restore(key))
        return self.visits[key]

    def restore(self, key):
        """决策者重启后：该会话最后一个答复中的状态（decisions.jsonl 按写入顺序）。"""
        try:
            text = (self.mailbox / "decisions.jsonl").read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return None
        last = None
        for line in text.split("\n")[:-1]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            rule = (row.get("response") or {}).get("rule")
            if isinstance(rule, dict) and rule.get("session_key") == key:
                last = rule
        return last

    # ---------------------------------------------------------------- 作答

    def answer(self, request):
        """回答一个请求：返回答复字段（choice、reason，可有 x、y、expect），另带 rule（状态）与 reading（画面读数摘要）。"""
        state = self.state_for(request)
        state.steps += 1
        kind = request["kind"]
        try:
            array = self.read_image(self.mailbox / request["frame"])
            reading = visit_screens.read_visit(kind, array, self.ocr)
        except Exception as exc:
            reading = {"screen": "unknown", "error": f"{type(exc).__name__}: {exc}"}
        handler = getattr(self, f"_{kind}")
        answer = handler(request, state, reading)
        screen = reading.get("screen")
        if screen == "unknown":
            state.unknown += 1
        elif answer.get("choice") != "stop":
            state.unknown = 0
        if screen == "unknown" and state.unknown >= UNKNOWN_LIMIT and answer.get("choice") not in ("done", "stop"):
            answer = {"choice": "stop", "reason": f"unknown screen {state.unknown} times in a row ({reading.get('label') or reading.get('title') or '-'})"}
        state.log.append(f"{request['context'].get('step') if request.get('context') else '-'}:{screen}->{answer['choice']}")
        answer["rule"] = state.dump()
        answer["reading"] = {key: value for key, value in reading.items() if key in ("screen", "label", "p", "toast", "selected", "error")}
        return answer

    def _wait_or_stop(self, state, reading, why):
        return {"choice": "wait", "reason": why}

    def _consult(self, request, state, reading):
        screen = reading["screen"]
        if screen in ("main", "list", "service_dialog", "exchange_dialog", "toast"):
            state.seen = True
        if state.exiting and screen in ("left", "transition", "unknown"):
            state.outside += 1
            if screen == "left" or state.outside >= LEFT_AFTER:
                return {"choice": "done", "reason": "left the 相談"}
            return {"choice": "wait", "reason": "leaving the 相談"}
        state.outside = 0
        if not state.seen:
            if screen in ("left", "transition", "unknown") and state.waits < START_WAITS:
                state.waits += 1
                return {"choice": "wait", "reason": "the 相談 is not on screen yet"}
        if screen == "main":
            if reading.get("notice"):
                return {"choice": "wait", "reason": "a P-item notice is showing"}
            if reading.get("exit"):
                state.exiting = True
                return tap(reading["exit"], "L0: leave the 相談 (終了)", "終了")
            return {"choice": "wait", "reason": "終了 is not read"}
        if screen in ("list", "service_dialog", "exchange_dialog", "other_dialog"):
            if reading.get("cancel"):
                return tap(reading["cancel"], f"L0: cancel the {screen}", "キャンセル")
            return {"choice": "wait", "reason": f"{screen}: キャンセル is not read"}
        if screen in ("toast", "transition"):
            return {"choice": "wait", "reason": screen}
        if screen == "left":
            return {"choice": "done", "reason": "not on the 相談"}
        return {"choice": "wait", "reason": f"unknown screen ({reading.get('label')})"}

    def _customize(self, request, state, reading):
        ids = [item["id"] for item in request["candidates"]]
        screen = reading["screen"]
        if screen in ("list", "list_selected", "preview", "toast", "end_dialog"):
            state.seen = True
        if screen == "end_dialog" and "dialog_confirm" in ids:
            return {"choice": "dialog_confirm", "reason": "L0: confirm leaving 特別指導 (終了する)"}
        if "dialog_cancel" in ids and screen != "end_dialog":
            return {"choice": "dialog_cancel", "reason": f"L0: close the dialog ({screen})"}
        if screen == "end_dialog" and "dialog_cancel" in ids:
            # 尚未按过「終了」时出现的结束确认框（不应出现）：关闭后再按「終了」
            return {"choice": "dialog_cancel", "reason": "the end dialog came before 終了 was pressed"}
        if screen == "toast" and "dismiss" in ids:
            return {"choice": "dismiss", "reason": "dismiss the message over 終了"}
        if reading.get("notice"):
            return {"choice": "wait", "reason": "a P-item notice is showing"}
        if "finish" in ids:
            state.exiting = True
            return {"choice": "finish", "reason": "L0: leave 特別指導 (終了)"}
        if "dismiss" in ids:
            return {"choice": "dismiss", "reason": "dismiss the message over 終了"}
        return {"choice": "wait", "reason": f"{screen}: 終了 is not on screen"}

    def _drink_keep(self, request, state, reading):
        screen = reading["screen"]
        if screen == "keep":
            state.seen = True
            if reading.get("keep"):
                return tap(reading["keep"], "L0: keep the drinks the game ticks (残す)", "残す")
            return {"choice": "wait", "reason": "残す is not read"}
        if screen == "left" and state.seen:
            return {"choice": "done", "reason": "the drink-keep window closed"}
        return {"choice": "wait", "reason": f"drink keep: {screen}"}

    def _deck_edit(self, request, state, reading):
        return {"choice": "done", "reason": "L0: the harness's fixed flow picks the card"}
