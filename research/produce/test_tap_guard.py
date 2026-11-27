"""点击守卫回归（agent/produce/guard.py，GHL 的 docs/maagakumasu/NO_LLM.md §6）：禁止的文字、危险弹窗只允许「キャンセル」「閉じる」、
状态栏与菜单栏、安全区域外须读到目标文字；以及交互式画面循环中的守卫：点击前画面已变不点击、拒绝三次停止任务、决策者要求停止。

使用合成截图与替身识别，不连接设备。
"""

import sys
import unittest
from types import SimpleNamespace
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]
from produce import guard
from produce.decider import INTERACTIVE_SAFE_AREAS, STOP, LAST_LOOP, run_interactive, target_changed

IMAGE = np.zeros((1280, 720, 3), dtype=np.uint8)


def texts_at(items):
    """替身识别：items 为 [(框, 文字)]；返回中心落在区域内的文字（画面带区域读到全部文字）。"""

    def ocr(image, roi):
        x, y, w, h = roi
        found = []
        for box, text in items:
            cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
            if x <= cx <= x + w and y <= cy <= y + h:
                found.append({"text": text, "confidence": 1.0, "box": list(box)})
        return found

    return ocr


class GuardCheckTest(unittest.TestCase):
    def test_a_plain_tap_in_the_safe_area_passes(self):
        verdict = guard.check(texts_at([]), IMAGE, (360, 700), safe_areas=INTERACTIVE_SAFE_AREAS)
        self.assertTrue(verdict.ok)

    def test_status_bar_and_menu_bar_are_never_tapped(self):
        for point in ((360, 100), (650, 1210)):
            verdict = guard.check(texts_at([([600, 1190, 80, 40], "終了")]), IMAGE, point, expect="終了")
            self.assertFalse(verdict.ok)
            self.assertTrue(verdict.area)

    def test_outside_the_safe_area_needs_the_expected_text(self):
        exit_box = [584, 1140, 117, 40]
        point = (642, 1160)
        self.assertFalse(guard.check(texts_at([(exit_box, "X終了")]), IMAGE, point, safe_areas=INTERACTIVE_SAFE_AREAS).ok)
        self.assertTrue(guard.check(texts_at([(exit_box, "X終了")]), IMAGE, point, expect="終了", safe_areas=INTERACTIVE_SAFE_AREAS).ok)
        missing = guard.check(texts_at([(exit_box, "交換する")]), IMAGE, point, expect="終了", safe_areas=INTERACTIVE_SAFE_AREAS)
        self.assertFalse(missing.ok)
        self.assertFalse(missing.area)

    def test_forbidden_words_at_the_target_are_refused(self):
        for word in guard.FORBIDDEN:
            verdict = guard.check(texts_at([([300, 680, 120, 40], f"{word}する")]), IMAGE, (360, 700))
            self.assertFalse(verdict.ok, word)
            self.assertIn(word, verdict.why)

    def test_a_dangerous_dialog_allows_only_cancel_or_close(self):
        dialog = [([60, 400, 600, 40], "ジュエルを使用して回復しますか"), ([110, 1140, 200, 40], "×キャンセル"), ([460, 1140, 200, 40], "回復する")]
        ocr = texts_at(dialog)
        self.assertFalse(guard.check(ocr, IMAGE, (560, 1160)).ok)
        self.assertTrue(guard.check(ocr, IMAGE, (210, 1160)).ok)
        closing = texts_at([([60, 400, 600, 40], "有償ジュエルが不足しています"), ([260, 1140, 200, 40], "閉じる")])
        self.assertTrue(guard.check(closing, IMAGE, (360, 1160)).ok)

    def test_the_target_window_reads_a_box_and_its_point(self):
        roi = guard.target_roi((516, 1084), [372, 1050, 252, 70])
        self.assertLessEqual(roi[0], 372)
        self.assertGreaterEqual(roi[0] + roi[2], 624)
        # 网格这样的大框只读点周围的窗口
        self.assertEqual(guard.target_roi((300, 800), [40, 625, 640, 365]), [200, 760, 200, 80])


class FakeController:
    def __init__(self, frames=None):
        self.clicks, self.swipes, self.frames = [], [], list(frames or [])

    def post_screencap(self):
        image = self.frames.pop(0) if self.frames else IMAGE
        return SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: image))

    def post_click(self, x, y):
        self.clicks.append((x, y))
        return SimpleNamespace(wait=lambda: None)

    def post_swipe(self, x1, y1, x2, y2, duration):
        self.swipes.append((x1, y1, x2, y2))
        return SimpleNamespace(wait=lambda: None)


class Decider:
    def __init__(self, answers):
        self.answers, self.requests, self.guarded, self.stopped = list(answers), [], [], None

    def ask(self, kind, image, candidates, **kwargs):
        self.requests.append([c["id"] for c in candidates])
        answer = self.answers.pop(0) if self.answers else {"id": "done"}
        chosen = next(c for c in candidates if c["id"] == answer["id"])
        return {**chosen, **{k: v for k, v in answer.items() if k != "id"}, "request_id": f"r{len(self.requests)}"}

    def record_guard(self, request_id, point, why, texts):
        self.guarded.append((request_id, tuple(point), why))

    def record_stop(self, request_id, kind, reason):
        self.stopped = (request_id, kind, reason)

    def record_receipt(self, request_id, choice, dispatched, point=None, why=""):
        self.receipts = getattr(self, "receipts", []) + [(request_id, choice, dispatched, why)]


def loop(answers, ocr, frames=None, is_done=lambda image: False, max_steps=8):
    controller = FakeController(frames)
    stops = []
    context = SimpleNamespace(tasker=SimpleNamespace(controller=controller, stopping=False, post_stop=lambda: stops.append(True)))
    decider = Decider(answers)
    result = run_interactive(context, decider, "consult", is_done=is_done, session_key="t", step_delay=0, ocr=ocr, max_steps=max_steps)
    decider.post_stops = stops
    return result, controller, decider


class GuardedLoopTest(unittest.TestCase):
    EXIT = ([584, 1140, 117, 40], "X終了")

    def setUp(self):
        # 停止闩为进程级：测试之间清零
        STOP.update(latched=False, reason=None)
        self.addCleanup(STOP.update, latched=False, reason=None)

    def test_a_tap_outside_the_safe_area_with_its_text_is_made(self):
        result, controller, decider = loop([{"id": "tap", "point": [642, 1160], "expect": "終了"}, {"id": "done"}], texts_at([self.EXIT]))
        self.assertTrue(result)
        self.assertEqual(controller.clicks, [(642, 1160)])

    def test_three_refusals_stop_the_task(self):
        answers = [{"id": "tap", "point": [360, 700], "reason": "x"}] * 3
        result, controller, decider = loop(answers, texts_at([([300, 680, 120, 40], "購入する")]))
        self.assertFalse(result)
        self.assertEqual(controller.clicks, [])
        self.assertEqual(len(decider.guarded), 3)
        self.assertEqual(decider.stopped[1], "consult")

    def test_a_target_that_changed_before_the_tap_is_not_tapped(self):
        changed = IMAGE.copy()
        changed[650:750, 260:460] = 200
        # 第 1 张为决策时的截图，第 2 张为点击前重新截取（目标处已变化），之后不变
        frames = [IMAGE, changed]
        result, controller, decider = loop([{"id": "tap", "point": [360, 700]}, {"id": "done"}], texts_at([]), frames)
        self.assertTrue(result)
        self.assertEqual(controller.clicks, [])
        self.assertTrue(target_changed(IMAGE, changed, (360, 700)))

    def test_stop_answer_stops_the_task(self):
        result, controller, decider = loop([{"id": "stop", "reason": "未知画面"}], texts_at([]))
        self.assertFalse(result)
        self.assertEqual(decider.stopped, ("r1", "consult", "未知画面"))
        self.assertIn("stop", decider.requests[0])

    def test_the_stop_latches_and_stops_the_whole_task(self):
        result, controller, decider = loop([{"id": "stop", "reason": "未知画面"}], texts_at([]))
        self.assertFalse(result)
        self.assertTrue(STOP["latched"])
        self.assertEqual(decider.post_stops, [True])
        # 停止闩落下后不再发出任何输入，也不再询问
        result, controller, decider = loop([{"id": "tap", "point": [360, 700]}], texts_at([]))
        self.assertFalse(result)
        self.assertEqual((controller.clicks, decider.requests), ([], []))

    def test_receipts_say_what_was_dispatched(self):
        answers = [{"id": "tap", "point": [360, 700]}, {"id": "tap", "point": [360, 700], "reason": "x"}, {"id": "done"}]
        ocr = texts_at([])
        calls = {"n": 0}

        def ocr_second_refused(image, roi):
            calls["n"] += 1
            return [{"text": "購入する", "confidence": 1.0, "box": [300, 680, 120, 40]}] if calls["n"] > 2 and roi[1] < 760 else ocr(image, roi)

        result, controller, decider = loop(answers, ocr_second_refused)
        # 点击前先记下 claimed，点击后 dispatched；被拒绝的点击没有 claimed
        self.assertEqual([r[2] for r in decider.receipts], ["claimed", True, False])
        self.assertEqual(decider.receipts[2][3], "guard")

    def test_checks_must_be_read_on_the_fresh_frame(self):
        label = ([88, 34, 47, 28], "相談")
        answer = {"id": "tap", "point": [360, 700], "checks": [{"roi": [0, 28, 200, 58], "text": "相談"}]}
        result, controller, decider = loop([answer, {"id": "done"}], texts_at([label]))
        self.assertEqual(controller.clicks, [(360, 700)])
        result, controller, decider = loop([dict(answer, checks=[{"roi": [0, 28, 200, 58], "text": "強化"}])] * 3, texts_at([label]))
        self.assertEqual(controller.clicks, [])
        self.assertFalse(result)

    def test_strict_mode_never_hands_back(self):
        # 严格模式：步数上限时停止任务（不交还原有流程），也不再按 is_done 自行结束
        answers = [{"id": "wait", "strict": True}] * 3
        result, controller, decider = loop(answers, texts_at([]), is_done=lambda image: False, max_steps=3)
        self.assertFalse(result)
        self.assertTrue(STOP["latched"])
        self.assertTrue(LAST_LOOP["strict"])
        STOP.update(latched=False, reason=None)
        done_flags = iter([False, True, True, True])
        result, controller, decider = loop([{"id": "wait", "strict": True}, {"id": "done"}], texts_at([]), is_done=lambda image: next(done_flags))
        # 第二轮的 is_done 为真，但严格模式下仍询问，直到决策者答 done
        self.assertTrue(result)
        self.assertEqual(len(decider.requests), 2)

    def test_the_expected_word_must_be_under_the_point(self):
        # 窗口内另一处的「キャンセル」不能授权落在别处的点击
        far = ([60, 1150, 100, 30], "キャンセル")
        result, controller, decider = loop([{"id": "tap", "point": [300, 1160], "expect": "キャンセル"}] * 3, texts_at([far]))
        self.assertEqual(controller.clicks, [])
        STOP.update(latched=False, reason=None)
        near = ([240, 1145, 120, 30], "×キャンセル")
        result, controller, decider = loop([{"id": "tap", "point": [300, 1160], "expect": "キャンセル"}, {"id": "done"}], texts_at([near]))
        self.assertEqual(controller.clicks, [(300, 1160)])

    def test_a_latch_set_during_the_checks_stops_the_click(self):
        def latching(image, roi):
            STOP.update(latched=True, reason="test")
            return []

        result, controller, decider = loop([{"id": "tap", "point": [360, 700]}], latching)
        self.assertEqual(controller.clicks, [])
        self.assertFalse(result)

    def test_position_refusals_keep_the_old_rule(self):
        # 不在安全区域且没有目标文字：与原有规则一样算作无效答复，三次后交还（不停止任务）
        answers = [{"id": "tap", "point": [642, 1160]}] * 3
        result, controller, decider = loop(answers, texts_at([self.EXIT]))
        self.assertTrue(result)
        self.assertEqual(controller.clicks, [])
        self.assertIsNone(decider.stopped)


if __name__ == "__main__":
    unittest.main()
