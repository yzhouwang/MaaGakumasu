"""外部决策接口回归：文件信箱的请求/答复/实际采用记录、坐标透传与超时，交互式画面循环的安全区域、结束与停止处理，
以及外部决策者（tools/decider/opus_decider.py）的 GHL 优先模式、Agent 已放弃请求的跳过与等待时限、交给模型的决策摘要。

使用合成截图与替身决策者，不连接设备、不调用模型（claude CLI 与模型调用均由替身代替）；临时信箱写入 debug/research/produce/tests/。
需要安装 maafw（截图编码使用 MaaFramework）。
"""

import io
import os
import re
import sys
import json
import time
import tempfile
import unittest
import threading
import contextlib
import subprocess
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]
import custom.action.produce as produce_actions
from opus_decider import HANDOFF_KEEP, HANDOFF_LINES, HANDOFF_LINE_CHARS, Decider, ghl_choice, parse_args, read_ghl_plans, read_ghl_answers
import produce.decider as produce_decider
from produce.decider import STOP, ExternalDecider, _next_session, run_interactive

IMAGE = np.zeros((1280, 720, 3), dtype=np.uint8)


class FakeController:
    def __init__(self):
        self.clicks, self.swipes = [], []

    def post_screencap(self):
        return SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: IMAGE))

    def post_click(self, x, y):
        self.clicks.append((x, y))
        return SimpleNamespace(wait=lambda: None)

    def post_swipe(self, x1, y1, x2, y2, duration):
        self.swipes.append((x1, y1, x2, y2))
        return SimpleNamespace(wait=lambda: None)


def fake_context(stopping=False):
    controller = FakeController()
    # 守卫经 run_recognition 读文字：替身读不到任何文字
    context = SimpleNamespace(tasker=SimpleNamespace(controller=controller, stopping=stopping), run_recognition=lambda *args, **kwargs: None)
    return context, controller


class ScriptedDecider:
    """按顺序返回预设答复；None 表示没有有效答复。"""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []

    def ask(self, kind, image, candidates, **kwargs):
        self.requests.append((kind, [c["id"] for c in candidates], kwargs.get("state")))
        answer = self.answers.pop(0) if self.answers else {"id": "done"}
        if answer is None:
            return None
        chosen = next(c for c in candidates if c["id"] == answer["id"])
        extra = {key: answer[key] for key in ("point", "expect", "reason") if key in answer}
        return {**chosen, **extra, "request_id": f"r{len(self.requests)}"}

    def record_guard(self, request_id, point, why, texts):
        self.guarded = getattr(self, "guarded", []) + [(request_id, tuple(point), why)]

    def record_stop(self, request_id, kind, reason):
        self.stopped = (request_id, kind, reason)


class InteractiveLoopTest(unittest.TestCase):
    def setUp(self):
        STOP.update(latched=False, reason=None)
        self.addCleanup(STOP.update, latched=False, reason=None)

    def run_loop(self, answers, done_after=None, stopping=False):
        context, controller = fake_context(stopping)
        decider = ScriptedDecider(answers)
        calls = {"n": 0}

        def is_done(image):
            calls["n"] += 1
            return done_after is not None and calls["n"] > done_after

        result = run_interactive(context, decider, "deck_edit", is_done=is_done, session_key="t", screen_info={"type": "delete"}, step_delay=0)
        return result, controller, decider

    def test_screen_already_closed_asks_nothing(self):
        result, controller, decider = self.run_loop([], done_after=0)
        self.assertTrue(result)
        self.assertEqual(decider.requests, [])

    def test_taps_inside_safe_area_and_stops_when_screen_closes(self):
        result, controller, decider = self.run_loop([{"id": "tap", "point": [360, 700]}, {"id": "tap", "point": [500, 1085]}], done_after=2)
        self.assertTrue(result)
        self.assertEqual(controller.clicks, [(360, 700), (500, 1085)])
        self.assertEqual(decider.requests[0][0], "deck_edit")
        self.assertEqual(decider.requests[0][2]["screen"], {"type": "delete"})

    def test_taps_outside_safe_area_are_refused(self):
        # 顶部状态栏与最底部菜单栏不可点击；连续三次无效后交还原有流程
        answers = [{"id": "tap", "point": [360, 60]}, {"id": "tap", "point": [650, 1210]}, {"id": "tap"}]
        result, controller, decider = self.run_loop(answers)
        self.assertTrue(result)
        self.assertEqual(controller.clicks, [])
        self.assertEqual(len(decider.requests), 3)

    def test_scroll_wait_and_done(self):
        result, controller, decider = self.run_loop([{"id": "scroll_down"}, {"id": "scroll_up"}, {"id": "done"}])
        self.assertTrue(result)
        self.assertEqual(controller.swipes, [(360, 800, 360, 500), (360, 800, 360, 1100)])

    def test_no_answer_three_times_hands_back(self):
        result, controller, decider = self.run_loop([None, None, None])
        self.assertTrue(result)
        self.assertEqual(len(decider.requests), 3)

    def test_stopping_returns_false_without_asking(self):
        result, controller, decider = self.run_loop([{"id": "done"}], stopping=True)
        self.assertFalse(result)
        self.assertEqual(decider.requests, [])


class CustomizeLoopTest(unittest.TestCase):
    """
    特别指导：由本动作点击「終了」，P 点有剩余时的确认框与误开的 P 饮料详情只提供弹窗左右按钮，遮住「終了」的提示可点掉；
    没有有效答复时按 fallback 离开；决策步数用完或三次没有有效答复后不再询问、直接离开；答复期间已移动的弹窗不点击
    （2026-10-23 实机：通用按钮节点点了确认框的「キャンセル」，淡出中的第二次点击落到饮料栏，打开的饮料详情网格点选关不掉，任务失败）。
    """

    CANCEL = [112, 1127, 207, 66]
    CONFIRM = [401, 1127, 207, 66]
    EXIT = [586, 957, 120, 44]
    DISMISS = produce_actions.ProduceCustomizeExternal.DISMISS
    PANEL_CLOSE = [320, 1120, 80, 80]

    def setUp(self):
        # 关不掉的面板跨次进入累计，测试之间清零；停止闩为进程级，同样清零
        STOP.update(latched=False, reason=None)
        self.addCleanup(STOP.update, latched=False, reason=None)
        produce_actions.ProduceCustomizeExternal._overlay_rounds = 0
        self.addCleanup(setattr, produce_actions.ProduceCustomizeExternal, "_overlay_rounds", 0)

    class Decider:
        """按顺序作答：候选 id、None（没有有效答复）或先改变画面再作答的函数；不在候选中的 id 与真实信箱一样视为没有有效答复。"""

        def __init__(self, answers):
            self.answers, self.requests, self.steps = list(answers), [], []
            self.guarded, self.stopped, self.receipts = [], None, []

        def ask(self, kind, image, candidates, **kwargs):
            self.requests.append(([c["id"] for c in candidates], kwargs.get("fallback")))
            self.steps.append(kwargs["context"]["step"])
            answer = self.answers.pop(0) if self.answers else None
            answer = answer() if callable(answer) else answer
            return next((c for c in candidates if c["id"] == answer), None)

        def record_guard(self, request_id, point, why, texts):
            self.guarded.append((request_id, tuple(point), why))

        def record_stop(self, request_id, kind, reason):
            self.stopped = (request_id, kind, reason)

        def record_receipt(self, request_id, choice, dispatched, point, why=""):
            self.receipts.append((request_id, choice, dispatched))

    def run_customize(self, answers, screen="menu", confirm_on_exit=True, exit_visible=True, misses=0, strict=False, **attrs):
        game = self.game = {"screen": screen, "misses": misses}
        context, controller = fake_context()
        self.controller = controller
        inside = lambda box, x, y: box[0] <= x <= box[0] + box[2] and box[1] <= y <= box[1] + box[3]

        def click(x, y):
            controller.clicks.append((x, y))
            if game["screen"] == "menu" and exit_visible and inside(self.EXIT, x, y):
                game["screen"] = "exit_dialog" if confirm_on_exit else "left"
            elif game["screen"] == "message" and inside(self.DISMISS, x, y):
                game["screen"] = "menu"
            elif game["screen"] in ("log_panel", "slow_panel") and inside(self.PANEL_CLOSE, x, y):
                game["screen"] = "menu"
            elif game["screen"] in ("exit_dialog", "drink_popup") and inside(self.CANCEL, x, y):
                game["screen"] = "menu"
            elif game["screen"] == "exit_dialog" and inside(self.CONFIRM, x, y):
                game["screen"] = "left"
            return SimpleNamespace(wait=lambda: None)

        controller.post_click = click
        dialogs = {"exit_dialog": self.CANCEL, "drink_popup": self.CANCEL, "closing": [112, 1182, 207, 66]}
        action = produce_actions.ProduceCustomizeExternal()
        action.STEP_DELAY, action.SETTLE_S, action.SETTLE_POLL = 0, 0.05, 0
        for name, value in attrs.items():
            setattr(action, name, value)
        action._dialog = lambda ctx, image: list(dialogs[game["screen"]]) if game["screen"] in dialogs else None
        # 标题：弹窗与面板盖住时为 overlay（_dialog 先认出弹窗，弹窗时不看标题）
        overlays = {"log_panel", "stuck_panel", "slow_panel"}
        action.guide_state = lambda ctx, image: "left" if game["screen"] == "left" else "overlay" if game["screen"] in overlays else "screen"

        def overlay_close(ctx, image):
            # slow_panel：前 misses 次找不到「×」
            if game["screen"] == "slow_panel" and game["misses"] > 0:
                game["misses"] -= 1
                return None
            return list(self.PANEL_CLOSE) if game["screen"] in ("log_panel", "slow_panel") else None

        action._overlay_close = overlay_close
        action._drink_detail = lambda ctx, image: game["screen"] == "drink_popup"
        # 守卫读到的文字：按当前画面，目标区域中心所在按钮的文字（画面带不读到任何文字）
        buttons = produce_actions.ProduceCustomizeExternal.BUTTONS
        labels = {
            "menu": [(self.EXIT, "X終了"), (buttons["customize"], "カスタマイズ"), (buttons["execute"], "実行する"), (buttons["back"], "一覧に戻る")],
            "exit_dialog": [(self.CANCEL, "×キャンセル"), (self.CONFIRM, "終了する")],
            "drink_popup": [(self.CANCEL, "×キャンセル"), (self.CONFIRM, "使う")],
        }

        def ocr(image, roi):
            cx, cy = roi[0] + roi[2] / 2, roi[1] + roi[3] / 2
            return [
                {"text": text, "confidence": 1.0, "box": list(box)}
                for box, text in labels.get(game["screen"], [])
                if roi[3] < 300 and inside(box, cx, cy)
            ]

        action.ocr = ocr
        action._exit_button = lambda ctx, image: list(self.EXIT) if exit_visible and game["screen"] == "menu" else None
        action._menu_options = lambda ctx, image: []
        decider = self.decider = self.Decider(answers)
        decider.strict = strict
        original = produce_actions.ExternalDecider
        produce_actions.ExternalDecider = SimpleNamespace(load=lambda: decider)
        try:
            result = action.run(context, None)
        finally:
            produce_actions.ExternalDecider = original
        return result, game, controller.clicks, decider.requests

    def test_finish_presses_exit_and_the_confirmation_is_asked(self):
        result, game, clicks, requests = self.run_customize(["finish", "dialog_confirm"])
        self.assertTrue(result)
        self.assertEqual(game["screen"], "left")
        self.assertEqual(clicks, [(646, 979), (504, 1160)])
        self.assertEqual(requests[1], (["dialog_cancel", "dialog_confirm", "wait", "stop"], "dialog_confirm"))

    def test_a_scroll_goes_through_the_guard_and_leaves_a_receipt(self):
        # 滚动与其余输入一样经停止闩与 checks，并写回执（GHL 的 docs/maagakumasu/NO_LLM.md §6：每个输入都有回执）
        result, game, clicks, requests = self.run_customize(["scroll_down", "finish", "dialog_confirm"])
        self.assertTrue(result)
        self.assertEqual(self.controller.swipes, [(360, 900, 360, 700)])
        self.assertIn("scroll_down", [choice for _, choice, dispatched in self.decider.receipts if dispatched is True])

    def test_leaving_without_a_confirmation(self):
        result, game, clicks, requests = self.run_customize(["finish"], confirm_on_exit=False)
        self.assertTrue(result)
        self.assertEqual((clicks, len(requests)), ([(646, 979)], 1))

    def test_a_drink_popup_is_closed_with_its_cancel(self):
        result, game, clicks, requests = self.run_customize(["dialog_cancel", "finish", "dialog_confirm"], screen="drink_popup")
        self.assertTrue(result)
        self.assertEqual(clicks, [(215, 1160), (646, 979), (504, 1160)])
        # P 饮料详情只能关闭：右侧是「使う」，不提供
        self.assertEqual(requests[0], (["dialog_cancel", "wait", "stop"], "dialog_cancel"))

    def test_no_answer_closes_a_popup_then_leaves(self):
        # 没按过「終了」时弹窗按 fallback 关闭；按过之后确认
        result, game, clicks, requests = self.run_customize([None, None, None], screen="drink_popup")
        self.assertTrue(result)
        self.assertEqual(clicks, [(215, 1160), (646, 979), (504, 1160)])
        self.assertEqual([fallback for _, fallback in requests], ["dialog_cancel", "finish", "dialog_confirm"])

    def test_cancelling_the_exit_dialog_stops_exiting(self):
        # 取消「終了」的确认框后，之后误开的饮料详情没有答复时关闭而不是确认
        def popup_opens():
            self.game["screen"] = "drink_popup"
            return "tap_grid"  # 没给坐标：无效，不点击

        result, game, clicks, requests = self.run_customize(["finish", "dialog_cancel", popup_opens, None, None])
        self.assertTrue(result)
        self.assertEqual([fallback for _, fallback in requests], ["finish", "dialog_confirm", "finish", "dialog_cancel", "finish"])
        self.assertEqual(clicks, [(646, 979), (215, 1160), (215, 1160), (646, 979), (504, 1160)])

    def test_a_dialog_that_moved_is_not_tapped(self):
        # 答复期间确认框开始淡出（下移）、随后消失：两次都不点击，重新询问后再结束
        def fading():
            self.game["screen"] = "closing"
            return "dialog_confirm"

        def gone():
            self.game["screen"] = "menu"
            return "dialog_cancel"

        result, game, clicks, requests = self.run_customize(["finish", fading, gone, "finish", "dialog_confirm"])
        self.assertTrue(result)
        self.assertEqual(clicks, [(646, 979), (646, 979), (504, 1160)])

    def test_the_message_over_exit_is_dismissed(self):
        result, game, clicks, requests = self.run_customize(["dismiss", "finish", "dialog_confirm"], screen="message")
        self.assertTrue(result)
        self.assertEqual(clicks, [(360, 985), (646, 979), (504, 1160)])
        self.assertIn("dismiss", requests[0][0])
        self.assertNotIn("finish", requests[0][0])
        self.assertEqual(requests[0][1], "dismiss")

    def test_budget_spent_with_the_exit_dialog_open_still_confirms(self):
        # 决策步数用完时确认框已打开：不交还主循环（通用按钮节点会点「キャンセル」），按 fallback 确认
        result, game, clicks, requests = self.run_customize(["finish"], MAX_STEPS=1)
        self.assertTrue(result)
        self.assertEqual(game["screen"], "left")
        self.assertEqual((clicks, len(requests)), ([(646, 979), (504, 1160)], 1))

    def test_three_unusable_answers_then_leaves_without_asking(self):
        # 决策者超时（None）也算：三次后不再询问，提示点掉、按「終了」、确认
        result, game, clicks, requests = self.run_customize(["tap_grid", None, "tap_grid"], screen="message")
        self.assertTrue(result)
        self.assertEqual(game["screen"], "left")
        self.assertEqual(len(requests), 3)
        self.assertEqual(clicks, [(360, 985), (646, 979), (504, 1160)])

    def test_confirm_is_never_pressed_on_a_drink_detail(self):
        # 按过「終了」后答复期间弹窗变成 P 饮料详情（同样位置的「キャンセル」）：不按右侧的「使う」，之后只提供关闭
        def becomes_drink_detail():
            self.game["screen"] = "drink_popup"
            return "dialog_confirm"

        result, game, clicks, requests = self.run_customize(["finish", becomes_drink_detail, None, None, None])
        self.assertTrue(result)
        self.assertEqual(clicks, [(646, 979), (215, 1160), (646, 979), (504, 1160)])
        self.assertEqual(requests[2], (["dialog_cancel", "wait", "stop"], "dialog_cancel"))

    def test_an_unclosable_panel_stops_the_task_after_three_rounds(self):
        # 每轮交还主循环后主循环会立刻再进来：第三轮仍关不掉就让任务失败，等人处理
        results = [self.run_customize([], screen="stuck_panel")[0] for _ in range(3)]
        self.assertEqual(results, [True, True, False])

    def test_a_panel_closed_on_the_last_try_does_not_count(self):
        # 两轮关不掉之后，第三轮第五次才找到「×」并关掉：不算失败，不停止任务，回到画面后清零
        self.run_customize([], screen="stuck_panel")
        self.run_customize([], screen="stuck_panel")
        result, game, clicks, requests = self.run_customize(["finish", "dialog_confirm"], screen="slow_panel", misses=4)
        self.assertTrue(result)
        self.assertEqual(game["screen"], "left")
        self.assertEqual(clicks, [(360, 1160), (646, 979), (504, 1160)])
        self.assertEqual(produce_actions.ProduceCustomizeExternal._overlay_rounds, 0)

    def test_the_panel_rounds_reset_on_a_clear_screen(self):
        self.run_customize([], screen="stuck_panel")
        self.run_customize(["finish", "dialog_confirm"])
        self.assertEqual(produce_actions.ProduceCustomizeExternal._overlay_rounds, 0)

    def test_a_panel_over_the_screen_is_closed_without_asking(self):
        # 主循环的通用按钮节点在弹窗淡出时误开的履历面板：点它底部正中的「×」，不问决策者
        result, game, clicks, requests = self.run_customize(["finish", "dialog_confirm"], screen="log_panel")
        self.assertTrue(result)
        self.assertEqual(clicks, [(360, 1160), (646, 979), (504, 1160)])
        # 关面板的轮次不提问：访问的第一个请求仍是第 0 步（GHL 在第 0 步作计划；2026-10-23 续跑时第一个请求是第 1 步，没有计划）
        self.assertEqual(self.decider.steps, [0, 1])

    def test_a_panel_that_cannot_be_closed_is_handed_back(self):
        result, game, clicks, requests = self.run_customize([], screen="stuck_panel")
        self.assertTrue(result)
        self.assertEqual((clicks, requests, game["screen"]), ([], [], "stuck_panel"))

    def test_strict_the_exit_is_confirmed_by_the_decider(self):
        # 严格模式：离开特别指导之后再问一次（候选 done、wait、stop），由决策者答 done 结束；答 stop 时停止任务（--stop-after）
        result, game, clicks, requests = self.run_customize(["finish", "dialog_confirm", "done"], strict=True)
        self.assertTrue(result)
        self.assertEqual(requests[-1][0], ["done", "wait", "stop"])
        self.assertEqual(clicks, [(646, 979), (504, 1160)])
        result, game, clicks, requests = self.run_customize(["finish", "dialog_confirm", "stop"], strict=True)
        self.assertFalse(result)
        self.assertTrue(STOP["latched"])

    def test_strict_a_panel_that_cannot_be_closed_stops_the_task(self):
        # 严格模式（规则决策者）不交还原有流程：关不掉的面板落下停止闩、写停止记录，而不是返回 True 或只返回 False
        result, game, clicks, requests = self.run_customize([], screen="stuck_panel", strict=True)
        self.assertFalse(result)
        self.assertTrue(STOP["latched"])
        self.assertIn("盖住", self.decider.stopped[2])
        self.assertEqual((clicks, requests), ([], []))

    def test_ready_only_inside_guidance(self):
        # 主循环在通用按钮节点之前经此进入：特别指导画面（含被盖住时）命中，离开后不命中，未启用外部决策时不命中
        ready = produce_actions.ProduceCustomizeExternalReady()
        argv = SimpleNamespace(image=IMAGE)
        original = produce_actions.ExternalDecider
        try:
            for decider, state, hit in ((SimpleNamespace(handles=lambda kind: True), "overlay", True),
                                        (SimpleNamespace(handles=lambda kind: True), "left", False),
                                        (None, "screen", False)):
                produce_actions.ExternalDecider = SimpleNamespace(load=lambda: decider)
                with mock.patch.object(produce_actions.ProduceCustomizeExternal, "guide_state", lambda ctx, image: state):
                    self.assertEqual(ready.analyze(None, argv).box is not None, hit, (state, decider))
        finally:
            produce_actions.ExternalDecider = original

    def test_exit_never_visible_hands_back_after_the_leave_budget(self):
        result, game, clicks, requests = self.run_customize([], exit_visible=False, MAX_STEPS=2, LEAVE_STEPS=2)
        self.assertTrue(result)
        self.assertEqual((clicks, len(requests)), ([(360, 985)] * 4, 2))


class StrictStopTest(unittest.TestCase):
    """
    严格模式（--no-llm）的停止结果，八种请求（GHL 的 docs/maagakumasu/NO_LLM.md §16、STAGE2_PLAN_V2 §5.4 (d)）：答复超时（决策者不可达）、
    无效或过时的答复（不在候选中）、决策者要求停止（读取失败、GHL 不可达）都写 stopped.json、consumed 记为 stopped、落下停止闩并抛出
    RunStopped，不返回 None 让调用方执行原有逻辑；之后不再提出请求；重新载入（重启、继续）时信箱中已有 stopped.json 也一样。
    """

    KINDS = ("battle", "week", "reward", "class_option", "consult", "customize", "drink_keep", "deck_edit")

    def setUp(self):
        root = ROOT / "debug/research/produce/tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="strict_", dir=root)
        self.addCleanup(temporary.cleanup)
        self.mailbox = Path(temporary.name)
        (self.mailbox / "mode.json").write_text(json.dumps({"protocol": "no-llm-v1", "strict": True}), encoding="utf-8")
        self.config = {"enabled": True, "kinds": list(self.KINDS), "timeout_s": 600, "mailbox": str(self.mailbox.relative_to(ROOT))}
        STOP.update(latched=False, reason=None)
        self.addCleanup(STOP.update, latched=False, reason=None)
        patcher = mock.patch.object(ExternalDecider, "STRICT_TIMEOUT", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.candidates = [{"id": "a", "label": "a", "box": [1, 2, 3, 4]}, {"id": "wait", "label": "wait", "box": [0, 0, 0, 0]}]

    def decider(self):
        return ExternalDecider(self.config)

    def respond(self, response):
        old = {path.name for path in (self.mailbox / "requests").glob("*.json")}

        def responder():
            for _ in range(100):
                for path in (self.mailbox / "requests").glob("*.json"):
                    if path.name not in old and not (self.mailbox / "responses" / path.name).exists():
                        (self.mailbox / "responses").mkdir(exist_ok=True)
                        (self.mailbox / "responses" / path.name).write_text(json.dumps({"id": path.stem, **response}), encoding="utf-8")
                        return
                time.sleep(0.02)

        thread = threading.Thread(target=responder)
        thread.start()
        self.addCleanup(thread.join)

    def stopped_run(self, kind, response=None):
        """一次提问：答复为 response（None 为不答）；返回停止原因，并检查停止的记录与 consumed。"""
        STOP.update(latched=False, reason=None)
        (self.mailbox / "stopped.json").unlink(missing_ok=True)
        if response is not None:
            self.respond(response)
        with self.assertRaises(produce_decider.RunStopped) as caught:
            self.decider().ask(kind, IMAGE, self.candidates, fallback="a")
        self.assertTrue(STOP["latched"])
        record = json.loads((self.mailbox / "stopped.json").read_text(encoding="utf-8"))
        self.assertEqual(record["kind"], kind)
        newest = sorted((self.mailbox / "consumed").glob("*.json"))[-1]
        self.assertEqual(json.loads(newest.read_text(encoding="utf-8"))["source"], "stopped")
        return str(caught.exception)

    def test_every_kind_stops_on_a_timeout_an_invalid_answer_and_a_decider_stop(self):
        for kind in self.KINDS:
            self.assertIn("没有答复", self.stopped_run(kind), kind)
            self.assertIn("答复无效", self.stopped_run(kind, {"choice": "card_9"}), kind)
            self.assertIn("week not read", self.stopped_run(kind, {"choice": None, "stop": True, "reason": "GHL skipped: week not read"}), kind)

    def test_after_a_stop_no_request_is_made(self):
        self.stopped_run("battle")
        before = len(list((self.mailbox / "requests").glob("*.json")))
        for kind in self.KINDS:
            with self.assertRaises(produce_decider.RunStopped):
                self.decider().ask(kind, IMAGE, self.candidates, fallback="a")
        self.assertEqual(len(list((self.mailbox / "requests").glob("*.json"))), before)

    def test_a_latched_stop_raises_even_for_an_empty_candidate_list_and_a_stop_without_a_request_latches(self):
        # 停止闩的检查先于候选为空的返回；读不出候选时（如奖励的布局）不提请求也能停下：写 stopped.json、落下停止闩（NO_LLM.md §24）
        decider = self.decider()
        with self.assertRaises(produce_decider.RunStopped):
            decider.stop_without_request("reward", "the reward layout was not read")
        self.assertTrue(STOP["latched"])
        record = json.loads((self.mailbox / "stopped.json").read_text(encoding="utf-8"))
        self.assertEqual((record["id"], record["kind"], record["reason"]), (None, "reward", "the reward layout was not read"))
        with self.assertRaises(produce_decider.RunStopped):
            decider.ask("battle", None, [])

    def test_a_restart_or_resume_with_stopped_json_stays_stopped(self):
        # 另一个进程（watchdog 重启的 Agent、RESUME）载入配置时信箱中已有 stopped.json：落下停止闩，不提出请求
        self.stopped_run("week")
        STOP.update(latched=False, reason=None)
        config = self.mailbox / "decider.json"
        config.write_text(json.dumps(self.config), encoding="utf-8")
        with mock.patch.object(produce_decider, "CONFIG_PATH", config):
            ExternalDecider._cached, ExternalDecider._cached_mtime = None, None
            loaded = ExternalDecider.load()
            self.addCleanup(setattr, ExternalDecider, "_cached_mtime", None)
            self.assertTrue(STOP["latched"])
            before = len(list((self.mailbox / "requests").glob("*.json")))
            with self.assertRaises(produce_decider.RunStopped):
                loaded.ask("battle", IMAGE, self.candidates, fallback="a")
            self.assertEqual(len(list((self.mailbox / "requests").glob("*.json"))), before)

    def test_a_valid_answer_is_logged_with_its_source(self):
        # 不用回执的种类在采用答复时写 consumed，记下答复的来源（ghl、harness-rule）；逐步画面仍由回执写
        self.respond({"choice": "a", "source": "harness-rule"})
        chosen = self.decider().ask("battle", IMAGE, self.candidates, fallback="a")
        self.assertEqual(chosen["id"], "a")
        record = json.loads(next((self.mailbox / "consumed").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual((record["choice"], record["source"], record["via"]), ("a", "decider", "harness-rule"))
        self.respond({"choice": "a", "source": "rule"})
        self.decider().ask("consult", IMAGE, self.candidates, fallback="a")
        self.assertEqual(len(list((self.mailbox / "consumed").glob("*.json"))), 1)

    def test_the_runner_finds_the_stop_file_only_when_the_decider_is_enabled(self):
        sys.path.insert(0, str(ROOT / "tools" / "headless"))
        import run as runner

        root = self.mailbox / "root"
        (root / "config").mkdir(parents=True)
        (root / "config" / "decider.json").write_text(json.dumps({"enabled": True, "mailbox": "mb"}), encoding="utf-8")
        self.assertEqual(runner.stop_file(root), root / "mb" / "stopped.json")
        (root / "config" / "decider.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
        self.assertIsNone(runner.stop_file(root))
        (root / "mb").mkdir()
        (root / "mb" / "stopped.json").write_text(json.dumps({"kind": "battle", "id": "r1", "reason": "x"}), encoding="utf-8")
        self.assertEqual(runner.stop_reason(root / "mb" / "stopped.json"), "battle r1: x")


class ConsultStrictRouteTest(unittest.TestCase):
    """
    严格模式下主循环看到相谈画面时走规则决策者的处理，不走原有的商店节点（ProduceShoppingBuy 等会按模板购买）：
    节点在 ProduceEntry 的 next 中排在 ProduceShoppingFlag 之前；识别只在严格模式、相谈画面时命中。
    """

    def test_the_strict_node_comes_before_the_old_shop_flag(self):
        pipeline = json.loads((ROOT / "assets" / "resource" / "base" / "pipeline" / "Produce.json").read_text(encoding="utf-8"))
        following = pipeline["ProduceEntry"]["next"]
        self.assertLess(following.index("[JumpBack]ProduceConsultExternalStrict"), following.index("[JumpBack]ProduceShoppingFlag"))
        node = pipeline["ProduceConsultExternalStrict"]
        self.assertEqual(node["recognition"]["param"]["custom_recognition"], "ProduceConsultStrictReady")
        self.assertEqual(node["action"]["param"]["custom_action"], "ProduceConsultExternal")

    def test_hits_only_in_strict_mode_on_the_consult_screen(self):
        ready = produce_actions.ProduceConsultStrictReady()
        argv = SimpleNamespace(image=IMAGE)
        original = produce_actions.ExternalDecider
        try:
            for strict, shop, hit in ((True, True, True), (True, False, False), (False, True, False)):
                decider = SimpleNamespace(strict=strict, handles=lambda kind: True)
                produce_actions.ExternalDecider = SimpleNamespace(load=lambda decider=decider: decider)
                context = SimpleNamespace(run_recognition=lambda name, image, shop=shop: SimpleNamespace(hit=shop))
                self.assertEqual(ready.analyze(context, argv).box is not None, hit, (strict, shop))
            produce_actions.ExternalDecider = SimpleNamespace(load=lambda: None)
            self.assertIsNone(ready.analyze(SimpleNamespace(run_recognition=lambda *a, **k: SimpleNamespace(hit=True)), argv).box)
        finally:
            produce_actions.ExternalDecider = original


def reward_frame(brightness, offers=3):
    """合成奖励画面：详情面板亮度与可定位的候选数（候选定位由测试替换）。"""
    image = np.full((1280, 720, 3), brightness, dtype=np.uint8)
    image[0, 0, 0] = offers
    return image


class SequenceController(FakeController):
    """按顺序返回截图，最后一张重复使用。"""

    def __init__(self, frames):
        super().__init__()
        self.frames = list(frames)

    def post_screencap(self):
        frame = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        return SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: frame))


class RewardScreenTest(unittest.TestCase):
    """领取后的淡出画面仍能定位到候选框：等待面板正常显示，画面离开后不再点击或询问。"""

    def setUp(self):
        layout = lambda image: {"candidates": [{"candidate_id": f"reward_{i + 1}", "box": [100 + 160 * i, 820, 130, 130]} for i in range(image[0, 0, 0])]}
        for name, value in (("reward_layout", layout), ("ExternalDecider", SimpleNamespace(load=lambda: self.decider))):
            original = getattr(produce_actions, name)
            setattr(produce_actions, name, value)
            self.addCleanup(setattr, produce_actions, name, original)
        self.decider = ScriptedDecider([{"id": "reward_2"}])
        self.action = produce_actions.ProduceChooseRewardExternal()
        self.action.SETTLE_TIMEOUT, self.action.PREVIEW_DELAY = 0.5, 0

    def context(self, frames):
        controller = SequenceController(frames)
        return SimpleNamespace(tasker=SimpleNamespace(controller=controller, stopping=False)), controller

    def test_fading_screen_that_leaves_is_not_tapped(self):
        context, controller = self.context([reward_frame(190), reward_frame(120, offers=0)])
        self.assertTrue(self.action.run(context, None))
        self.assertEqual((controller.clicks, self.decider.requests), ([], []))

    def test_waits_for_next_reward_to_appear(self):
        context, controller = self.context([reward_frame(190), reward_frame(255)])
        image, offers = self.action._settled_offers(context)
        self.assertEqual(len(offers), 3)
        self.assertEqual(int(image[600, 300, 0]), 255)

    def test_dim_panel_past_timeout_hands_back_to_old_choice(self):
        context, controller = self.context([reward_frame(190)])
        self.assertIsNone(self.action._settled_offers(context)[1])

    def test_screen_leaving_during_preview_stops_tapping(self):
        context, controller = self.context([reward_frame(255), reward_frame(255), reward_frame(120, offers=0)])
        self.assertTrue(self.action.run(context, None))
        self.assertEqual(len(controller.clicks), 2)
        self.assertEqual(self.decider.requests, [])


def ocr_token(text, box, confidence=1.0):
    return {"text": text, "box": box, "confidence": confidence}


# 奖励画面底部一行（合成的框，按真实画面的布局）：左「カード除去」与其剩余次数，中「受け取る」，右「再抽選」与其剩余次数。
def offer_bottom_row(rerolls=4, removals=1):
    return [
        ocr_token("カード除去", [77, 1080, 118, 26]), ocr_token(f"あと{removals}回", [87, 1044, 82, 27]), ocr_token("受け取る", [299, 1078, 116, 33]),
        ocr_token(f"あと{rerolls}回", [568, 1043, 84, 30]), ocr_token("再抽選", [574, 1079, 71, 31]),
    ]


class OfferChangeReadingTest(unittest.TestCase):
    """奖励画面的再抽選、カード除去按钮与剩余次数，按钮是否可用，候选图标是否换了。"""

    def test_buttons_and_counts(self):
        self.assertEqual(
            produce_actions.offer_change_buttons(offer_bottom_row()),
            {"reroll": {"box": [574, 1079, 71, 31], "left": 4}, "remove": {"box": [77, 1080, 118, 26], "left": 1}},
        )
        # 饮料奖励只有「受け取る」；剩余次数读不到（或置信度低）时不收该按钮。
        self.assertEqual(produce_actions.offer_change_buttons([ocr_token("受け取る", [299, 1078, 116, 33])]), {})
        tokens = offer_bottom_row()
        tokens[4 - 1] = ocr_token("あと4回", [568, 1043, 84, 30], 0.5)
        self.assertEqual(set(produce_actions.offer_change_buttons(tokens)), {"remove"})

    def test_button_enabled_by_its_background(self):
        image = np.full((1280, 720, 3), 255, dtype=np.uint8)
        self.assertTrue(produce_actions.button_enabled(image, [77, 1080, 118, 26]))
        image[1060:1120, 50:210] = 187
        self.assertFalse(produce_actions.button_enabled(image, [77, 1080, 118, 26]))
        # OCR 的框含左侧「⊖」图标（x 更小）时同样按文字上方的底色判断。
        self.assertFalse(produce_actions.button_enabled(image, [63, 1079, 133, 30]))

    def test_icon_interiors_changed(self):
        boxes = [[100 + 160 * i, 820, 130, 130] for i in range(3)]
        before, after = change_frame((10, 20, 30)), change_frame((10, 99, 30))
        self.assertEqual(produce_actions.offer_icons_changed(before, after, boxes), [1])
        self.assertEqual(produce_actions.offer_icons_changed(before, before.copy(), boxes), [])


def offer_row(frames, art=(True, True, True), x0=157, pitch=139):
    """合成奖励画面的一行候选（720x1280，白底）：frames 为各张的边框，"grey" 为灰色框、"silver" 为认不出的浅色框、
    None 为空位；art 为各位置内部是否画卡面（彩色条纹）。卡宽 128，y 820。"""
    image = np.full((1280, 720, 3), 255, dtype=np.uint8)
    for i, (frame, painted) in enumerate(zip(frames, art)):
        x = x0 + i * pitch
        if painted:
            for k in range(0, 128, 8):
                image[820 + 6:820 + 122, x + 6 + k // 2:x + 10 + k // 2] = (40, 160, 230) if k % 16 else (230, 80, 40)
                image[820 + 6 + k:820 + 10 + k, x + 6:x + 122] = (30, 200, 90)
        color = {"grey": (120, 120, 120), "silver": (225, 220, 235)}.get(frame)
        if color:
            image[820:948, x:x + 4] = image[820:948, x + 124:x + 128] = color
            image[820:824, x:x + 128] = image[944:948, x:x + 128] = color
    return image


class RewardLayoutTest(unittest.TestCase):
    """奖励候选的定位：认出灰色边框的卡定间距，边框认不出但像卡面的位置补位，空位与只认出一张时不补。"""

    def boxes(self, image):
        layout = produce_actions.reward_layout(image)
        return [c["box"][0] for c in layout["candidates"]], layout.get("filled"), layout["status"]

    def test_three_grey_frames(self):
        self.assertEqual(self.boxes(offer_row(("grey", "grey", "grey")))[:2], ([157, 296, 435], []))

    def test_a_card_between_two_frames_is_filled(self):
        # 中间的卡边框认不出：两张相距两个间距，中间像卡面就补上
        self.assertEqual(self.boxes(offer_row(("grey", "silver", "grey")))[:2], ([157, 296, 435], [1]))

    def test_a_card_at_the_edge_is_filled(self):
        # 边上的卡边框认不出：两张相邻认出，旁边像卡面的位置补上（以前只给两张候选）
        self.assertEqual(self.boxes(offer_row(("silver", "grey", "grey")))[:2], ([157, 296, 435], [0]))

    def test_empty_slots_are_not_filled(self):
        # 两张候选居中：两旁是对话框底色，不补
        self.assertEqual(self.boxes(offer_row(("grey", "grey"), (True, True), x0=227))[:2], ([227, 366], []))

    def test_a_gap_that_is_not_a_card_breaks_the_row(self):
        # 两张认出的卡之间是空白：不是一行相连的候选，不给布局
        self.assertEqual(self.boxes(offer_row(("grey", None, "grey"), (True, False, True)))[0], [])

    def test_one_frame_is_not_enough(self):
        # 只认出一张的边框时不补位（特别指导的卡牌网格、相谈的列表也会这样）
        self.assertEqual(self.boxes(offer_row(("silver", "grey", "silver")))[2], "ambiguous_frames")

    def test_a_neighbour_frame_clipped_by_the_selection_still_fits(self):
        # 选中项的括号遮掉邻卡左边框几个像素：认出的框 x 偏 3、宽少 3，差不齐也按平均间距对上
        image = offer_row(("grey", "grey", "grey"))
        image[820:948, 296:300] = 255
        image[820:948, 299:303] = (120, 120, 120)
        image[820:824, 296:299] = image[944:948, 296:299] = 255
        self.assertEqual(self.boxes(image)[0], [157, 296, 435])


def change_frame(cards=(10, 20, 30), rerolls=4, removals=1, dialog=False, grey_remove=False):
    """合成奖励画面：image[0, 0..3, 0] 依次为候选数、是否对话框、再抽選与カード除去的剩余次数；候选图标内部按 cards 着色。"""
    image = np.full((1280, 720, 3), 255, dtype=np.uint8)
    image[0, 0, 0], image[0, 1, 0], image[0, 2, 0], image[0, 3, 0] = len(cards), int(dialog), rerolls, removals
    for i, value in enumerate(cards):
        image[838:932, 118 + 160 * i:212 + 160 * i] = value
    if grey_remove:
        image[1060:1120, 50:210] = 187
    return image


def notice_frame():
    """除去后的画面：奖励面板不在（暗），画面下方是「…を除去しました」提示条（image[0, 4, 0] 标记）。"""
    image = change_frame(cards=())
    image[490:770, 80:640] = 60
    image[0, 4, 0] = 1
    return image


def fake_offer_ocr(context, image, roi):
    """替身 OCR：奖励画面底部一行（剩余次数取自画面标记）；对话框画面读不到；有提示条标记时读到除去的提示。"""
    if roi == produce_actions.ProduceChooseRewardExternal.NOTICE_ROI:
        return [ocr_token("本番前夜を除去しました", [117, 973, 290, 30])] if image[0, 4, 0] else []
    return offer_bottom_row(int(image[0, 2, 0]), int(image[0, 3, 0])) if roi == produce_actions.OFFER_CHANGE_ROI and not image[0, 1, 0] else []


class ChangeDecider(ScriptedDecider):
    def __init__(self, answers):
        super().__init__(answers)
        self.changes = []

    def record_change(self, request_id, record, frames):
        self.changes.append({**record, "shots": len(frames)})


class RewardChangeTest(unittest.TestCase):
    """再抽選与カード除去：作为候选交给决策者，按答复点击，遇确认对话框点确认，候选换了才算生效；未生效时下次不再提供。"""

    def setUp(self):
        layout = lambda image: {"candidates": [{"candidate_id": f"reward_{i + 1}", "box": [100 + 160 * i, 820, 130, 130]} for i in range(image[0, 0, 0])]}
        for name, value in (("reward_layout", layout), ("ExternalDecider", SimpleNamespace(load=lambda: self.decider))):
            original = getattr(produce_actions, name)
            setattr(produce_actions, name, value)
            self.addCleanup(setattr, produce_actions, name, original)
        cls = produce_actions.ProduceChooseRewardExternal
        cls._no_changes_next = False
        self.addCleanup(setattr, cls, "_no_changes_next", False)
        self.action = cls()
        self.action.SETTLE_TIMEOUT, self.action.PREVIEW_DELAY, self.action.CHANGE_POLL, self.action.CHANGE_TIMEOUT = 0.5, 0, 0, 1.0
        self.action.RECOVER_POLL = 0
        self.action._ocr = fake_offer_ocr
        # 替身对话框识别：对话框画面左下的「キャンセル」（相谈「交換確認」的位置）
        self.action._dialog_cancel = lambda context, image: [112, 1127, 207, 66] if image[0, 1, 0] else None

    def run_with(self, answers, frames, result=True, stop_at=None):
        """stop_at：第几张截图之后任务进入停止状态。"""
        self.decider = ChangeDecider(answers)
        controller = SequenceController(frames)
        none = lambda *args, **kwargs: None
        self.stopped = []
        tasker = SimpleNamespace(controller=controller, stopping=False, post_stop=lambda: self.stopped.append(True))
        if stop_at is not None:
            screencap, shots = controller.post_screencap, []

            def counted():
                shots.append(1)
                tasker.stopping = len(shots) >= stop_at
                return screencap()

            controller.post_screencap = counted
        context = SimpleNamespace(tasker=tasker, run_recognition=none, run_task=none)
        self.assertEqual(self.action.run(context, None), result)
        return controller

    def test_reroll_without_a_dialog(self):
        shown = change_frame()
        controller = self.run_with([{"id": "reroll"}], [shown] * 4 + [change_frame((40, 50, 60), rerolls=3)])
        kind, ids, _ = self.decider.requests[0]
        self.assertEqual(ids, ["reward_1", "reward_2", "reward_3", "reroll", "remove_1", "remove_2", "remove_3"])
        # 三次预览，再点「再抽選」：新候选在连续两张截图中一致后交回主循环。
        self.assertEqual(controller.clicks[3:], [(609, 1094)])
        self.assertEqual(self.decider.changes[0]["outcome"], "offer slots changed [1, 2, 3], the count fell")
        self.assertFalse(produce_actions.ProduceChooseRewardExternal._no_changes_next)

    def test_a_count_that_falls_before_the_new_cards_does_not_end_the_wait(self):
        shown = change_frame()
        self.run_with([{"id": "reroll"}], [shown] * 4 + [change_frame(rerolls=3)] * 3 + [change_frame((40, 50, 60), rerolls=3)])
        # 三张旧候选（次数已减）之后，新候选连续两张才算生效。
        self.assertEqual((self.decider.changes[0]["outcome"], self.decider.changes[0]["shots"]), ("offer slots changed [1, 2, 3], the count fell", 5))

    def test_new_cards_must_settle_through_an_animation(self):
        # 换牌动画中的两张不同的中间画面不算停稳：最后一组连续两张一致才算生效。
        shown = change_frame()
        frames = [shown] * 4 + [change_frame((40, 50, 60), rerolls=3), change_frame((90, 100, 110), rerolls=3), change_frame((140, 150, 160), rerolls=3)]
        self.run_with([{"id": "reroll"}], frames)
        self.assertEqual((self.decider.changes[0]["outcome"], self.decider.changes[0]["shots"]), ("offer slots changed [1, 2, 3], the count fell", 4))

    def test_a_removal_that_shrinks_the_offer(self):
        # 除去最后一张后不补抽、只剩两张：候选数变了，算生效。
        shown = change_frame()
        self.run_with([{"id": "remove_3"}], [shown] * 4 + [shown, change_frame((10, 20), removals=0)])
        self.assertTrue(self.decider.changes[0]["outcome"].startswith("offer slots changed [1, 2, 3]"))

    def test_a_screen_that_cannot_be_recovered_stops_the_task(self):
        # 点击后画面既不是奖励画面也没有可关的对话框（例如没有「キャンセル」的弹窗）：停止任务，等人处理。
        unknown = change_frame()
        unknown[490:770, 80:640] = 60
        self.run_with([{"id": "reroll"}], [change_frame()] * 4 + [unknown], result=False)
        self.assertEqual(self.stopped, [True])
        self.assertTrue(self.decider.changes[0]["outcome"].startswith("the offer did not change"))

    def test_a_stop_before_the_button_tap_taps_nothing_more(self):
        # 选中所除的卡之后任务停止：不再点「カード除去」。
        shown = change_frame()
        controller = self.run_with([{"id": "remove_2"}], [shown] * 6, result=False, stop_at=5)
        self.assertEqual(controller.clicks[3:], [(325, 885)])

    def test_removal_selects_the_card_and_confirms_the_dialog(self):
        shown = change_frame()
        frames = [shown] * 4 + [shown, change_frame(dialog=True), change_frame((10, 99, 30), removals=0)]
        controller = self.run_with([{"id": "remove_2"}], frames)
        # 选中第 2 张，点「カード除去」，点对话框右侧（与「キャンセル」对称）的确认。
        self.assertEqual(controller.clicks[3:], [(325, 885), (136, 1093), (504, 1160)])
        self.assertEqual(self.decider.changes[0]["outcome"], "offer slots changed [2], the count fell")

    def test_the_removal_notice_is_dismissed(self):
        # 除去确认后先回到下面的画面并显示「…を除去しました」：点掉一次（提示淡出时不再点），奖励画面换上补抽的卡才算生效
        shown = change_frame()
        frames = [shown] * 4 + [shown, change_frame(dialog=True), notice_frame(), notice_frame(), change_frame((10, 99, 30), removals=0)]
        controller = self.run_with([{"id": "remove_2"}], frames)
        self.assertEqual(controller.clicks[3:], [(325, 885), (136, 1093), (504, 1160), (360, 985)])
        self.assertEqual(self.decider.changes[0]["outcome"], "offer slots changed [2], the count fell")
        self.assertEqual(self.decider.changes[0]["steps"][-1]["what"], "dismiss the removal notice")

    def test_a_notice_that_stays_is_tapped_at_most_twice(self):
        # 提示一直不消失：等待超时、回到奖励画面也不成，任务停止；两处共用点击次数，至多点两次
        shown = change_frame()
        self.action.NOTICE_RETAP = 0
        frames = [shown] * 4 + [shown, change_frame(dialog=True)] + [notice_frame()] * 20
        controller = self.run_with([{"id": "remove_2"}], frames, result=False)
        self.assertEqual(controller.clicks[3:].count((360, 985)), 2)
        self.assertEqual(self.stopped, [True])

    def test_a_take_runs_the_confirm_as_external(self):
        # 按答复领取时领取确认知道是外部决策（不记「未接管」的警告）；领取后复位
        seen = []
        shown = change_frame()
        self.decider = ChangeDecider([{"id": "reward_2"}])
        controller = SequenceController([shown])
        tasker = SimpleNamespace(controller=controller, stopping=False, post_stop=lambda: None)
        context = SimpleNamespace(tasker=tasker, run_recognition=lambda *a, **k: None,
                                  run_task=lambda *a, **k: seen.append(produce_actions.ProduceChooseRewardExternal._taking))
        self.assertTrue(self.action.run(context, None))
        self.assertEqual(seen, [True])
        self.assertFalse(produce_actions.ProduceChooseRewardExternal._taking)

    def test_unconfirmed_change_is_not_offered_next_time(self):
        shown = change_frame()
        self.run_with([{"id": "reroll"}], [shown])
        self.assertTrue(self.decider.changes[0]["outcome"].startswith("the offer did not change"))
        self.run_with([{"id": "reward_1"}], [shown])
        self.assertEqual(self.decider.requests[0][1], ["reward_1", "reward_2", "reward_3"])
        self.assertFalse(produce_actions.ProduceChooseRewardExternal._no_changes_next)

    def test_removal_button_disabled_is_not_tapped(self):
        shown = change_frame()
        controller = self.run_with([{"id": "remove_1"}], [shown] * 4 + [change_frame(grey_remove=True)])
        self.assertEqual(controller.clicks[3:], [(165, 885)])
        self.assertEqual(self.decider.changes[0]["outcome"], "カード除去 not enabled with the card selected")

    def test_no_counts_left_no_candidates(self):
        self.run_with([{"id": "reward_2"}], [change_frame(rerolls=0, removals=0)])
        self.assertEqual(self.decider.requests[0][1], ["reward_1", "reward_2", "reward_3"])


LEGEND_NAMES = ("エクセレント♪", "究極スマイル", "最強パフォーマー", "私が最強!", "輝きの到達点")


def legend_frame(cards=5, selected=None, enabled=None, gap=None, header=True):
    """
    合成的 Legend 技能卡选择画面（按真实画面的布局）：网格中白框的卡，选中项四角的橙色括号，底部「獲得」按钮（可用为亮橙）。
    左上角像素记下标题是否在（[0, 0]）与选中的第几张（[0, 1]，0 为未选），供替身识别使用。
    """
    image = np.full((1280, 720, 3), 90, dtype=np.uint8)
    for index in range(cards + (gap is not None)):
        if index == gap:
            continue
        x, y = 47 + 160 * (index % 4), 405 + 160 * (index // 4)
        image[y:y + 145, x:x + 146] = 255
        image[y + 4:y + 141, x + 4:x + 142] = (140, 60, 180)
    if selected is not None:
        x, y = 47 + 160 * (selected % 4), 405 + 160 * (selected // 4)
        orange = (40, 150, 255)  # BGR
        corners = ((x - 10, y - 10, 1, 1), (x + 156, y - 10, -1, 1), (x - 10, y + 155, 1, -1), (x + 156, y + 155, -1, -1))
        for cx, cy, dx, dy in corners:
            xs = sorted((cx, cx + dx * 36))
            ys = sorted((cy, cy + dy * 36))
            image[min(cy, cy + dy * 6):max(cy, cy + dy * 6), xs[0]:xs[1]] = orange
            image[ys[0]:ys[1], min(cx, cx + dx * 6):max(cx, cx + dx * 6)] = orange
    enabled = selected is not None if enabled is None else enabled
    image[1120:1198, 232:488] = (59, 138, 255) if enabled else (77, 113, 186)
    image[0, 0] = 1 if header else 0
    image[0, 1] = 0 if selected is None else selected + 1
    return image


class LegendPickLayoutTest(unittest.TestCase):
    """Legend 技能卡选择画面的定位：网格中从第一格起连续的卡、选中项（四角括号）与「獲得」是否可用。"""

    def test_five_cards_in_two_rows(self):
        layout = produce_actions.legend_pick_layout(legend_frame())
        self.assertEqual([c["box"][:2] for c in layout["candidates"]], [[47, 405], [207, 405], [367, 405], [527, 405], [47, 565]])
        self.assertEqual((layout["selected_index"], layout["take_enabled"]), (None, False))

    def test_the_selected_card_and_the_button(self):
        for index in range(5):
            layout = produce_actions.legend_pick_layout(legend_frame(selected=index))
            self.assertEqual((layout["selected_index"], layout["take_enabled"]), (index, True))

    def test_a_gap_in_the_grid_gives_no_cards(self):
        self.assertEqual(produce_actions.legend_pick_layout(legend_frame(cards=4, gap=2))["candidates"], [])

    def test_no_cards(self):
        layout = produce_actions.legend_pick_layout(legend_frame(cards=0))
        self.assertEqual((layout["candidates"], layout["status"]), ([], "no_cards"))


class LegendScreen(FakeController):
    """点卡则选中该卡，选中后点「獲得」则离开画面；ignore_card_taps 次点卡不生效，leave_after 次点击后画面离开。"""

    def __init__(self, cards=5, ignore_card_taps=0, leave_after=None):
        super().__init__()
        self.cards, self.selected, self.left = cards, None, False
        self.ignore_card_taps, self.leave_after = ignore_card_taps, leave_after

    def post_screencap(self):
        frame = legend_frame(cards=0, header=False) if self.left else legend_frame(self.cards, self.selected)
        return SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: frame))

    def post_click(self, x, y):
        self.clicks.append((x, y))
        for index in range(self.cards):
            gx, gy = 47 + 160 * (index % 4), 405 + 160 * (index // 4)
            if gx <= x <= gx + 146 and gy <= y <= gy + 145:
                if self.ignore_card_taps:
                    self.ignore_card_taps -= 1
                else:
                    self.selected = index
        if 232 <= x <= 488 and 1120 <= y <= 1198 and self.selected is not None:
            self.left = True
        if self.leave_after is not None and len(self.clicks) >= self.leave_after:
            self.left = True
        return SimpleNamespace(wait=lambda: None)


def legend_recognition(name, image, pipeline_override=None):
    """替身识别：标题看合成画面左上角的标记，卡名按标记的选中项给出。"""
    if name == "ProduceLegendPickFlag":
        return SimpleNamespace(hit=bool(image[0, 0, 0]))
    selected = int(image[0, 1, 0])
    results = [SimpleNamespace(text=LEGEND_NAMES[selected - 1], score=0.99, box=[190, 108, 200, 34])] if selected else []
    return SimpleNamespace(hit=bool(results), all_results=results)


class LegendPickTest(unittest.TestCase):
    """Legend 技能卡选择：逐张预览读卡名后作为 reward 请求询问，按答复选中、核对后按「獲得」；没有答复或外部决策未启用时选第一张。"""

    TAKE = (360, 1159)

    def setUp(self):
        original = produce_actions.ExternalDecider
        produce_actions.ExternalDecider = SimpleNamespace(load=lambda: self.decider)
        self.addCleanup(setattr, produce_actions, "ExternalDecider", original)
        self.action = produce_actions.ProduceLegendPick()
        self.action.PREVIEW_DELAY = self.action.POLL = 0
        self.action.SETTLE_TIMEOUT = self.action.LEAVE_TIMEOUT = 0.05

    def run_with(self, answers, screen=None, kinds=("reward",)):
        self.decider = None if answers is None else ScriptedDecider(answers)
        if self.decider is not None:
            self.decider.handles = lambda kind: kind in kinds
        screen = screen or LegendScreen()
        context = SimpleNamespace(tasker=SimpleNamespace(controller=screen, stopping=False), run_recognition=legend_recognition)
        self.assertTrue(self.action.run(context, None))
        return screen

    def test_the_answer_is_selected_and_taken(self):
        screen = self.run_with([{"id": "reward_3"}])
        kind, ids, state = self.decider.requests[0]
        self.assertEqual((kind, ids), ("reward", [f"reward_{i}" for i in range(1, 6)]))
        self.assertEqual(state, {"screen": "legend_pick", "names": list(LEGEND_NAMES)})
        previews = [(120, 477), (280, 477), (440, 477), (600, 477), (120, 637)]
        self.assertEqual(screen.clicks, previews + [(440, 477), self.TAKE])
        self.assertTrue(screen.left)

    def test_no_answer_takes_the_first(self):
        screen = self.run_with([None])
        self.assertEqual(screen.clicks[-2:], [(120, 477), self.TAKE])

    def test_without_the_decider_the_first_is_taken_without_previews(self):
        self.assertEqual(self.run_with(None).clicks, [(120, 477), self.TAKE])
        # 外部决策不处理 reward 时同样
        self.assertEqual(self.run_with([], kinds=("battle",)).clicks, [(120, 477), self.TAKE])

    def test_a_card_not_selected_is_tapped_again_before_the_button(self):
        screen = self.run_with(None, LegendScreen(ignore_card_taps=1))
        self.assertEqual(screen.clicks, [(120, 477), (120, 477), self.TAKE])

    def test_screen_leaving_during_preview_stops_tapping(self):
        screen = self.run_with([{"id": "reward_3"}], LegendScreen(leave_after=2))
        self.assertEqual((len(screen.clicks), self.decider.requests), (2, []))

    def test_no_grid_hands_back_without_tapping(self):
        screen = self.run_with([{"id": "reward_1"}], LegendScreen(cards=0))
        self.assertEqual((screen.clicks, self.decider.requests), ([], []))


class MailboxTest(unittest.TestCase):
    def setUp(self):
        root = ROOT / "debug/research/produce/tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="decider_", dir=root)
        self.addCleanup(temporary.cleanup)
        self.mailbox = Path(temporary.name)
        self.decider = ExternalDecider({"kinds": ["battle"], "timeout_s": 3, "mailbox": str(self.mailbox.relative_to(ROOT))})
        self.candidates = [{"id": "card_0", "label": "出牌", "box": [1, 2, 3, 4]}, {"id": "skip", "label": "跳过回合", "box": [5, 6, 7, 8]}]

    def answer_with(self, response):
        """模拟外部决策者：等待请求出现后写入答复。"""

        def responder():
            for _ in range(100):
                requests = list((self.mailbox / "requests").glob("*.json"))
                if requests:
                    request = json.loads(requests[0].read_text(encoding="utf-8"))
                    (self.mailbox / "responses").mkdir(exist_ok=True)
                    (self.mailbox / "responses" / requests[0].name).write_text(json.dumps({"id": request["id"], **response}), encoding="utf-8")
                    return
                time.sleep(0.05)

        thread = threading.Thread(target=responder)
        thread.start()
        self.addCleanup(thread.join)

    def consumed(self):
        """consumed/ 中的实际采用记录（按请求顺序），只取 choice 与 source。"""
        return [
            (record["choice"], record["source"])
            for record in (json.loads(path.read_text(encoding="utf-8")) for path in sorted((self.mailbox / "consumed").glob("*.json")))
        ]

    def test_valid_answer_returns_candidate_with_point(self):
        self.answer_with({"choice": "skip", "reason": "r", "x": 10, "y": 20})
        chosen = self.decider.ask("battle", IMAGE, self.candidates, fallback="card_0", extra_images={"offer1": IMAGE})
        self.assertEqual((chosen["id"], chosen["point"], chosen["reason"]), ("skip", [10, 20], "r"))
        request = json.loads(next((self.mailbox / "requests").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(request["fallback"], "card_0")
        self.assertTrue((self.mailbox / request["frame"]).exists())
        self.assertTrue((self.mailbox / request["extra_frames"]["offer1"]).exists())
        self.assertEqual(self.consumed(), [("skip", "decider")])

    def test_the_rule_answers_toggle_state_reaches_the_handler(self):
        # 规则决策者的答复给出勾选框此刻应有的状态（ticked）：ask() 交给饮料保留的处理，新截图上已不是这个状态就不切换
        self.answer_with({"choice": "skip", "reason": "r", "ticked": False, "checks": [{"roi": [0, 0, 1, 1], "text": "x"}], "strict": True})
        chosen = self.decider.ask("battle", IMAGE, self.candidates)
        self.assertEqual((chosen["ticked"], chosen["strict"], chosen["checks"][0]["text"]), (False, True, "x"))

    def test_unknown_choice_is_rejected(self):
        self.answer_with({"choice": "card_9"})
        self.assertIsNone(self.decider.ask("battle", IMAGE, self.candidates))
        # 答复不在候选中：Agent 回退原有逻辑，记录为 invalid。
        self.assertEqual(self.consumed(), [(None, "invalid")])

    def test_session_ids_keep_the_request_order(self):
        # 时钟回拨后重新载入：会话号仍晚于信箱中已有的请求。
        (self.mailbox / "requests").mkdir(exist_ok=True)
        (self.mailbox / "requests" / "20991231-235959-00007.json").write_text("{}", encoding="utf-8")
        self.assertEqual(_next_session(self.mailbox), "21000101-000000")
        session = ExternalDecider({"kinds": ["battle"], "mailbox": str(self.mailbox.relative_to(ROOT))}).session
        self.assertGreater(session, "20991231-235959")

    def test_timeout_and_stopping(self):
        self.decider.timeout = 0.3
        self.assertIsNone(self.decider.ask("battle", IMAGE, self.candidates))
        self.decider.timeout = 30
        self.assertIsNone(self.decider.ask("battle", IMAGE, self.candidates, stopping=lambda: True))
        self.assertEqual(self.consumed(), [(None, "timeout"), (None, "stopped")])


def ghl(task, probabilities, option_live, **extra):
    """GHL 实况桥的一条答复。"""
    options = [[key, f"option {key}"] for key in option_live]
    return {"id": "r1", "task": task, "options": options, "optionLive": option_live, "decider": {"key": max(probabilities, key=probabilities.get), "probabilities": probabilities}, **extra}


def ghl_pick(task, *options):
    """GHL 的答复：options 为 (候选, 选项说明)，决策模型选第一项。"""
    keys = [str(index + 1) for index in range(len(options))]
    probabilities = {key: 0.8 if key == "1" else 0.2 / (len(options) - 1) for key in keys}
    texts = [[key, text] for key, (_, text) in zip(keys, options)]
    return ghl(task, probabilities, {key: live for key, (live, _) in zip(keys, options)}, options=texts)


def temporary_mailbox(test, prefix):
    """debug/research/produce/tests/ 下的临时信箱，测试结束后删除。"""
    root = ROOT / "debug/research/produce/tests"
    root.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(prefix=prefix, dir=root)
    test.addCleanup(temporary.cleanup)
    mailbox = Path(temporary.name)
    for sub in ("requests", "responses", "consumed", "ghl"):
        (mailbox / sub).mkdir()
    return mailbox


def decider_args(mailbox, *flags):
    """外部决策者的命令行参数：临时信箱，Agent 等待 600 秒（不读 config/decider.json）。"""
    return parse_args(["--mailbox", str(mailbox), "--agent-timeout", "600", *flags])


def write_request(mailbox, request_id, kind, candidates, fallback, age=0.0, **extra):
    """写入 age 秒前提出的请求；age 为 None 时没有 created_at（旧请求）。"""
    request = {"id": request_id, "kind": kind, "frame": f"frames/{request_id}.png", "candidates": candidates, "fallback": fallback, **extra}
    if age is not None:
        request["created_at"] = time.time() - age
    path = mailbox / "requests" / f"{request_id}.json"
    path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    return path


def summary_lines(text):
    """提示中「Decided without you」一段的各行，没有时为空。"""
    _, _, tail = text.partition("Decided without you")
    return tail.splitlines()[1:]


class GhlFirstTest(unittest.TestCase):
    battle = {"id": "r1", "kind": "battle", "candidates": [{"id": "card_0"}, {"id": "card_1"}, {"id": "drink_0"}, {"id": "skip"}], "fallback": "card_0"}
    scope = {"exam", "lesson", "week", "offer"}

    def test_best_candidate_the_harness_offers(self):
        # 决策模型的首选（重抽）没有候选：取可执行候选中概率最高的一项。
        answer = ghl("ghl/battle-exam", {"1": 0.5, "2": 0.3, "3": 0.2}, {"1": None, "2": "card_1", "3": "skip"})
        choice, _ = ghl_choice(answer, self.battle, self.scope)
        self.assertEqual(choice["choice"], "card_1")
        self.assertIn("not offered", choice["reason"])

    def test_no_drinks_in_lessons(self):
        answer = ghl("ghl/battle-lesson", {"1": 0.6, "2": 0.3}, {"1": "drink_0", "2": "card_0"})
        self.assertEqual(ghl_choice(answer, self.battle, self.scope)[0]["choice"], "card_0")
        self.assertEqual(ghl_choice(answer, self.battle, self.scope, lesson_drinks=True)[0]["choice"], "drink_0")
        # 考试中照常采用饮料。
        answer["task"] = "ghl/battle-exam"
        self.assertEqual(ghl_choice(answer, self.battle, self.scope)[0]["choice"], "drink_0")

    def test_lesson_drink_override_is_taken(self):
        # --lesson-drinks b4v2：课程中 B4v2 用的饮料以 override 给出，不受课程饮料的限制；决策模型自选的饮料照常不采用。
        answer = ghl("ghl/battle-lesson", {"1": 0.6, "2": 0.3}, {"1": "drink_0", "2": "card_0"})
        answer["override"] = {"policy": "lesson-drinks-B4v2-teacher-n8", "key": "1", "live": "drink_0"}
        choice = ghl_choice(answer, self.battle, self.scope)[0]
        self.assertEqual(choice["choice"], "drink_0")
        self.assertTrue(choice["reason"].startswith("GHL lesson-drinks-B4v2-teacher-n8"))
        # 饮料不在画面上时照常取决策模型可执行的选择（课程中不取饮料）。
        answer["optionLive"]["1"] = None
        self.assertEqual(ghl_choice(answer, self.battle, self.scope)[0]["choice"], "card_0")

    def test_scope_skip_and_errors_go_to_the_llm(self):
        answer = ghl("ghl/battle-lesson", {"1": 1.0}, {"1": "card_0"})
        self.assertIsNone(ghl_choice(answer, self.battle, {"exam"})[0])
        self.assertIsNone(ghl_choice({"id": "r1", "skip": "kind customize: not rebuilt"}, self.battle, self.scope)[0])
        self.assertIsNone(ghl_choice({"id": "r1", "task": "ghl/battle-exam", "decider": {"error": "timeout"}}, self.battle, self.scope)[0])

    def test_offer_changes_only_by_override(self):
        # 再抽選与カード除去只采用 GHL 的 override：决策模型的首选（重抽）不采用，取可执行的奖励；参照策略同样。
        request = {"id": "r1", "kind": "reward", "candidates": [{"id": "reward_1"}, {"id": "reward_2"}, {"id": "reroll"}, {"id": "remove_1"}], "fallback": "reward_1"}
        answer = ghl("ghl/card-offer", {"1": 0.5, "2": 0.3, "3": 0.2}, {"1": "reroll", "2": "reward_2", "3": "remove_1"}, ref={"policy": "B1v2", "key": "3"})
        self.assertEqual(ghl_choice(answer, request, self.scope)[0]["choice"], "reward_2")
        self.assertIsNone(ghl_choice(answer, request, self.scope, policy="reference")[0])
        answer["override"] = {"policy": "deck-value-deck-value-v1", "key": "1", "live": "reroll"}
        self.assertEqual(ghl_choice(answer, request, self.scope)[0]["choice"], "reroll")

    def test_class_answer_and_reference_policy(self):
        request = {"id": "r1", "kind": "class_option", "candidates": [{"id": "Vo"}, {"id": "Vi"}], "fallback": "Vo"}
        answer = ghl("ghl/week", {"1": 0.2, "2": 0.7, "3": 0.1}, {"1": "上课:Vo", "2": "上课:Vi", "3": "rest"}, ref={"policy": "B1v2", "key": "1"})
        self.assertEqual(ghl_choice(answer, request, self.scope)[0]["choice"], "Vi")
        self.assertEqual(ghl_choice(answer, request, self.scope, policy="reference")[0]["choice"], "Vo")

    def test_ghl_override_wins_when_it_can_be_played(self):
        # 课程周（--lessons r8）：GHL 的 override 优先于决策模型与参照策略；其候选不在画面上时照常取决策模型。
        request = {"id": "r1", "kind": "week", "candidates": [{"id": "Vo"}, {"id": "Da"}, {"id": "Vi"}], "fallback": "Vo"}
        answer = ghl("ghl/week", {"1": 0.3, "2": 0.5, "3": 0.2}, {"1": "Vo", "2": "Da", "3": "Vi"}, ref={"policy": "B1v2", "key": "2"})
        self.assertEqual(ghl_choice(answer, request, self.scope)[0]["choice"], "Da")
        answer["override"] = {"policy": "lessons-r8", "key": "1", "live": "Vo"}
        choice = ghl_choice(answer, request, self.scope)[0]
        self.assertEqual(choice["choice"], "Vo")
        self.assertTrue(choice["reason"].startswith("GHL lessons-r8"))
        self.assertEqual(ghl_choice(answer, request, self.scope, policy="reference")[0]["choice"], "Vo")
        answer["optionLive"]["1"] = None
        self.assertEqual(ghl_choice(answer, request, self.scope)[0]["choice"], "Da")

    def test_answers_file_and_ghl_only_response(self):
        mailbox = temporary_mailbox(self, "ghl_first_")
        answers =[ghl("ghl/battle-exam", {"1": 0.9}, {"1": "card_0"}, id="a"), ghl("ghl/battle-exam", {"1": 0.9}, {"1": "card_1"}, id="b")]
        # 正在写入的最后一行不读。
        (mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(a) + "\n" for a in answers) + '{"id": "c", "ta', encoding="utf-8")
        self.assertEqual(sorted(read_ghl_answers(mailbox / "ghl" / "answers.jsonl")), ["a", "b"])
        for request_id in ("b", "z"):
            (mailbox / "requests" / f"{request_id}.json").write_text(json.dumps({**self.battle, "id": request_id, "frame": "frames/x.png"}), encoding="utf-8")
        decider = Decider(decider_args(mailbox, "--ghl", "--ghl-only", "--ghl-wait", "0.2", "--no-vision"))
        for request_id in ("b", "z"):
            decider.handle(mailbox / "requests" / f"{request_id}.json")
        responses = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (mailbox / "responses").glob("*.json")}
        self.assertEqual((responses["b"]["choice"], responses["b"]["source"]), ("card_1", "ghl"))
        # GHL 没有答复：--ghl-only 时回答 fallback。
        self.assertEqual((responses["z"]["choice"], responses["z"]["source"]), ("card_0", "fallback"))


class DeciderDeadlineTest(unittest.TestCase):
    """Agent 已放弃的请求不再作答；GHL 的等待从请求提出时算起；模型调用不超过 Agent 剩余的等待时间。"""

    candidates = [{"id": "Vo", "label": "Vo"}, {"id": "rest", "label": "休息"}]

    def setUp(self):
        self.mailbox = temporary_mailbox(self, "decider_deadline_")

    def request(self, request_id, age=0.0):
        return write_request(self.mailbox, request_id, "week", self.candidates, "rest", age)

    def handle(self, decider, path):
        with contextlib.redirect_stdout(io.StringIO()):
            decider.handle(path)

    def responses(self):
        return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in (self.mailbox / "responses").glob("*.json")}

    def test_pending_skips_requests_the_agent_gave_up(self):
        decider = Decider(decider_args(self.mailbox, "--agent-timeout", "60"))
        self.request("a")
        (self.mailbox / "consumed" / "a.json").write_text(json.dumps({"id": "a", "choice": None, "source": "timeout"}), encoding="utf-8")
        self.request("b", age=61)
        self.request("c", age=10)
        self.request("d")
        (self.mailbox / "responses" / "d.json").write_text("{}", encoding="utf-8")
        # 没有 created_at 的旧请求按文件修改时间计。
        old = time.time() - 120
        os.utime(self.request("e", age=None), (old, old))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual([path.stem for path in decider.pending()], ["c"])
            self.assertEqual([path.stem for path in decider.pending()], ["c"])
        # 每个跳过的请求只记一行日志，不写答复，也不写决策日志。
        lines = output.getvalue().splitlines()
        self.assertEqual([line.split("]")[0][1:] for line in lines], ["a", "b", "e"])
        self.assertIn("consumed: timeout", lines[0])
        self.assertEqual(sorted(self.responses()), ["d"])
        self.assertFalse((self.mailbox / "decisions.jsonl").exists())

    def test_ghl_wait_counts_from_the_request(self):
        decider = Decider(decider_args(self.mailbox, "--ghl", "--ghl-only", "--ghl-wait", "1"))
        answer = ghl("ghl/week", {"1": 0.9, "2": 0.1}, {"1": "Vo", "2": "rest"}, id="answered")
        (self.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(answer) + "\n", encoding="utf-8")
        seconds = {}
        for request_id, age in (("late", 5), ("answered", 30), ("fresh", 0)):
            path = self.request(request_id, age)
            started = time.time()
            self.handle(decider, path)
            seconds[request_id] = time.time() - started
        responses = self.responses()
        # 提出 5 秒后才处理：GHL 的等待（1 秒）已过，读一次 answers.jsonl 就回答。
        self.assertLess(seconds["late"], 0.5)
        self.assertEqual((responses["late"]["choice"], responses["late"]["source"]), ("rest", "fallback"))
        self.assertIn("no GHL answer within 1 s of the request", responses["late"]["reason"])
        # GHL 已作答的请求照常采用。
        self.assertEqual((responses["answered"]["choice"], responses["answered"]["source"]), ("Vo", "ghl"))
        # 刚提出的请求等满 1 秒。
        self.assertGreaterEqual(seconds["fresh"], 0.9)

    def test_week_screens_wait_longer_for_ghl(self):
        decider = Decider(decider_args(self.mailbox, "--ghl", "--ghl-only", "--ghl-wait", "0.2", "--ghl-wait-week", "1", "--no-vision"))
        seconds = {}
        for request_id, kind in (("week", "week"), ("battle", "battle")):
            path = write_request(self.mailbox, request_id, kind, self.candidates, "rest")
            started = time.time()
            self.handle(decider, path)
            seconds[request_id] = time.time() - started
        responses = self.responses()
        self.assertGreaterEqual(seconds["week"], 0.9)
        self.assertIn("no GHL answer within 1 s of the request", responses["week"]["reason"])
        self.assertLess(seconds["battle"], 0.8)
        # 未给 --ghl-wait-week 时周画面同 --ghl-wait
        self.assertEqual(Decider(decider_args(self.mailbox, "--ghl-wait", "3")).ghl_wait_for("week"), 3)

    def test_model_call_is_capped_by_the_agent_wait(self):
        decider = Decider(decider_args(self.mailbox, "--agent-timeout", "100", "--call-timeout", "420"))
        timeouts = []

        def run(command, **kwargs):
            # 替身 claude CLI：记下时限，第二次调用超时
            timeouts.append(kwargs["timeout"])
            if len(timeouts) == 2:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return SimpleNamespace(returncode=0, stdout=json.dumps({"structured_output": {"choice": "Vo", "reason": "r"}}), stderr="")

        with mock.patch.object(subprocess, "run", run):
            for request_id, age in (("a", 40), ("b", 40), ("c", 92)):
                self.handle(decider, self.request(request_id, age))
        responses = self.responses()
        # 提出 40 秒后：Agent 还等 60 秒，模型调用以 55 秒为限（留 5 秒余量）。
        self.assertEqual(len(timeouts), 2)
        self.assertTrue(50 < timeouts[0] <= 55, timeouts[0])
        self.assertEqual((responses["a"]["choice"], responses["a"]["source"]), ("Vo", "model"))
        # 调用超时：回答 fallback，理由只记时限，不含整条命令。
        self.assertEqual((responses["b"]["choice"], responses["b"]["source"]), ("rest", "fallback"))
        self.assertRegex(responses["b"]["reason"], r"^decider error: claude did not answer within 5\d s$")
        # 只剩 3 秒：不问模型，直接回答 fallback。
        self.assertEqual((responses["c"]["choice"], responses["c"]["source"]), ("rest", "fallback"))
        self.assertIn("the model was not asked", responses["c"]["reason"])

    def test_failed_call_starts_a_new_session(self):
        decider = Decider(decider_args(self.mailbox))
        commands = []

        def run(command, **kwargs):
            # 替身 claude CLI：第一次调用超时（会话可能没有建立），之后正常作答
            commands.append(command)
            if len(commands) == 1:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return SimpleNamespace(returncode=0, stdout=json.dumps({"structured_output": {"choice": "Vo", "reason": "r"}}), stderr="")

        with mock.patch.object(subprocess, "run", run):
            for request_id in ("a", "b", "c"):
                self.handle(decider, self.request(request_id))
        # 超时的会话不再续接：第二次调用另开新会话，第三次续接第二次的会话。
        self.assertIn("--session-id", commands[1])
        self.assertNotIn("--resume", commands[1])
        self.assertEqual(commands[2][commands[2].index("--resume") + 1], commands[1][commands[1].index("--session-id") + 1])


class HandoffTest(unittest.TestCase):
    """
    GHL 与 fallback 的决策附在问模型的提示中：续接的会话只列它尚未见过的决策，新会话（首次调用、满 --session-turns 次、
    调用失败后）列最近的全部决策；决策者重启后从决策日志恢复。claude CLI 由替身代替，会话照常续接或另开。
    """

    week = [{"id": "Vi", "label": "Vi", "sp": True}, {"id": "rest", "label": "休息"}]
    battle = [{"id": "card_0", "label": "出牌"}, {"id": "drink_0", "label": "使用饮料"}, {"id": "skip", "label": "跳过回合"}]
    offers = [{"id": "reward_1", "label": "第 1 个奖励"}, {"id": "reward_2", "label": "第 2 个奖励"}]
    classes = [{"id": "Vo", "label": "Vo 选项"}, {"id": "Vi", "label": "Vi 选项"}]
    consult = [{"id": "tap", "label": "点击画面中的一个位置"}, {"id": "wait", "label": "等待画面变化"}, {"id": "done", "label": "本画面的操作已完成"}]
    reward = "- reward: reward_2 by GHL (take 輝くキミへ+)"

    def setUp(self):
        self.mailbox = temporary_mailbox(self, "decider_handoff_")
        self.calls, self.answers = [], []
        patcher = mock.patch.object(subprocess, "run", self.claude)
        patcher.start()
        self.addCleanup(patcher.stop)

    def claude(self, command, **kwargs):
        """替身 claude CLI：记下提示与是否续接会话；按顺序取预设的选择（None 为调用超时），没有时选第一个候选。"""
        prompt = command[command.index("-p") + 1]
        self.calls.append({"prompt": prompt, "resume": "--resume" in command})
        choice = self.answers.pop(0) if self.answers else re.search(r"^- ([^:]+):", prompt.split("Candidates:", 1)[1], re.M).group(1)
        if choice is None:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"structured_output": {"choice": choice, "reason": "r"}}), stderr="")

    def decider(self, *flags):
        return Decider(decider_args(self.mailbox, "--ghl", "--ghl-wait", "0", "--no-vision", *flags))

    def summaries(self):
        """各次调用的提示中「Decided without you」一段的各行。"""
        return [summary_lines(call["prompt"]) for call in self.calls]

    def take_reward(self, decider, request_id):
        """GHL 选第 2 个奖励。"""
        answer = ghl_pick("ghl/card-offer", ("reward_2", "take 輝くキミへ+"), ("reward_1", "take 笑顔の基本"))
        self.ask(decider, request_id, "reward", self.offers, "reward_1", answer)

    def ask(self, decider, request_id, kind, candidates, fallback, answer=None, **extra):
        """提出请求并处理；answer 为 GHL 对它的答复（先写入 ghl/answers.jsonl）。"""
        if answer:
            with open(self.mailbox / "ghl" / "answers.jsonl", "a", encoding="utf-8") as file:
                file.write(json.dumps({**answer, "id": request_id}, ensure_ascii=False) + "\n")
        with contextlib.redirect_stdout(io.StringIO()):
            decider.handle(write_request(self.mailbox, request_id, kind, candidates, fallback, **extra))

    def test_the_model_neither_sees_nor_takes_offer_changes(self):
        offers = self.offers + [{"id": "reroll", "label": "再抽選"}, {"id": "remove_1", "label": "カード除去"}]
        self.answers = ["reroll"]
        self.ask(self.decider(), "001", "reward", offers, "reward_1")
        listed = self.calls[0]["prompt"].split("Candidates:", 1)[1].split("Fallback", 1)[0]
        self.assertEqual(re.findall(r"^- ([^:]+):", listed, re.M), ["reward_1", "reward_2"])
        # 模型答了重抽：不是有效答复，回答 fallback。
        response = json.loads((self.mailbox / "responses" / "001.json").read_text(encoding="utf-8"))
        self.assertEqual(response["choice"], "reward_1")

    def test_summary_reaches_the_next_model_prompt(self):
        decider = self.decider()
        self.ask(decider, "001", "week", self.week, "rest", ghl_pick("ghl/week", ("Vi", "Legend lesson Vi (SP): 8 turns, clear 85"), ("rest", "rest")))
        for request_id, option in (("002", ("card_0", "play 先へ進む姿+")), ("003", ("drink_0", "use drink ミックススムージー"))):
            answer = ghl_pick("ghl/battle-exam", option, ("skip", "end the turn without playing"))
            self.ask(decider, request_id, "battle", self.battle, "card_0", answer, context={"battle_id": "b1"})
        self.take_reward(decider, "004")
        self.assertEqual(self.calls, [])
        # 决策者重启：决策记录从决策日志恢复，新会话（相谈）附上最近的全部决策。
        decider = self.decider()
        self.ask(decider, "005", "consult", self.consult, "wait", context={"session_key": "consult-1"})
        expected = [
            "- week: Vi by GHL (Legend lesson Vi (SP): 8 turns, clear 85)",
            "- battle b1: 2 actions (GHL 2); drinks used: ミックススムージー",
            self.reward,
        ]
        self.assertEqual(summary_lines(self.calls[0]["prompt"]), expected)
        # 续接的会话只列它尚未见过的决策，包括模型答复无效时的 fallback。
        self.answers = ["zzz"]
        self.ask(decider, "006", "consult", self.consult, "wait", context={"session_key": "consult-1"})
        self.ask(decider, "007", "class_option", self.classes, "Vo", ghl_pick("ghl/week", ("上课:Vi", "class main (Vi): +150 Vi"), ("上课:Vo", "class main (Vo)")))
        self.ask(decider, "008", "consult", self.consult, "wait", context={"session_key": "consult-1"})
        self.ask(decider, "009", "consult", self.consult, "wait", context={"session_key": "consult-1"})
        expected = [
            "- consult: wait by fallback (等待画面变化; model answered unknown id 'zzz')",
            "- class_option: Vi by GHL (class main (Vi): +150 Vi)",
        ]
        self.assertEqual(self.summaries()[1:], [[], expected, []])
        self.assertEqual([call["resume"] for call in self.calls], [False, True, True, True])

    def test_each_session_sees_what_it_missed(self):
        # GHL 选了奖励，随后 GHL 没有作答的一手战斗问了模型（战斗会话）；之后续接的 campaign 会话仍看到这个奖励。
        decider = self.decider()
        self.ask(decider, "001", "week", self.week, "rest")
        self.take_reward(decider, "002")
        self.ask(decider, "003", "battle", self.battle, "card_0", context={"battle_id": "b1"})
        self.ask(decider, "004", "week", self.week, "rest")
        self.assertEqual(self.summaries(), [[], [self.reward], [self.reward]])
        self.assertEqual([call["resume"] for call in self.calls], [False, False, True])
        # 战斗有新的行动时整行以新的编号重新列出，见过旧版本的会话再次看到它。
        play = ghl_pick("ghl/battle-exam", ("card_0", "play 先へ進む姿+"), ("skip", "end the turn without playing"))
        for battle_id, week_id in (("005", "006"), ("007", "008")):
            self.ask(decider, battle_id, "battle", self.battle, "card_0", play, context={"battle_id": "b2"})
            self.ask(decider, week_id, "week", self.week, "rest")
        battles = [["- battle b2: 1 action (GHL 1); no drinks used"], ["- battle b2: 2 actions (GHL 2); no drinks used"]]
        self.assertEqual(self.summaries()[3:], battles)

    def test_new_session_gets_the_full_list(self):
        # 满 --session-turns 次或调用失败后另开新会话：没有对话记录，附上最近的全部决策。
        decider = self.decider("--session-turns", "2")
        self.take_reward(decider, "001")
        self.answers = ["wait", "wait", "wait", None]
        for request_id in ("002", "003", "004", "005", "006"):
            self.ask(decider, request_id, "consult", self.consult, "wait", context={"session_key": "consult-1"})
        failed = "- consult: wait by fallback (等待画面变化; decider error: claude did not answer within 420 s)"
        self.assertEqual([call["resume"] for call in self.calls], [False, True, False, True, False])
        self.assertEqual(self.summaries(), [[self.reward], [], [self.reward], [], [self.reward, failed]])

    def test_summary_is_bounded(self):
        decider = self.decider()
        request = {"id": "x", "kind": "week", "candidates": self.week}
        for _ in range(HANDOFF_KEEP + 5):
            decider.note_handoff(request, {"choice": "Vi", "reason": "GHL decider p=0.80: " + "x" * 400, "source": "ghl"})
        # 内存中只留 HANDOFF_KEEP 条；新会话只列最近的 HANDOFF_LINES 条，其余（含已丢弃的）记为省略。
        self.assertEqual(len(decider.handoff), HANDOFF_KEEP)
        lines = summary_lines(decider.handoff_text())
        self.assertEqual(len(lines), HANDOFF_LINES + 1)
        self.assertEqual(lines[0], f"- ({HANDOFF_KEEP + 5 - HANDOFF_LINES} earlier decisions omitted)")
        self.assertTrue(all(len(line) == len("- ") + HANDOFF_LINE_CHARS for line in lines[1:]))
        # 见过前面各条的会话只列其后的决策。
        self.assertEqual(len(summary_lines(decider.handoff_text(HANDOFF_KEEP + 2))), 3)


class GhlPlanTest(HandoffTest):
    """相谈、特别指导的访问附上 GHL 的计划：按 session_key 取 ghl/plans.jsonl，第一步等计划写下，不作计划（skip）时照常。"""

    plan_text = "Upgrade 先へ進む姿 (100 P). Delete ファンサの基本 (100 P). Then leave."

    def write_plan(self, key, **extra):
        with open(self.mailbox / "ghl" / "plans.jsonl", "a", encoding="utf-8") as file:
            file.write(json.dumps({"session_key": key, "kind": "consult", "text": self.plan_text, **extra}, ensure_ascii=False) + "\n")

    def responses(self):
        return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in (self.mailbox / "responses").glob("*.json")}

    def test_plan_reaches_every_step_of_its_visit(self):
        self.write_plan("consult-1", id="001")
        decider = self.decider()
        for request_id, step in (("001", 0), ("002", 1)):
            self.ask(decider, request_id, "consult", self.consult, "done", context={"session_key": "consult-1", "step": step})
        self.assertTrue(all("GHL's plan for this visit" in call["prompt"] and self.plan_text in call["prompt"] for call in self.calls))
        self.assertEqual({key: value.get("ghl_plan") for key, value in self.responses().items()}, {"001": "consult-1", "002": "consult-1"})
        # Another visit has no plan.
        self.ask(decider, "003", "consult", self.consult, "done", context={"session_key": "consult-2", "step": 3})
        self.assertNotIn("GHL's plan for this visit", self.calls[-1]["prompt"])

    def test_first_step_waits_for_the_plan(self):
        decider = self.decider("--ghl-wait", "5")
        writer = threading.Timer(0.4, self.write_plan, args=("customize-1",))
        writer.start()
        self.addCleanup(writer.cancel)
        self.ask(decider, "001", "customize", self.consult, "done", context={"session_key": "customize-1", "step": 0})
        self.assertIn(self.plan_text, self.calls[-1]["prompt"])

    def test_a_plan_written_after_the_first_step_does_not_take_over(self):
        # The first step had no plan in time: the model began on its own, so a later plan (computed before that) is not used.
        decider = self.decider()
        self.ask(decider, "001", "consult", self.consult, "done", context={"session_key": "consult-1", "step": 0})
        self.write_plan("consult-1", id="001")
        self.ask(decider, "002", "consult", self.consult, "done", context={"session_key": "consult-1", "step": 1})
        self.assertTrue(all("GHL's plan for this visit" not in call["prompt"] for call in self.calls))
        self.assertNotIn("ghl_plan", self.responses()["002"])

    def test_a_first_step_that_fell_back_does_not_hand_the_plan_on(self):
        # The model's call for the first step failed (fallback): the visit began without the plan, so later steps decide alone.
        self.write_plan("consult-1", id="001")
        self.answers = [None]
        decider = self.decider()
        self.ask(decider, "001", "consult", self.consult, "done", context={"session_key": "consult-1", "step": 0})
        self.assertEqual(self.responses()["001"]["source"], "fallback")
        self.assertNotIn("ghl_plan", self.responses()["001"])
        self.ask(decider, "002", "consult", self.consult, "done", context={"session_key": "consult-1", "step": 1})
        self.assertNotIn("GHL's plan for this visit", self.calls[-1]["prompt"])

    def test_no_plan_when_ghl_skips_and_none_for_other_kinds(self):
        self.write_plan("consult-1", skip="replay state unreliable")
        decider = self.decider()
        self.ask(decider, "001", "consult", self.consult, "done", context={"session_key": "consult-1", "step": 0})
        self.ask(decider, "002", "week", self.week, "rest", context={"session_key": "consult-1"})
        self.assertTrue(all("GHL's plan for this visit" not in call["prompt"] for call in self.calls))

    def test_plans_file_last_complete_row_wins(self):
        path = self.mailbox / "ghl" / "plans.jsonl"
        path.write_text(json.dumps({"session_key": "a", "text": "old"}) + "\n" + json.dumps({"session_key": "a", "text": "new"}) + "\n" + '{"session_key": "b", "te', encoding="utf-8")
        self.assertEqual({key: plan["text"] for key, plan in read_ghl_plans(path).items()}, {"a": "new"})


if __name__ == "__main__":
    unittest.main()
