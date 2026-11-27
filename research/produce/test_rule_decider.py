"""规则决策者与外部决策者 --no-llm 的回归（GHL 的 docs/maagakumasu/NO_LLM.md v2 §2、§5）：

- 访问：同一种请求连续为同一次访问（重新进入也接着算），中间有别的种类即为新访问；步数、无进展的上限；状态写入答复、重启后恢复；
  上一个点击是否发出以 Agent 的回执为准。
- 相谈（L0）：画面出现前只等待（剧情点中性处推进）；主画面点「終了」（附目标文字与画面核对）；「終了」发出后见到行动选择画面
  或连续三帧离开相谈才答 done；列表与确认框点「キャンセル」。
- 特别指导（L0）：结束并只在结束确认框上确认；其余弹窗关闭。
- 饮料保留（L1）：按 GHL 的各行饮料名与价值保留最高的三瓶，逐个切换勾选框并读回，一致且「あと0個選択」时点「残す」；
  GHL 不答时只在初始勾选完整时保留，否则停止；答复与画面行数不符时停止。
- 卡牌编辑（L0）：付费的相谈列表先「キャンセル」再停止；事件或效果的选卡停止。
- --no-llm：四种逐步画面由规则决策者作答（source rule、strict）；其余取 GHL、再取参照策略、再取 fallback；claude 从不被调用。

画面读数由替身给出（不识别真实截图），临时信箱写入 debug/research/produce/tests/。
"""

import sys
import json
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider"), str(Path(__file__).resolve().parent)]
import visit_screens
import rule_decider
from rule_decider import RuleDecider, NO_PROGRESS, AWAY_FRAMES
from opus_decider import Decider
from test_external_decider import ghl, temporary_mailbox, decider_args

TAP = [{"id": "tap"}, {"id": "scroll_down"}, {"id": "scroll_up"}, {"id": "wait"}, {"id": "done"}, {"id": "stop"}]
DRINK = [{"id": "toggle_0"}, {"id": "toggle_1"}, {"id": "toggle_2"}, {"id": "toggle_3"}, {"id": "keep"}, {"id": "scroll_down"}, {"id": "scroll_up"},
         {"id": "wait"}, {"id": "done"}, {"id": "stop"}]
EXIT = [584, 1060, 117, 48]
CANCEL = [107, 1139, 207, 39]


class Driver:
    """逐个请求驱动规则决策者：给出画面读数，写下 Agent 对上一个答复的回执。"""

    def __init__(self, test, now=1000.0):
        self.mailbox = temporary_mailbox(test, "rule_")
        (self.mailbox / "receipts").mkdir()
        self.now = now
        self.decider = RuleDecider(self.mailbox, ocr=None, read_image=lambda path: None, clock=lambda: self.now)
        self.n = 0

    def step(self, kind, reading, candidates=TAP, session="s1", dispatched=True, other=None):
        if other:
            self.decider.observe({"kind": other, "id": f"o{self.n}"})
        self.n += 1
        request = {"id": f"r{self.n:03d}", "kind": kind, "frame": f"frames/{self.n}.png", "candidates": candidates, "fallback": "wait",
                   "created_at": self.now, "context": {"session_key": session, "step": self.n}}
        with mock.patch.object(visit_screens, "read_visit", lambda *args: reading):
            answer = self.decider.answer(request)
        acted = answer["choice"] not in ("wait", "done", "stop")
        receipt = {"id": request["id"], "choice": answer["choice"], "dispatched": acted and dispatched}
        (self.mailbox / "receipts" / f"{request['id']}.json").write_text(json.dumps(receipt), encoding="utf-8")
        self.now += 2
        self.last_request = request
        return answer


class ConsultTest(unittest.TestCase):
    def test_exit_needs_a_dispatched_tap_and_evidence_of_leaving(self):
        d = Driver(self)
        self.assertEqual(d.step("consult", {"screen": "transition", "label": ""})["choice"], "wait")
        answer = d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT})
        self.assertEqual((answer["choice"], answer["x"], answer["y"], answer["expect"]), ("tap", 642, 1084, "終了"))
        self.assertEqual(answer["checks"], [{"roi": visit_screens.LABEL_ROI, "text": "相談"}])
        choices = [d.step("consult", {"screen": "transition", "label": "1"})["choice"] for _ in range(AWAY_FRAMES)]
        self.assertEqual(choices, ["wait"] * (AWAY_FRAMES - 1) + ["done"])

    def test_the_week_screen_ends_the_visit_only_after_the_exit(self):
        d = Driver(self)
        # 进入相谈的过场仍显示行动选择画面：尚未见到相谈画面时只等待
        self.assertEqual(d.step("consult", {"screen": "left", "label": "最終まで"})["choice"], "wait")
        d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT})
        self.assertEqual(d.step("consult", {"screen": "left", "label": "中間まで"})["choice"], "done")

    def test_an_exit_that_was_not_dispatched_is_tried_again(self):
        d = Driver(self)
        d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT}, dispatched=False)
        # 回执说没有发出：画面离开也不算离开，仍按画面处理
        self.assertEqual(d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT})["choice"], "tap")

    def test_story_before_the_shop_is_nudged(self):
        d = Driver(self)
        answer = d.step("consult", {"screen": "story", "label": "こいつら"})
        self.assertEqual((answer["choice"], answer["x"], answer["y"]), ("tap", 360, 300))

    def test_lists_and_dialogs_are_cancelled(self):
        for screen in ("list", "service_dialog", "exchange_dialog", "other_dialog"):
            d = Driver(self)
            answer = d.step("consult", {"screen": screen, "label": "強化", "service": "upgrade", "cancel": CANCEL})
            self.assertEqual((answer["choice"], answer["expect"]), ("tap", "キャンセル"), screen)

    def test_no_progress_stops_the_visit(self):
        d = Driver(self)
        d.step("consult", {"screen": "main", "label": "相談", "notice": True, "exit": EXIT})
        answers = [d.step("consult", {"screen": "main", "label": "相談", "notice": True, "exit": EXIT}) for _ in range(NO_PROGRESS)]
        self.assertEqual(answers[-1]["choice"], "stop")
        self.assertIn("no progress", answers[-1]["reason"])

    def test_a_re_entered_session_continues_the_visit_another_kind_starts_a_new_one(self):
        d = Driver(self)
        d.step("consult", {"screen": "main", "label": "相談", "notice": True})
        d.step("consult", {"screen": "main", "label": "相談", "notice": True}, session="s2")
        self.assertEqual(d.decider.visit.steps, 2)
        d.step("consult", {"screen": "main", "label": "相談", "notice": True}, session="s3", other="battle")
        self.assertEqual(d.decider.visit.steps, 1)

    def test_state_is_restored_after_a_restart(self):
        d = Driver(self)
        answer = d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT})
        row = {"request": d.last_request, "response": {"id": d.last_request["id"], "choice": "tap", "rule": answer["rule"]}}
        (d.mailbox / "decisions.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        d.decider = RuleDecider(d.mailbox, ocr=None, read_image=lambda path: None, clock=lambda: d.now)
        self.assertEqual(d.step("consult", {"screen": "left", "label": "中間まで"})["choice"], "done")


class StopAfterTest(unittest.TestCase):
    def test_the_supervised_visit_stops_at_its_verified_exit(self):
        d = Driver(self)
        d.decider.stop_after = "consult"
        d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT})
        answer = d.step("consult", {"screen": "left", "label": "中間まで"})
        self.assertEqual(answer["choice"], "stop")
        self.assertIn("--stop-after consult", answer["reason"])


class CustomizeTest(unittest.TestCase):
    def ids(self, *names):
        return [{"id": name} for name in names]

    def test_finish_then_confirm_only_the_end_dialog(self):
        d = Driver(self)
        screen = self.ids("tap_grid", "customize", "execute", "back", "wait", "stop", "finish")
        dialog = self.ids("dialog_cancel", "dialog_confirm", "wait", "stop")
        self.assertEqual(d.step("customize", {"screen": "list", "label": "特別指導"}, screen)["choice"], "finish")
        answer = d.step("customize", {"screen": "end_dialog", "label": ""}, dialog)
        self.assertEqual(answer["choice"], "dialog_confirm")
        self.assertEqual(answer["checks"][0]["text"], "終了確認")
        self.assertEqual(d.step("customize", {"screen": "other_dialog", "label": ""}, dialog)["choice"], "dialog_cancel")


def drink_rows(*rows):
    return [{"section": section, "ticked": ticked, "text": text, "box": [605, 400 + 120 * index, 50, 40]} for index, (section, ticked, text) in enumerate(rows)]


class DrinkKeepTest(unittest.TestCase):
    rows = drink_rows(("received", False, "やる気+3"), ("held", True, "好印象+3"), ("held", True, "スキルカード使用数追加+1"), ("held", True, "パラメータ上昇量増加30%"))
    names = ["ホットコーヒー", "ルイボスティー", "初星ホエイプロテイン", "ブーストエキス"]
    values = {"ホットコーヒー": 0.02, "ルイボスティー": 0.01, "初星ホエイプロテイン": 0.05, "ブーストエキス": 0.04}

    def answer_row(self, d, **extra):
        row = {"id": "r001", "task": "ghl/drink-keep", "names": self.names, "values": self.values, "capacity": 3, "policy": "deck-value-deck-value-v1", **extra}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    def reading(self, ticks, left=0):
        rows = [dict(row, ticked=tick) for row, tick in zip(self.rows, ticks)]
        return {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": left, "cut": False}

    def test_ghl_answer_is_applied_row_by_row_then_keep(self):
        d = Driver(self)
        self.answer_row(d)
        # 保留价值最高的三瓶：咖啡（收到的）换下红茶
        first = d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)
        self.assertEqual(first["choice"], "toggle_0")
        second = d.step("drink_keep", self.reading([True, True, True, True], left=None), DRINK)
        self.assertEqual(second["choice"], "toggle_1")
        third = d.step("drink_keep", self.reading([True, False, True, True], left=0), DRINK)
        self.assertEqual((third["choice"], third["expect"]), ("keep", "残す"))
        self.assertEqual(d.step("drink_keep", {"screen": "left"}, DRINK)["choice"], "done")

    def test_without_an_answer_only_complete_initial_ticks_are_kept(self):
        d = Driver(self)
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True]), DRINK)["choice"], "wait")
        d.now += rule_decider.GHL_WAIT
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True]), DRINK)["choice"], "keep")
        d = Driver(self)
        d.now += 0
        d.decider.clock = lambda: 10_000.0
        self.assertEqual(d.step("drink_keep", self.reading([False, True, False, True], left=1), DRINK)["choice"], "stop")

    def test_a_cut_list_is_read_whole_across_a_scroll(self):
        d = Driver(self)
        top = drink_rows(("received", False, "やる気+3"), ("received", False, "パラメータ+10"), ("held", True, "好印象+3"), ("held", True, "スキルカード使用数"))
        bottom = drink_rows(("held", True, "好印象+3"), ("held", True, "スキルカード使用数追加+1"), ("held", True, "パラメータ上昇量増加30%"))
        names_top = ["ホットコーヒー", "初星水", "ルイボスティー", "初星ホエイプロテイン"]
        names_bottom = ["ルイボスティー", "初星ホエイプロテイン", "ブーストエキス"]
        values = {"ホットコーヒー": 0.02, "初星水": 0.0, "ルイボスティー": 0.01, "初星ホエイプロテイン": 0.05, "ブーストエキス": 0.04}
        rows = [
            {"id": "r001", "task": "ghl/drink-keep", "names": names_top, "values": values, "capacity": 3},
            {"id": "r002", "task": "ghl/drink-keep", "names": names_bottom, "values": values, "capacity": 3},
        ]
        (d.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        first = d.step("drink_keep", {"screen": "keep", "rows": top, "keep": [351, 1143, 58, 33], "left": 0, "cut": True}, DRINK)
        self.assertEqual(first["choice"], "scroll_down")
        # 合并后五行：保留蛋白、精华、咖啡；去掉红茶。滚动后的画面上先切换红茶，再回到上方勾选咖啡
        second = d.step("drink_keep", {"screen": "keep", "rows": bottom, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}, DRINK)
        self.assertEqual(second["choice"], "toggle_0")
        bottom_after = [dict(bottom[0], ticked=False)] + bottom[1:]
        third = d.step("drink_keep", {"screen": "keep", "rows": bottom_after, "keep": [351, 1143, 58, 33], "left": 1, "cut": False}, DRINK)
        self.assertEqual(third["choice"], "scroll_up")
        top_now = [dict(top[0])] + [dict(top[1])] + [dict(top[2], ticked=False)] + [dict(top[3])]
        fourth = d.step("drink_keep", {"screen": "keep", "rows": top_now, "keep": [351, 1143, 58, 33], "left": 1, "cut": True}, DRINK)
        self.assertEqual(fourth["choice"], "toggle_0")
        top_done = [dict(top[0], ticked=True)] + top_now[1:]
        fifth = d.step("drink_keep", {"screen": "keep", "rows": top_done, "keep": [351, 1143, 58, 33], "left": 0, "cut": True}, DRINK)
        self.assertEqual(fifth["choice"], "keep")

    def test_a_partial_edit_never_passes_for_the_original(self):
        # 切换过一个勾选框之后（回执为已发出），即使画面又像初始勾选，GHL 不答时也不按默认保留
        d = Driver(self)
        d.decider.visit_for({"kind": "drink_keep", "id": "r000", "context": {"session_key": "s1"}})
        d.decider.visit.drinks = {"merged": None, "views": [], "target": None, "why": None, "ticks": None, "mutated": True}
        d.decider.clock = lambda: 10_000.0
        d.decider.last_kind = "drink_keep"
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True]), DRINK)["choice"], "stop")

    def test_repeated_texts_across_a_scroll_stop(self):
        d = Driver(self)
        top = drink_rows(("received", False, "集中+3"), ("held", True, "集中+3"), ("held", True, "集中+3"))
        bottom = drink_rows(("held", True, "集中+3"), ("held", True, "集中+3"), ("held", True, "パラメータ+10"))
        self.assertEqual(d.step("drink_keep", {"screen": "keep", "rows": top, "keep": [351, 1143, 58, 33], "left": 0, "cut": True}, DRINK)["choice"], "scroll_down")
        self.assertEqual(d.step("drink_keep", {"screen": "keep", "rows": bottom, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}, DRINK)["choice"], "stop")

    def test_an_answer_that_does_not_cover_the_rows_stops(self):
        d = Driver(self)
        self.answer_row(d, names=self.names[:3])
        d.decider.clock = lambda: 10_000.0
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True], left=1), DRINK)["choice"], "stop")


class DeckEditTest(unittest.TestCase):
    def test_a_paid_list_is_cancelled_then_the_run_stops(self):
        d = Driver(self)
        answer = d.step("deck_edit", {"screen": "list_paid", "label": "削除", "type": "delete", "cancel": CANCEL, "price": 125})
        self.assertEqual((answer["choice"], answer["expect"]), ("tap", "キャンセル"))
        self.assertEqual(d.step("deck_edit", {"screen": "left", "label": "相談"})["choice"], "stop")

    def test_a_free_pick_stops_before_l4(self):
        d = Driver(self)
        self.assertEqual(d.step("deck_edit", {"screen": "list_free", "label": "強化", "type": "strengthen"})["choice"], "stop")


class NoLlmDeciderTest(unittest.TestCase):
    battle = {"kind": "battle", "candidates": [{"id": "card_0"}, {"id": "card_1"}, {"id": "skip"}], "fallback": "card_0", "frame": "frames/x.png"}

    def setUp(self):
        self.mailbox = temporary_mailbox(self, "no_llm_")
        patcher = mock.patch("subprocess.run", side_effect=AssertionError("claude must not be called"))
        self.run_mock = patcher.start()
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
        self.run_mock.assert_not_called()

    def test_ghl_then_its_reference_then_the_fallback(self):
        answers = [
            ghl("ghl/battle-exam", {"1": 0.9}, {"1": "card_1"}, id="a"),
            {**ghl("ghl/battle-exam", {"1": 1.0}, {"1": "card_1", "2": "skip"}, id="b", ref={"policy": "B4", "key": "2"}), "decider": {"error": "timeout"}},
        ]
        (self.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(a) + "\n" for a in answers), encoding="utf-8")
        decider = self.decider()
        a, b, c = (self.handle(decider, rid, self.battle) for rid in ("a", "b", "c"))
        self.assertEqual((a["choice"], a["source"]), ("card_1", "ghl"))
        self.assertEqual((b["choice"], b["source"]), ("skip", "ghl"))
        self.assertIn("reference", b["ghl"])
        self.assertEqual((c["choice"], c["source"]), ("card_0", "fallback"))
        self.run_mock.assert_not_called()

    def test_the_four_kinds_go_to_the_rule_decider(self):
        decider = self.decider()
        decider.rule = mock.Mock()
        decider.rule.answer.return_value = {"choice": "tap", "x": 642, "y": 1084, "expect": "終了", "reason": "L0", "rule": {"kind": "consult"}}
        request = {"kind": "consult", "frame": "frames/q.png", "candidates": TAP, "fallback": "wait", "context": {"session_key": "s", "step": 0}}
        response = self.handle(decider, "q", request)
        self.assertEqual((response["choice"], response["source"], response["expect"], response["strict"]), ("tap", "rule", "終了", True))
        # 旧协议的请求没有规则要的候选：答 wait 并记下想要的动作（不算 fallback）
        decider.rule.answer.return_value = {"choice": "keep", "reason": "x"}
        response = self.handle(decider, "q2", request)
        self.assertEqual((response["choice"], response["source"], response["wanted"], response["unrepresentable"]), ("wait", "rule", "keep", True))
        # 其余种类的请求告诉规则决策者（判断访问是否连续）
        self.handle(decider, "b1", self.battle)
        decider.rule.observe.assert_called()
        self.run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
