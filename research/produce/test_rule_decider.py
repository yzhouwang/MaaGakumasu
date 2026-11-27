"""规则决策者与外部决策者 --no-llm 的回归（GHL 的 docs/maagakumasu/NO_LLM.md §2、§5）：

- 规则决策者第一阶段（L0）只安全离开：相谈点「終了」（附目标文字）、列表与确认框点「キャンセル」、离开后答 done；特别指导结束并确认；
  饮料保留点「残す」；卡牌编辑交给原有固定流程；访问开始前的过场只等待；未知画面连续五次答 stop；状态写入答复、重启后恢复。
- --no-llm：四种逐步画面由规则决策者作答（source rule）；其余取 GHL，决策模型没有答复时取参照策略，GHL 没有这一行时回答 fallback；
  claude 从不被调用。

画面读数由替身给出（不识别真实截图），临时信箱写入 debug/research/produce/tests/。
"""

import sys
import json
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider"), str(Path(__file__).resolve().parent)]
import rule_decider
import visit_screens
from rule_decider import RuleDecider, UNKNOWN_LIMIT
from opus_decider import Decider
from test_external_decider import ghl, temporary_mailbox, decider_args

TAP = [{"id": "tap"}, {"id": "scroll_down"}, {"id": "scroll_up"}, {"id": "wait"}, {"id": "done"}, {"id": "stop"}]


def request(kind, step, key="visit-1", candidates=TAP, request_id=None):
    return {"id": request_id or f"r{step}", "kind": kind, "frame": f"frames/{step}.png", "candidates": candidates, "fallback": "wait",
            "context": {"session_key": key, "step": step}}


class ScriptedScreens:
    """按顺序返回画面读数，替代 visit_screens.read_visit。"""

    def __init__(self, readings):
        self.readings = list(readings)

    def __call__(self, kind, array, ocr):
        return self.readings.pop(0)


def run(kind, readings, candidates=TAP, mailbox=None):
    decider = RuleDecider(mailbox or Path("/nonexistent"), ocr=None, read_image=lambda path: None)
    answers = []
    with mock.patch.object(visit_screens, "read_visit", ScriptedScreens(readings)):
        for step in range(len(readings)):
            answers.append(decider.answer(request(kind, step, candidates=candidates)))
    return answers


class ConsultLeaveTest(unittest.TestCase):
    EXIT = [584, 1060, 117, 48]
    CANCEL = [107, 1139, 207, 39]

    def test_main_screen_taps_exit_with_its_text_then_done_when_left(self):
        answers = run("consult", [
            {"screen": "transition", "label": ""},
            {"screen": "main", "label": "相談", "exit": self.EXIT},
            {"screen": "transition", "label": "相談"},
            {"screen": "left", "label": "中間まで"},
        ])
        self.assertEqual([a["choice"] for a in answers], ["wait", "tap", "wait", "done"])
        self.assertEqual((answers[1]["x"], answers[1]["y"], answers[1]["expect"]), (642, 1084, "終了"))

    def test_list_and_dialogs_are_cancelled(self):
        for screen in ("list", "service_dialog", "exchange_dialog", "other_dialog"):
            answers = run("consult", [{"screen": screen, "label": "強化", "cancel": self.CANCEL}])
            self.assertEqual((answers[0]["choice"], answers[0]["expect"]), ("tap", "キャンセル"), screen)

    def test_the_week_screen_before_the_shop_opens_is_waited_out(self):
        # 进入相谈的过场仍显示行动选择画面的标签：尚未见到相谈画面时不算离开
        answers = run("consult", [{"screen": "left", "label": "最終まで"}, {"screen": "story", "label": ""}, {"screen": "main", "label": "相談", "exit": self.EXIT}])
        self.assertEqual([a["choice"] for a in answers], ["wait", "wait", "tap"])

    def test_three_frames_away_after_exit_count_as_left(self):
        answers = run("consult", [{"screen": "main", "label": "相談", "exit": self.EXIT}] + [{"screen": "unknown", "label": "プロデュースコミュ"}] * 3)
        self.assertEqual([a["choice"] for a in answers], ["tap", "wait", "wait", "done"])

    def test_unknown_screens_in_the_visit_stop_the_task(self):
        readings = [{"screen": "main", "label": "相談", "notice": True, "exit": self.EXIT}] + [{"screen": "unknown", "label": "?"}] * UNKNOWN_LIMIT
        answers = run("consult", readings)
        self.assertEqual(answers[-1]["choice"], "stop")
        self.assertTrue(all(a["choice"] == "wait" for a in answers[:-1]))

    def test_state_is_kept_in_the_answer_and_restored(self):
        mailbox = temporary_mailbox(self, "rule_restore_")
        answers = run("consult", [{"screen": "main", "label": "相談", "exit": self.EXIT}], mailbox=mailbox)
        row = {"request": request("consult", 0), "response": {"id": "r0", "choice": "tap", "rule": answers[0]["rule"]}}
        (mailbox / "decisions.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        restarted = RuleDecider(mailbox, ocr=None, read_image=lambda path: None)
        with mock.patch.object(visit_screens, "read_visit", ScriptedScreens([{"screen": "left", "label": "中間まで"}])):
            answer = restarted.answer(request("consult", 1))
        self.assertTrue(answer["rule"]["exiting"])
        self.assertEqual(answer["choice"], "done")


class CustomizeLeaveTest(unittest.TestCase):
    def ids(self, *names):
        return [{"id": name} for name in names]

    def test_finish_then_confirm(self):
        screen = self.ids("tap_grid", "scroll_down", "scroll_up", "customize", "execute", "back", "wait", "stop", "finish")
        dialog = self.ids("dialog_cancel", "dialog_confirm", "wait", "stop")
        decider = RuleDecider(Path("/nonexistent"), ocr=None, read_image=lambda path: None)
        readings = [{"screen": "list", "label": "特別指導"}, {"screen": "end_dialog", "label": ""}]
        with mock.patch.object(visit_screens, "read_visit", ScriptedScreens(readings)):
            first = decider.answer(request("customize", 0, candidates=screen))
            second = decider.answer(request("customize", 1, candidates=dialog))
        self.assertEqual((first["choice"], second["choice"]), ("finish", "dialog_confirm"))

    def test_other_dialogs_are_closed_and_the_message_dismissed(self):
        answers = run("customize", [{"screen": "other_dialog", "label": ""}], candidates=self.ids("dialog_cancel", "wait", "stop"))
        self.assertEqual(answers[0]["choice"], "dialog_cancel")
        answers = run("customize", [{"screen": "toast", "label": "特別指導"}], candidates=self.ids("tap_grid", "wait", "stop", "dismiss"))
        self.assertEqual(answers[0]["choice"], "dismiss")


class DrinkAndDeckTest(unittest.TestCase):
    def test_drink_keep_presses_keep_with_its_text(self):
        answers = run("drink_keep", [{"screen": "keep", "keep": [351, 1143, 58, 33]}, {"screen": "left"}])
        self.assertEqual((answers[0]["choice"], answers[0]["expect"]), ("tap", "残す"))
        self.assertEqual(answers[1]["choice"], "done")

    def test_deck_edit_goes_to_the_fixed_flow(self):
        answers = run("deck_edit", [{"screen": "list", "label": "強化"}])
        self.assertEqual(answers[0]["choice"], "done")


class NoLlmDeciderTest(unittest.TestCase):
    battle = {"kind": "battle", "candidates": [{"id": "card_0"}, {"id": "card_1"}, {"id": "skip"}], "fallback": "card_0", "frame": "frames/x.png"}

    def setUp(self):
        self.mailbox = temporary_mailbox(self, "no_llm_")
        patcher = mock.patch("subprocess.run", side_effect=AssertionError("claude must not be called"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def decider(self):
        return Decider(decider_args(self.mailbox, "--no-llm", "--ghl-wait", "0.2", "--no-vision"))

    def handle(self, decider, request_id, request):
        path = self.mailbox / "requests" / f"{request_id}.json"
        path.write_text(json.dumps({**request, "id": request_id}, ensure_ascii=False), encoding="utf-8")
        decider.handle(path)
        return json.loads((self.mailbox / "responses" / f"{request_id}.json").read_text(encoding="utf-8"))

    def test_no_llm_implies_ghl_and_never_asks_a_model(self):
        decider = self.decider()
        self.assertTrue(decider.args.ghl)
        with self.assertRaises(RuntimeError):
            decider.call_model("k", "prompt", 10)

    def test_ghl_then_its_reference_then_the_fallback(self):
        answers = [
            ghl("ghl/battle-exam", {"1": 0.9}, {"1": "card_1"}, id="a"),
            # 决策模型没有答复：取同一行的参照策略
            {**ghl("ghl/battle-exam", {"1": 1.0}, {"1": "card_1", "2": "skip"}, id="b", ref={"policy": "B4", "key": "2"}), "decider": {"error": "timeout"}},
        ]
        (self.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(a) + "\n" for a in answers), encoding="utf-8")
        decider = self.decider()
        a, b, c = (self.handle(decider, rid, self.battle) for rid in ("a", "b", "c"))
        self.assertEqual((a["choice"], a["source"]), ("card_1", "ghl"))
        self.assertEqual((b["choice"], b["source"]), ("skip", "ghl"))
        self.assertIn("reference", b["ghl"])
        self.assertEqual((c["choice"], c["source"]), ("card_0", "fallback"))

    def test_the_four_kinds_go_to_the_rule_decider(self):
        decider = self.decider()
        decider.rule = mock.Mock()
        decider.rule.answer.return_value = {"choice": "tap", "x": 642, "y": 1084, "expect": "終了", "reason": "L0", "rule": {"session_key": "s"}}
        response = self.handle(decider, "q", {**request("consult", 0), "frame": "frames/q.png"})
        self.assertEqual((response["choice"], response["source"], response["expect"], response["strict"]), ("tap", "rule", "終了", True))
        # 规则答复不在候选中：回答 fallback
        decider.rule.answer.return_value = {"choice": "execute", "reason": "x"}
        response = self.handle(decider, "q2", {**request("consult", 1), "frame": "frames/q2.png"})
        self.assertEqual(response["source"], "fallback")


if __name__ == "__main__":
    unittest.main()
