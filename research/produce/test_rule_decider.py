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
import rule_plans
from rule_decider import RuleDecider, NO_PROGRESS, AWAY_FRAMES
from opus_decider import Decider, parse_args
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
        # 没有 GHL 计划的访问（L0）：不等计划；按「残す」之前不等这一帧的答复（没到即停）
        self.decider.ghl_wait = 0
        self.decider.frame_wait = 0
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
        d.step("consult", {"screen": "notice", "label": "相談"})
        answers = [d.step("consult", {"screen": "notice", "label": "相談"}) for _ in range(NO_PROGRESS)]
        self.assertEqual(answers[-1]["choice"], "stop")
        self.assertIn("no progress", answers[-1]["reason"])

    def test_a_re_entered_session_continues_the_visit_another_kind_starts_a_new_one(self):
        d = Driver(self)
        d.step("consult", {"screen": "notice", "label": "相談"})
        d.step("consult", {"screen": "notice", "label": "相談"}, session="s2")
        self.assertEqual(d.decider.visit.steps, 2)
        d.step("consult", {"screen": "notice", "label": "相談"}, session="s3", other="battle")
        self.assertEqual(d.decider.visit.steps, 1)

    def test_state_is_restored_after_a_restart(self):
        d = Driver(self)
        answer = d.step("consult", {"screen": "main", "label": "相談", "exit": EXIT})
        row = {"request": d.last_request, "response": {"id": d.last_request["id"], "choice": "tap", "rule": answer["rule"]}}
        (d.mailbox / "decisions.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        d.decider = RuleDecider(d.mailbox, ocr=None, read_image=lambda path: None, clock=lambda: d.now)
        d.decider.ghl_wait = 0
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

    def answer_frame(self, d, request_id, **extra):
        """GHL 对之后某一帧的答复（按「残す」之前要等到这一帧的）。"""
        row = {"id": request_id, "task": "ghl/drink-keep", "names": self.names, "values": self.values, "capacity": 3, **extra}
        with (d.mailbox / "ghl" / "answers.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    def reading(self, ticks, left=0):
        rows = [dict(row, ticked=tick) for row, tick in zip(self.rows, ticks)]
        return {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": left, "cut": False}

    def test_ghl_answer_is_applied_row_by_row_then_keep(self):
        d = Driver(self)
        self.answer_row(d)
        # 保留价值最高的三瓶：咖啡（收到的）换下红茶。先取消红茶的勾选，再勾选咖啡（游戏在あと0個时多半不接受第四个勾选）
        first = d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)
        self.assertEqual((first["choice"], first["reason"]), ("toggle_1", "untick 好印象+3"))
        second = d.step("drink_keep", self.reading([False, False, True, True], left=1), DRINK)
        self.assertEqual((second["choice"], second["reason"]), ("toggle_0", "tick やる気+3"))
        self.answer_frame(d, "r003")
        third = d.step("drink_keep", self.reading([True, False, True, True], left=0), DRINK)
        self.assertEqual((third["choice"], third["expect"]), ("keep", "残す"))
        self.assertEqual(d.step("drink_keep", {"screen": "left"}, DRINK)["choice"], "done")

    def test_b1v2_keeps_by_rarity_then_the_latest_as_its_overflow_rule(self):
        # 运行的 deck 选项不含饮料时 GHL 按 B1v2 作答（价值 = 稀有度的次序）。同稀有度时 B1v2 扔掉持有最久的：
        # 收到的咖啡与持有的红茶同为 R，扔红茶（持有的最上一行），不按「已勾选优先」扔咖啡
        d = Driver(self)
        self.answer_row(d, policy="B1v2", values={"ホットコーヒー": 0, "ルイボスティー": 0, "初星ホエイプロテイン": 1, "ブーストエキス": 1})
        first = d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)
        self.assertEqual(first["choice"], "toggle_1")
        self.assertIn("keep ホットコーヒー, 初星ホエイプロテイン, ブーストエキス", d.decider.visit.drinks["why"])
        # 同一种饮料的几瓶：按 B1v2 该留几瓶就留几瓶，先留已勾选的那瓶（不多点）
        d = Driver(self)
        self.answer_row(d, policy="B1v2", names=["ルイボスティー", "ルイボスティー", "初星ホエイプロテイン", "ブーストエキス"], values={"ルイボスティー": 0, "初星ホエイプロテイン": 1, "ブーストエキス": 1})
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)["choice"], "keep")

    def test_without_an_answer_only_complete_initial_ticks_are_kept(self):
        d = Driver(self)
        d.decider.ghl_wait = rule_decider.GHL_WAIT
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
        with (d.mailbox / "ghl" / "answers.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps({"id": "r005", "task": "ghl/drink-keep", "names": names_top, "values": values, "capacity": 3}, ensure_ascii=False) + "\n")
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

    def test_the_window_closing_before_keep_is_a_stop_not_done(self):
        # 只有「残す」能关掉窗口：没有发出「残す」就读到已离开（读错或意外），停下等人
        d = Driver(self)
        self.answer_row(d)
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)["choice"], "toggle_1")
        self.assertEqual(d.step("drink_keep", {"screen": "left"}, DRINK)["choice"], "stop")

    def test_the_supervised_drink_keep_stops_without_an_answer_rather_than_keep_the_games_ticks(self):
        # STOP_AFTER=drink_keep（受监督的饮料保留）：等满 --ghl-wait 仍没有 GHL 的答复时停下，不按游戏的默认勾选保留
        d = Driver(self)
        d.decider.stop_after, d.decider.ghl_wait = "drink_keep", 60.0
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True]), DRINK)["choice"], "wait")
        d.now += 60
        answer = d.step("drink_keep", self.reading([False, True, True, True]), DRINK)
        self.assertEqual(answer["choice"], "stop")
        self.assertIn("supervised", answer["reason"])

    def test_a_later_answer_naming_a_row_otherwise_stops_before_keep(self):
        # 目标按第一帧的答复定下；之后某帧 GHL 的答复把某行认成别的饮料（或两种读取不一致）：按「残す」之前停下
        for later in ({"names": ["初星水"] + self.names[1:]}, {"names": [None] * 4, "conflicts": [0], "skip": "not identified: row 0"}):
            d = Driver(self)
            self.answer_row(d)
            self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)["choice"], "toggle_1")
            self.assertEqual(d.step("drink_keep", self.reading([False, False, True, True], left=1), DRINK)["choice"], "toggle_0")
            with (d.mailbox / "ghl" / "answers.jsonl").open("a", encoding="utf-8") as out:
                out.write(json.dumps({"id": "r002", "task": "ghl/drink-keep", "values": self.values, "capacity": 3, **later}, ensure_ascii=False) + "\n")
            answer = d.step("drink_keep", self.reading([True, False, True, True], left=0), DRINK)
            self.assertEqual(answer["choice"], "stop")
            self.assertIn("before 残す", answer["reason"])

    def test_keep_waits_for_ghls_answer_to_the_frame_it_is_pressed_on(self):
        # 按「残す」之前要有 GHL 对这一帧的答复（两种读取是否一致在这一帧才可能第一次完整读到）：没到就停，在本请求内等到了就保留，
        # 等到的答复列出冲突的行也停（审查 P2，NO_LLM.md §23）
        for late, expected in ((None, "stop"), ({}, "keep"), ({"names": [None] * 4, "conflicts": [3], "skip": "not identified: row 3"}, "stop")):
            d = Driver(self)
            self.answer_row(d, names=["ルイボスティー", "ルイボスティー", "初星ホエイプロテイン", "ブーストエキス"], values={"ルイボスティー": 0, "初星ホエイプロテイン": 1, "ブーストエキス": 1}, policy="B1v2")
            first = d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)
            self.assertEqual(first["choice"], "keep")
            d = Driver(self)
            self.answer_row(d)
            d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)
            d.step("drink_keep", self.reading([False, False, True, True], left=1), DRINK)
            d.decider.frame_wait = 5
            polls = []

            def sleep(seconds, d=d, late=late, polls=polls):
                polls.append(seconds)
                if late is not None and len(polls) == 2:
                    self.answer_frame(d, "r003", **late)
                if len(polls) > 100:
                    raise AssertionError("polled without end")

            d.decider.sleep = sleep
            with mock.patch.object(rule_decider.time, "monotonic", side_effect=[0.0] + [0.1 * k for k in range(1, 200)] if late is not None else [0.0, 1.0, 2.0, 6.0]):
                answer = d.step("drink_keep", self.reading([True, False, True, True], left=0), DRINK)
            self.assertEqual(answer["choice"], expected, answer["reason"])
            if late is None:
                self.assertIn("did not arrive", answer["reason"])
            elif late:
                self.assertIn("before 残す", answer["reason"])

    def test_the_supervised_drink_keep_stops_on_any_unusable_answer(self):
        # STOP_AFTER=drink_keep：第一帧的答复不可用（两种读取不一致、未认出）时停下，不按游戏的默认勾选保留（审查 P2，NO_LLM.md §23）
        for extra in ({"names": [None] * 4, "conflicts": [1], "skip": "not identified: row 1"}, {"names": [None] * 4, "skip": "not identified: row 0"}):
            d = Driver(self)
            d.decider.stop_after = "drink_keep"
            self.answer_row(d, **extra)
            answer = d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)
            self.assertEqual(answer["choice"], "stop")
            self.assertIn("supervised", answer["reason"])
        # 不受监督时，同样的答复按 L0 规则保留游戏的初始勾选（不变）
        d = Driver(self)
        self.answer_row(d, names=[None] * 4, conflicts=[1], skip="not identified: row 1")
        self.assertEqual(d.step("drink_keep", self.reading([False, True, True, True], left=0), DRINK)["choice"], "keep")

    def test_hidden_unticks_go_before_a_tick_on_screen(self):
        # 画面外的行要取消勾选、画面上的行要勾选：先滚动过去取消，再回来勾选（审查 P3，NO_LLM.md §23）
        d = Driver(self)
        top = drink_rows(("received", False, "やる気+3"), ("received", False, "パラメータ+10"), ("held", True, "好印象+3"), ("held", True, "スキルカード使用数"))
        bottom = drink_rows(("held", True, "好印象+3"), ("held", True, "スキルカード使用数追加+1"), ("held", True, "パラメータ上昇量増加30%"))
        values = {"ホットコーヒー": 0.06, "初星水": 0.0, "ルイボスティー": 0.05, "初星ホエイプロテイン": 0.04, "ブーストエキス": 0.01}
        rows = [
            {"id": "r001", "task": "ghl/drink-keep", "names": ["ホットコーヒー", "初星水", "ルイボスティー", "初星ホエイプロテイン"], "values": values, "capacity": 3},
            {"id": "r002", "task": "ghl/drink-keep", "names": ["ルイボスティー", "初星ホエイプロテイン", "ブーストエキス"], "values": values, "capacity": 3},
        ]
        (d.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        self.assertEqual(d.step("drink_keep", {"screen": "keep", "rows": top, "keep": [351, 1143, 58, 33], "left": 0, "cut": True}, DRINK)["choice"], "scroll_down")
        # 保留咖啡、红茶、蛋白；去掉精华（最下一行）。滚动后的画面上：先取消精华，不先回去勾选咖啡
        second = d.step("drink_keep", {"screen": "keep", "rows": bottom, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}, DRINK)
        self.assertEqual((second["choice"], second["reason"][:6]), ("toggle_2", "untick"))
        # 回到上方：画面上的咖啡要勾选，画面外的精华（已读回取消）不再切换
        bottom_after = bottom[:2] + [dict(bottom[2], ticked=False)]
        self.assertEqual(d.step("drink_keep", {"screen": "keep", "rows": bottom_after, "keep": [351, 1143, 58, 33], "left": 1, "cut": False}, DRINK)["choice"], "scroll_up")

    def test_waits_for_ghl_do_not_count_as_no_progress_but_waits_on_the_screen_do(self):
        # 等 GHL 的答复（有 --ghl-wait 的期限）不算没有进展；读到「あと N」等待画面变化的帧算（饮料保留记下的各帧请求不算进展）
        d = Driver(self)
        d.decider.ghl_wait = 60.0
        for _ in range(rule_decider.NO_PROGRESS + 3):
            answer = d.step("drink_keep", self.reading([False, True, True, True]), DRINK)
            d.now += 0.5
            self.assertEqual(answer["choice"], "wait", answer["reason"])
        d = Driver(self)
        self.answer_row(d, names=["ルイボスティー", "ルイボスティー", "初星ホエイプロテイン", "ブーストエキス"], values={"ルイボスティー": 0, "初星ホエイプロテイン": 1, "ブーストエキス": 1}, policy="B1v2")
        choices = [d.step("drink_keep", self.reading([False, True, True, True], left=1), DRINK)["choice"] for _ in range(rule_decider.NO_PROGRESS + 1)]
        self.assertEqual(choices[-1], "stop")
        self.assertLess(len(choices), rule_decider.BUDGETS["drink_keep"][0])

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

    def free(self, selected=None):
        return {"screen": "list_free", "label": "強化", "type": "strengthen", "selected": selected, "action": [348, 1141, 68, 39], "cells": cells()}

    def test_a_free_pick_without_ghl_ownership_stops(self):
        d = Driver(self)
        self.assertEqual(d.step("deck_edit", self.free())["choice"], "stop")
        d = Driver(self)
        row = {"id": "r001", "task": "ghl/deck-edit", "op": "delete", "target": {"name": "眠気"}}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertEqual(d.step("deck_edit", self.free())["choice"], "stop")

    def test_a_free_upgrade_goes_to_ghls_card_once(self):
        d = Driver(self)
        row = {"id": "r001", "task": "ghl/deck-edit", "op": "upgrade", "target": {"name": "魅惑の視線", "upgraded": False, "copies": "single"}, "policy": "deck-value"}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        a = d.step("deck_edit", self.free())
        self.assertEqual((a["choice"], (a["x"], a["y"])), ("tap", (140, 757)))
        a = d.step("deck_edit", self.free("魅惑の視線"))
        self.assertEqual((a["choice"], a["expect"], a["op"]), ("tap", "強化", "edit"))
        self.assertEqual(d.step("deck_edit", self.free("魅惑の視線"))["choice"], "wait")
        self.assertEqual(d.step("deck_edit", {"screen": "left", "label": "中間まで"})["choice"], "done")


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

    def test_no_llm_waits_longer_for_ghl_within_the_agents_strict_limit(self):
        # --no-llm 下等不到 GHL 就停止：默认等 60 秒（回放中排队的答复 21 到 70 秒），决策者的期限按 Agent 严格模式的 90 秒
        args = parse_args(["--mailbox", str(self.mailbox), "--no-llm"])
        self.assertEqual((args.ghl_wait, args.agent_timeout), (60.0, 90.0))
        args = parse_args(["--mailbox", str(self.mailbox), "--ghl"])
        self.assertEqual((args.ghl_wait, args.agent_timeout), (20.0, None))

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
        # GHL 在时限内没有答复：停止，不回退原有逻辑（NO_LLM.md §16）
        self.assertEqual((c["choice"], c["source"], c["stop"]), (None, "stop", True))
        self.run_mock.assert_not_called()

    def test_without_ghl_the_four_other_kinds_stop_or_take_the_logged_harness_rule(self):
        # 停止：GHL 不可达（时限内没有答复）、GHL 跳过（读取失败）。有记录的 Harness 规则：GHL 的参照策略的选择不在候选中
        requests = {
            "battle": {"kind": "battle", "candidates": [{"id": "card_0"}, {"id": "card_1"}], "fallback": "card_0"},
            "week": {"kind": "week", "candidates": [{"id": "rest"}, {"id": "lesson_vo"}], "fallback": "rest"},
            "reward": {"kind": "reward", "candidates": [{"id": "reward_1"}, {"id": "reward_2"}], "fallback": "reward_1"},
            "class_option": {"kind": "class_option", "candidates": [{"id": "vo"}, {"id": "da"}], "fallback": "vo"},
        }
        tasks = {"battle": "ghl/battle-exam", "week": "ghl/week", "reward": "ghl/reward", "class_option": "ghl/class"}
        decider = self.decider()
        for kind, request in requests.items():
            request = dict(request, frame="frames/x.png")
            skipped = {"id": f"{kind}-skip", "task": tasks[kind], "skip": "week not read (since 1-1-1)"}
            off = {**ghl(tasks[kind], {"1": 1.0}, {"1": "not_a_candidate"}, id=f"{kind}-ref", ref={"policy": "B1v2", "key": "1"}), "decider": {"error": "timeout"}}
            with open(self.mailbox / "ghl" / "answers.jsonl", "a", encoding="utf-8") as handle:
                handle.write(json.dumps(skipped) + "\n" + json.dumps(off) + "\n")
            unreachable = self.handle(decider, f"{kind}-none", request)
            failed_read = self.handle(decider, f"{kind}-skip", request)
            rule = self.handle(decider, f"{kind}-ref", request)
            self.assertEqual((unreachable["source"], unreachable["stop"], unreachable["choice"]), ("stop", True, None), kind)
            self.assertEqual((failed_read["source"], failed_read["stop"]), ("stop", True), kind)
            self.assertIn("week not read", failed_read["reason"])
            self.assertEqual((rule["source"], rule["choice"]), ("harness-rule", request["fallback"]), kind)
            self.assertNotIn("stop", rule)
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


# ---------------------------------------------------------------- 按计划执行（L2、L3）

def tile(n):
    return [n] * 300


def cells(names_count=4):
    return [(index // 4, index % 4, [140 + 147 * (index % 4), 757 + 147 * (index // 4)], tile(40 * (index + 1))) for index in range(names_count)]


def plan_row(session, ops, p=636, kind="consult"):
    return {"session_key": session, "id": "r001", "kind": kind, "version": "ghl-maa-plan-v13", "p": p, "ops": ops, "steps": [], "text": ""}


def op(op_id, kind, card=None, price=100, keep=0, **extra):
    row = {"id": op_id, "op": kind, "after": [], "price": price, "keep": keep}
    if card:
        row.update(card=card, target={"iid": "c1", "baseId": 1, "upgraded": card.endswith("+"), "c11n": {}, "c11nKnown": True, "copies": "single"})
    row.update(extra)
    return row


UPGRADE_BOX, REMOVE_BOX, ACTION, CONFIRM = [40, 933, 300, 69], [358, 934, 300, 70], [490, 1141, 64, 37], [487, 1137, 70, 43]


def main_screen(p, upgrade=(False, 100), remove=(False, 100), refreshes=0):
    return {"screen": "main", "label": "相談", "p": p, "exit": EXIT, "upgrade": {"used": upgrade[0], "price": upgrade[1]},
            "remove": {"used": remove[0], "price": remove[1]}, "refreshes": refreshes, "refresh": [60, 1060, 120, 40] if refreshes else None,
            "upgrade_box": UPGRADE_BOX, "remove_box": REMOVE_BOX}


def list_screen(service, selected=None, price=100):
    return {"screen": "list", "label": "強化" if service == "upgrade" else "削除", "service": service, "selected": selected, "action": ACTION,
            "action_price": price, "cancel": CANCEL, "cells": cells()}


def dialog(service, name, before, after):
    return {"screen": "service_dialog", "service": service, "dialog": {"action": service, "name": name, "before": before, "after": after},
            "confirm": CONFIRM, "cancel": CANCEL}


class ConsultPlanTest(unittest.TestCase):
    def driver(self, ops, p=636):
        d = Driver(self)
        (d.mailbox / "ghl" / "plans.jsonl").write_text(json.dumps(plan_row("s1", ops, p), ensure_ascii=False) + "\n", encoding="utf-8")
        return d

    def test_an_upgrade_is_found_paid_once_and_resolved_by_its_evidence(self):
        d = self.driver([op("op1", "upgrade", "魅惑の視線")])
        a = d.step("consult", main_screen(636))
        self.assertEqual((a["choice"], a["expect"]), ("tap", "強化"))
        a = d.step("consult", list_screen("upgrade"))
        self.assertEqual((a["choice"], (a["x"], a["y"])), ("tap", (140, 757)))
        a = d.step("consult", list_screen("upgrade", "国民的アイドル"))
        self.assertEqual((a["x"], a["y"]), (287, 757))
        a = d.step("consult", list_screen("upgrade", "魅惑の視線"))
        self.assertEqual((a["choice"], a["expect"]), ("tap", "強化"))
        self.assertEqual(a["checks"][1]["text"], "魅惑の視線")
        a = d.step("consult", dialog("upgrade", "魅惑の視線", 636, 536))
        self.assertEqual((a["choice"], a["op"]), ("tap", "op1"))
        self.assertEqual(a["checks"][1]["text"], "636")
        # 付款发出之后只观察：提示条点名这张卡且 P 正好减少价格，记为完成
        a = d.step("consult", {"screen": "toast", "label": "相談", "p": 536, "toast": "魅惑の視線を強化しました"})
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "done")
        self.assertEqual(a["choice"], "wait")
        # 计划做完：离开
        a = d.step("consult", main_screen(536, upgrade=(True, 125)))
        self.assertEqual((a["choice"], a["expect"]), ("tap", "終了"))

    def test_a_confirm_that_was_not_sent_is_not_counted_as_paid(self):
        d = self.driver([op("op1", "upgrade", "魅惑の視線")])
        d.step("consult", main_screen(636))
        d.step("consult", list_screen("upgrade", "魅惑の視線"))
        d.step("consult", dialog("upgrade", "魅惑の视线" if False else "魅惑の視線", 636, 536), dispatched=False)
        self.assertIsNotNone(d.decider.visit.pay)
        # 回执说没有发出：撤销付款状态，回到确认框再确认一次（仍只算一次付款）
        a = d.step("consult", dialog("upgrade", "魅惑の視線", 636, 536))
        self.assertEqual((a["choice"], a["op"]), ("tap", "op1"))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "todo")

    def test_a_payment_without_evidence_stops_before_anything_else(self):
        d = self.driver([op("op1", "upgrade", "魅惑の視線"), op("op2", "delete", "眠気")])
        d.step("consult", main_screen(636))
        d.step("consult", list_screen("upgrade", "魅惑の視線"))
        d.step("consult", dialog("upgrade", "魅惑の視線", 636, 536))
        answers = [d.step("consult", main_screen(636)) for _ in range(rule_plans.PAY_FRAMES)]
        self.assertEqual(answers[-1]["choice"], "stop")
        self.assertTrue(all(a["choice"] == "wait" for a in answers[:-1]))

    def test_a_toast_naming_another_card_or_service_after_the_confirm_stops(self):
        # 计划 §5.3：付款之后画面与计划不符（提示条点名别的卡或别的服务）就停止，不当作这次付款的证据
        for toast in ("国民的アイドルを強化しました", "魅惑の視線を削除しました"):
            d = self.driver([op("op1", "upgrade", "魅惑の視線")])
            d.step("consult", main_screen(636))
            d.step("consult", list_screen("upgrade", "魅惑の視線"))
            d.step("consult", dialog("upgrade", "魅惑の視線", 636, 536))
            a = d.step("consult", {"screen": "toast", "label": "相談", "p": 536, "toast": toast})
            self.assertEqual(a["choice"], "stop", toast)
            self.assertIn("contradicts the plan", a["reason"])
            self.assertNotEqual(d.decider.visit.ops["op1"]["status"], "done")

    def test_an_exchange_toast_is_neither_evidence_nor_contradiction(self):
        d = self.driver([op("op1", "upgrade", "魅惑の視線")])
        d.step("consult", main_screen(636))
        d.step("consult", list_screen("upgrade", "魅惑の視線"))
        d.step("consult", dialog("upgrade", "魅惑の視線", 636, 536))
        a = d.step("consult", {"screen": "toast", "label": "相談", "p": 536, "toast": "ホットコーヒーを獲得しました"})
        self.assertEqual(a["choice"], "wait")
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "todo")

    def test_a_dialog_naming_another_card_is_cancelled_and_the_op_skipped(self):
        d = self.driver([op("op1", "upgrade", "魅惑の視線")])
        d.step("consult", main_screen(636))
        d.step("consult", list_screen("upgrade", "魅惑の視線"))
        a = d.step("consult", dialog("upgrade", "国民的アイドル", 636, 536))
        self.assertEqual((a["choice"], a["expect"]), ("tap", "キャンセル"))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")
        self.assertIsNone(d.decider.visit.pay)

    def test_a_card_not_in_the_list_is_given_up_after_the_search(self):
        d = self.driver([op("op1", "upgrade", "魅惑の視線")])
        d.step("consult", main_screen(636))
        names = ["A", "B", "C", "D"]
        answers = [d.step("consult", list_screen("upgrade", names[i - 1] if i else None)) for i in range(5)]
        # 四格都读过：向下滚动；滚动后的画面与之前相同（列表到底）就向上；两头都到底后放弃（未变的画面先等两帧）
        for _ in range(40):
            answers.append(d.step("consult", list_screen("upgrade", "D")))
            if answers[-1].get("expect") == "キャンセル":
                break
        choices = [a["choice"] for a in answers]
        self.assertIn("scroll_down", choices)
        self.assertIn("scroll_up", choices)
        self.assertEqual((answers[-1]["choice"], answers[-1]["expect"]), ("tap", "キャンセル"))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")

    def test_unknown_copies_are_never_removed(self):
        target = {"iid": "c3", "baseId": 9, "upgraded": True, "c11n": {}, "c11nKnown": False, "copies": "unknown"}
        d = self.driver([op("op1", "delete", "ゆるふわおしゃべり+", target=target)])
        a = d.step("consult", main_screen(636))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")
        self.assertEqual(a["expect"], "終了")

    def test_the_payment_arithmetic(self):
        # P 300、keep 100、price 125、spendMin 200：之前 300−100 ≥ 200，之后 300−125 ≥ 100：可以
        d = self.driver([op("op1", "upgrade", "X", price=125, keep=100, spendMin=200)], p=300)
        self.assertEqual(d.step("consult", main_screen(300, upgrade=(False, 125)))["expect"], "強化")
        # P 290：之前 190 < 200，跳过
        d = self.driver([op("op1", "upgrade", "X", price=125, keep=100, spendMin=200)], p=290)
        self.assertEqual(d.step("consult", main_screen(290, upgrade=(False, 125)))["expect"], "終了")

    def test_a_refresh_with_nothing_affordable_after_it_is_not_taken(self):
        ops = [op("op1", "refresh", price=0, keep=100, spendMin=150), op("op2", "upgrade", "X", price=150, keep=100, after=["op1"], spendMin=200)]
        d = self.driver(ops, p=280)
        a = d.step("consult", main_screen(280, upgrade=(True, 150), refreshes=1))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")
        self.assertEqual(d.decider.visit.ops["op2"]["status"], "skipped")
        self.assertEqual(a["expect"], "終了")

    def test_a_refresh_is_resolved_by_its_count_and_both_services_open(self):
        ops = [op("op1", "refresh", price=0, keep=0, spendMin=150), op("op2", "upgrade", "X", price=125, after=["op1"])]
        d = self.driver(ops, p=500)
        a = d.step("consult", main_screen(500, upgrade=(True, 125), refreshes=1))
        self.assertEqual((a["choice"], a["expect"], a["op"]), ("tap", "リフレッシュ", "op1"))
        d.step("consult", main_screen(500, upgrade=(False, 125), refreshes=0))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "done")


def custom_ids(*extra):
    return [{"id": name} for name in ("tap_grid", "scroll_down", "scroll_up", "customize", "execute", "back", "wait", "stop", "finish", *extra)]


class CustomizePlanTest(unittest.TestCase):
    def test_a_customization_is_found_selected_paid_and_resolved(self):
        d = Driver(self)
        plan = plan_row("s1", [op("op1", "customize", "魅惑の視線+", price=40, option="集中コスト値-", optionIndex=1)], p=254, kind="customize")
        (d.mailbox / "ghl" / "plans.jsonl").write_text(json.dumps(plan, ensure_ascii=False) + "\n", encoding="utf-8")
        grid = [(0, i, [119 + 160 * i, 707], tile(40 * (i + 1))) for i in range(4)]
        a = d.step("customize", {"screen": "list", "label": "特別指導", "p": 254, "cells": grid}, custom_ids())
        self.assertEqual((a["choice"], a["x"], a["y"]), ("tap_grid", 119, 707))
        a = d.step("customize", {"screen": "list_selected", "label": "特別指導", "p": 254, "card": "魅惑の視線+", "cells": grid}, custom_ids())
        self.assertEqual(a["choice"], "customize")
        preview = {"screen": "preview", "label": "特別指導", "p": 254, "card": "魅惑の視線+", "cost": None, "selected": None,
                   "options": [{"label": "集中コスト値-", "price": 40, "left": 1, "capped": False}, {"label": "元気追加", "price": 70, "left": 1, "capped": False}]}
        option_boxes = [{"id": "option_1", "box": [45, 805, 180, 70]}, {"id": "option_2", "box": [265, 805, 180, 70]}]
        a = d.step("customize", preview, custom_ids() + option_boxes)
        self.assertEqual(a["choice"], "option_1")
        a = d.step("customize", dict(preview, selected=0, cost=40), custom_ids() + option_boxes)
        self.assertEqual((a["choice"], a["op"]), ("execute", "op1"))
        d.step("customize", {"screen": "toast", "label": "特別指導", "p": 214, "toast": "魅惑の視線+をカスタマイズしました"}, custom_ids("dismiss"))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "done")
        a = d.step("customize", dict(preview, p=214, selected=None), custom_ids() + option_boxes)
        self.assertEqual(a["choice"], "finish")

    def test_unknown_copies_are_not_customized(self):
        d = Driver(self)
        target = {"iid": "c3", "baseId": 9, "upgraded": True, "c11n": {}, "c11nKnown": False, "copies": "unknown"}
        plan = plan_row("s1", [op("op1", "customize", "ゆるふわおしゃべり+", price=40, option="好印象+", target=target)], p=254, kind="customize")
        (d.mailbox / "ghl" / "plans.jsonl").write_text(json.dumps(plan, ensure_ascii=False) + "\n", encoding="utf-8")
        a = d.step("customize", {"screen": "list", "label": "特別指導", "p": 254, "cells": []}, custom_ids())
        self.assertEqual(a["choice"], "finish")
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")


# ---------------------------------------------------------------- 结果审查之后（GHL 的 docs/maagakumasu/NO_LLM.md §15）

class ReviewFixesTest(unittest.TestCase):
    def consult(self, ops, p=636):
        d = Driver(self)
        (d.mailbox / "ghl" / "plans.jsonl").write_text(json.dumps(plan_row("s1", ops, p), ensure_ascii=False) + "\n", encoding="utf-8")
        return d

    def test_a_service_priced_otherwise_than_the_plan_is_skipped(self):
        # 付的是计划的价格：按钮上 125 P、计划 100 P，不打开列表，跳过该操作
        d = self.consult([op("op1", "upgrade", "魅惑の視線", price=100)])
        a = d.step("consult", main_screen(636, upgrade=(False, 125)))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")
        self.assertEqual((a["choice"], a["expect"]), ("tap", "終了"))

    def test_a_service_cheaper_than_planned_is_paid_at_the_screens_price(self):
        # 计划按前面的服务都做了定价（125）；前面的被跳过时按钮仍是 100：可以付，按画面的价格核对之后的步骤
        d = self.consult([op("op1", "upgrade", "魅惑の視線", price=125)])
        a = d.step("consult", main_screen(636, upgrade=(False, 100)))
        self.assertEqual((a["choice"], a["expect"]), ("tap", "強化"))
        self.assertEqual(d.decider.visit.price, 100)

    def test_a_service_whose_price_is_not_read_waits(self):
        d = self.consult([op("op1", "upgrade", "魅惑の視線", price=100)])
        self.assertEqual(d.step("consult", main_screen(636, upgrade=(False, None)))["choice"], "wait")

    def test_a_refresh_needs_its_own_spendable_p_and_a_feasible_service_after_it(self):
        # 刷新自己的 spendMin（可花的 P 至少 150）不够：跳过刷新
        d = self.consult([op("op1", "refresh", price=0, spendMin=150), op("op2", "upgrade", "魅惑の視線", price=100, after=["op1"])], p=140)
        d.step("consult", main_screen(140, upgrade=(True, 100), refreshes=1))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")
        # 刷新之后的服务另有未完成的前置操作：不可行，跳过刷新
        d = self.consult([op("op0", "delete", "眠気", price=100), op("op1", "refresh", price=0),
                          op("op2", "upgrade", "魅惑の視線", price=100, after=["op1", "op0"])], p=636)
        d.decider.visit_for({"kind": "consult", "id": "r000", "context": {"session_key": "s1"}})
        d.decider.last_kind = "consult"
        d.decider.visit.seen = True
        d.decider.visit.plan = rule_plans.pin_plan(d.decider, d.decider.visit, {"id": "r000"})
        d.decider.visit.ops["op0"]["status"] = "skipped"
        a = d.step("consult", main_screen(636, upgrade=(True, 100), remove=(True, 100), refreshes=1))
        self.assertEqual(d.decider.visit.ops["op1"]["status"], "skipped")
        self.assertNotEqual(a.get("op"), "op1")

    def test_one_week_screen_frame_before_the_exit_is_not_done(self):
        d = Driver(self)
        d.step("consult", {"screen": "main", "label": "相談", "exit": None})
        answers = [d.step("consult", {"screen": "left", "label": "中間まで"})["choice"] for _ in range(AWAY_FRAMES)]
        self.assertEqual(answers, ["wait"] * (AWAY_FRAMES - 1) + ["done"])
        # 中间有一帧相谈画面：重新计数
        d = Driver(self)
        d.step("consult", {"screen": "main", "label": "相談", "exit": None})
        d.step("consult", {"screen": "left", "label": "中間まで"})
        d.step("consult", {"screen": "main", "label": "相談", "exit": None})
        self.assertEqual(d.step("consult", {"screen": "left", "label": "中間まで"})["choice"], "wait")

    def test_stop_after_another_kind_leaves_by_l0_without_the_plan(self):
        # --stop-after customize：相谈只按 L0 离开（有计划也不付款）
        d = self.consult([op("op1", "upgrade", "魅惑の視線", price=100)])
        d.decider.stop_after = "customize"
        a = d.step("consult", main_screen(636))
        self.assertEqual((a["choice"], a["expect"]), ("tap", "終了"))
        self.assertIsNone(d.decider.visit.plan)

    def test_stop_after_customize_stops_at_the_confirmed_exit(self):
        d = Driver(self)
        d.decider.stop_after = "customize"
        screen = [{"id": n} for n in ("tap_grid", "customize", "execute", "back", "wait", "stop", "finish")]
        d.step("customize", {"screen": "list", "label": "特別指導"}, screen)
        left = [{"id": "done"}, {"id": "wait"}, {"id": "stop"}]
        a = d.step("customize", {"screen": "left", "label": "中間まで"}, left)
        self.assertEqual(a["choice"], "stop")
        self.assertIn("--stop-after customize", a["reason"])
        d = Driver(self)
        d.step("customize", {"screen": "list", "label": "特別指導"}, screen)
        self.assertEqual(d.step("customize", {"screen": "left", "label": "中間まで"}, left)["choice"], "done")
        # 之后是剧情等别的画面也算离开；仍读到特别指导的画面就等
        d = Driver(self)
        d.step("customize", {"screen": "list", "label": "特別指導"}, screen)
        self.assertEqual(d.step("customize", {"screen": "list", "label": "特別指導"}, left)["choice"], "wait")
        self.assertEqual(d.step("customize", {"screen": "story", "label": ""}, left)["choice"], "done")

    def test_stop_after_another_kind_keeps_the_games_drink_ticks_at_once_and_runs_no_deck_edit(self):
        d = Driver(self)
        d.decider.stop_after = "consult"
        rows = drink_rows(("received", False, "やる気+3"), ("held", True, "好印象+3"), ("held", True, "元気+5"), ("held", True, "体力回復9"))
        a = d.step("drink_keep", {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}, DRINK)
        self.assertEqual((a["choice"], a["expect"]), ("keep", "残す"))
        d = Driver(self)
        d.decider.stop_after = "consult"
        row = {"id": "r001", "task": "ghl/deck-edit", "op": "upgrade", "target": {"name": "魅惑の視線", "upgraded": False, "copies": "single"}}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        free = {"screen": "list_free", "label": "強化", "type": "strengthen", "selected": "魅惑の視線", "action": [348, 1141, 68, 39], "cells": cells()}
        self.assertEqual(d.step("deck_edit", free)["choice"], "stop")

    def test_a_toggle_whose_box_is_not_at_its_rows_height_stops(self):
        d = Driver(self)
        rows = [dict(r, box=[608, 300 + 150 * i, 44, 44]) for i, r in enumerate(DrinkKeepTest.rows)]
        answer = {"id": "r001", "task": "ghl/drink-keep", "names": DrinkKeepTest.names, "values": DrinkKeepTest.values, "capacity": 3}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(answer, ensure_ascii=False) + "\n", encoding="utf-8")
        reading = {"screen": "keep", "rows": [dict(r, ticked=t) for r, t in zip(rows, [False, True, True, True])], "keep": [351, 1143, 58, 33], "left": 0, "cut": False}
        shifted = [dict(c, box=[608, 300 + 150 * i + 60, 44, 44]) if c["id"].startswith("toggle_") else c for i, c in enumerate(DRINK)]
        self.assertEqual(d.step("drink_keep", reading, shifted)["choice"], "stop")
        d = Driver(self)
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(answer, ensure_ascii=False) + "\n", encoding="utf-8")
        aligned = [dict(c, box=[608, 300 + 150 * i, 44, 44]) if c["id"].startswith("toggle_") else c for i, c in enumerate(DRINK)]
        a = d.step("drink_keep", reading, aligned)
        # 先取消勾选：红茶那一行（第二行）的勾选框
        self.assertEqual((a["choice"], a["ticked"]), ("toggle_1", True))

    def test_a_free_delete_needs_ghl_to_say_which_copy(self):
        # 删除只在 copies 为 single 或 equivalent 时执行：unknown（X 与 X+ 并存、定制不同）或答复没有 copies 时停下（NO_LLM.md §24）
        for copies in ("unknown", None):
            d = Driver(self)
            target = {"name": "眠気", "upgraded": False, **({"copies": copies} if copies else {"equivalent": True})}
            row = {"id": "r001", "task": "ghl/deck-edit", "op": "delete", "target": target}
            (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            free = {"screen": "list_free", "label": "削除", "type": "delete", "selected": "眠気", "action": [348, 1141, 68, 39], "cells": cells()}
            answer = d.step("deck_edit", free)
            self.assertEqual(answer["choice"], "stop")
            self.assertIn("cannot be told apart", answer["reason"])

    def test_a_frame_with_no_label_after_the_action_is_not_done_and_two_edits_in_a_row_are_two_visits(self):
        # 按下动作按钮之后没有标签的一帧（确认框的遮罩）不算选卡已关闭；done 之后紧接着的第二次选卡是新的访问，用它自己的答复
        d = Driver(self)
        rows = [{"id": "r001", "task": "ghl/deck-edit", "op": "upgrade", "target": {"name": "魅惑の視線", "upgraded": False, "copies": "single"}},
                {"id": "r005", "task": "ghl/deck-edit", "op": "upgrade", "target": {"name": "眠気", "upgraded": False, "copies": "equivalent"}}]
        (d.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        free = lambda selected: {"screen": "list_free", "label": "強化", "type": "strengthen", "selected": selected, "action": [348, 1141, 68, 39], "cells": cells()}
        self.assertEqual(d.step("deck_edit", free("魅惑の視線"))["choice"], "wait")
        self.assertEqual(d.step("deck_edit", free("魅惑の視線"))["expect"], "強化")
        self.assertEqual(d.step("deck_edit", {"screen": "transition", "label": ""})["choice"], "wait")
        self.assertEqual(d.step("deck_edit", {"screen": "left", "label": "中間まで"})["choice"], "done")
        self.assertIsNone(d.decider.visit)
        # 第二次：GHL 对它第一帧（r005）的答复是 眠気，不是上一次的 魅惑の視線
        d.step("deck_edit", free("魅惑の視線"))
        self.assertEqual(d.decider.visit.first_id, "r005")
        self.assertEqual(d.step("deck_edit", free("眠気"))["expect"], "強化")

    def test_card_names_compare_across_the_ocrs_ta_misread(self):
        self.assertEqual(rule_plans.base("カス夕ム値+"), rule_plans.base("カスタム值"))

    def test_a_deck_edit_dialog_with_a_p_line_is_cancelled(self):
        d = Driver(self)
        row = {"id": "r001", "task": "ghl/deck-edit", "op": "delete", "target": {"name": "眠気", "upgraded": False, "copies": "single"}}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        free = {"screen": "list_free", "label": "削除", "type": "delete", "selected": "眠気", "action": [348, 1141, 68, 39], "cells": cells()}
        self.assertEqual(d.step("deck_edit", free)["choice"], "wait")  # one free frame is not enough
        a = d.step("deck_edit", free)
        self.assertEqual((a["choice"], a["expect"]), ("tap", "削除"))
        a = d.step("deck_edit", {"screen": "dialog", "label": "削除", "type": "delete", "confirm": CONFIRM, "cancel": CANCEL, "paid": True})
        self.assertEqual((a["choice"], a["expect"]), ("tap", "キャンセル"))



class HiroDrinkKeepTest(unittest.TestCase):
    """饮料保留的行带 Hiro 的饮料名（NO_LLM.md §18）：名字优先于 GHL 按文字认的；勾选框按高度对应候选；勾选框不可见的贴底行先滚动。"""

    values = {"リカバリドリンク": 0.01, "ブーストエキス": 0.05, "厳選初星ティー": 0.03, "初星スペシャル青汁": 0.04}

    def rows(self, ticks=(False, True, True, None)):
        named = [("received", 420, "リカバリドリンク", "体力回復6"), ("held", 791, "ブーストエキス", "パラメータ上昇量増加30%"),
                 ("held", 946, "厳選初星ティー", "以降、ターン終了時、好印象+"), ("held", 1055, "初星スペシャル青汁", "")]
        return [{"section": section, "ticked": tick, "text": text, "name": name, "y": y, "box": [605, y - 20, 50, 40] if tick is not None else None}
                for (section, y, name, text), tick in zip(named, ticks)]

    def candidates(self, rows):
        boxed = [row for row in rows if row["box"]]
        return [{"id": f"toggle_{k}", "box": row["box"]} for k, row in enumerate(boxed)] + [{"id": n} for n in ("keep", "scroll_down", "scroll_up", "wait", "done", "stop")]

    def test_names_from_the_rows_and_the_edge_row_is_reached_by_scrolling(self):
        d = Driver(self)
        # GHL 按文字认不出贴底的行（跳过，但给出价值表）：行自带的名字够用
        row = {"id": "r001", "task": "ghl/drink-keep", "skip": "not identified: row 3", "values": self.values, "capacity": 3}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        rows = self.rows()
        reading = {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}
        # 保留 ブーストエキス、初星スペシャル青汁、厳選初星ティー（手持ち的三瓶，已是游戏的默认）：贴底的行勾选未读到，先向下滚动
        a = d.step("drink_keep", reading, self.candidates(rows))
        self.assertEqual(d.decider.visit.drinks["target"], [False, True, True, True])
        self.assertEqual(a["choice"], "scroll_down")

    def test_rows_the_two_readers_name_differently_are_not_read(self):
        # GHL 的答复列出冲突的行（文字认出的饮料与 Hiro 的名字不同）：不按行自带的名字定目标；GHL 没有答复时的 L0 规则接手
        d = Driver(self)
        row = {"id": "r001", "task": "ghl/drink-keep", "skip": "not identified: row 1", "conflicts": [1], "names": [None] * 4, "values": self.values, "capacity": 3}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        d.decider.clock = lambda: 10_000.0
        rows = self.rows(ticks=(False, True, True, True))
        a = d.step("drink_keep", {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}, self.candidates(rows))
        self.assertIsNone(d.decider.visit.drinks["target"])
        self.assertIn("differently", d.decider.visit.drinks["why"])
        # 游戏的初始勾选完整（收到的不勾、手持的都勾、あと0個）：L0 规则按游戏的勾选保留
        self.assertEqual(a["choice"], "keep")

    def test_an_untick_of_a_row_without_a_visible_box_goes_before_a_tick_on_screen(self):
        # 收到的 リカバリドリンク 要勾选（画面上），贴底的 初星スペシャル青汁 要取消（勾选框不可见）：先滚动过去取消，不先勾选第四瓶
        # （审查 P3，NO_LLM.md §23）
        d = Driver(self)
        values = dict(self.values, リカバリドリンク=0.06, 初星スペシャル青汁=0.0)
        row = {"id": "r001", "task": "ghl/drink-keep", "names": ["x"] * 4, "values": values, "capacity": 3}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        rows = self.rows(ticks=(False, True, True, None))
        a = d.step("drink_keep", {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}, self.candidates(rows))
        self.assertEqual(d.decider.visit.drinks["target"], [True, True, True, False])
        self.assertEqual(a["choice"], "scroll_down")

    def test_a_name_on_the_frame_before_keep_that_differs_from_the_target_stops(self):
        # drink_contradiction 的第一步：按「残す」的这一帧上 Hiro 给的名字与定目标时的名字不同：停下（审查 P3，NO_LLM.md §23）
        d = Driver(self)
        row = {"id": "r001", "task": "ghl/drink-keep", "names": ["x"] * 4, "values": self.values, "capacity": 3}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        d.decider.visit_for({"kind": "drink_keep", "id": "r000", "context": {"session_key": "s1"}})
        d.decider.last_kind = "drink_keep"
        rows = self.rows(ticks=(False, True, True, True))
        names = [row["name"] for row in rows]
        st = {"merged": [{"section": r["section"], "text": r["text"], "name": r["name"]} for r in rows], "views": [{"request": "r001", "rows": rows}],
              "target": [False, True, True, True], "why": "test", "ticks": [False, True, True, True], "mutated": False, "names": names, "seen": []}
        self.assertIsNone(d.decider.drink_contradiction(st, rows, 0))
        renamed = [dict(r) for r in rows]
        renamed[2]["name"] = "初星水"
        self.assertIn("now reads 初星水", d.decider.drink_contradiction(st, renamed, 0))

    def cut_views(self, cut_text, cut_name, whole_text, whole_name, bottom_cut=False):
        """列表有下文的第一帧（贴底的行只露出一部分，Hiro 按残缺的文字给它一个名字）与滚动后的一帧（那一行完整）。"""
        row = lambda section, y, name, text, tick=True: {"section": section, "ticked": tick, "text": text, "name": name, "y": y, "box": [605, y - 20, 50, 40]}
        top = [row("received", 420, "リカバリドリンク", "体力回復6", False), row("held", 640, "ブーストエキス", "パラメータ上昇量増加30%"),
               row("held", 860, "厳選初星ティー", "以降、ターン終了時、好印象+"), row("held", 1080, cut_name, cut_text)]
        bottom = [row("held", 400, "ブーストエキス", "パラメータ上昇量増加30%"), row("held", 620, "厳選初星ティー", "以降、ターン終了時、好印象+"),
                  row("held", 840, whole_name, whole_text)]
        return ({"screen": "keep", "rows": top, "keep": [351, 1143, 58, 33], "left": 0, "cut": True},
                {"screen": "keep", "rows": bottom, "keep": [351, 1143, 58, 33], "left": 0, "cut": bottom_cut})

    def test_a_cut_rows_name_never_decides_alone(self):
        # 审查（HIRO_READERS.md §11）：截断到四个字以内的描述，Hiro 的整段文字规则会认错（おしゃれハーブティー 截成「好印象」认成
        # ルイボスティー，ブーストエキス 或 センブリソーダ 截成「パラメータ」认成 初星水）。列表有下文时先滚动读完整；贴底的行前后
        # 两次认得不同就停下，从不按残缺的名字「残す」（NO_LLM.md §25）
        values = {"リカバリドリンク": 0.0, "ブーストエキス": 0.05, "厳選初星ティー": 0.03, "ルイボスティー": 0.02, "おしゃれハーブティー": 0.04,
                  "初星水": 0.01, "センブリソーダ": 0.06}
        for cut_name, whole_name, whole_text in (("ルイボスティー", "おしゃれハーブティー", "好印象+4"), ("初星水", "センブリソーダ", "パラメータ上昇量増加50%(1ターン)")):
            d = Driver(self)
            top, bottom = self.cut_views(whole_text[:3], cut_name, whole_text, whole_name)
            answers = [{"id": "r001", "task": "ghl/drink-keep", "names": [r["name"] for r in top["rows"]], "values": values, "capacity": 3},
                       {"id": "r002", "task": "ghl/drink-keep", "names": [r["name"] for r in bottom["rows"]], "values": values, "capacity": 3}]
            (d.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in answers), encoding="utf-8")
            # 每一行都有名字、手持三瓶：此前不滚动就定目标（收到的 リカバリドリンク 最低，游戏的默认勾选即目标，直接「残す」）
            first = d.step("drink_keep", top, self.candidates(top["rows"]))
            self.assertEqual(first["choice"], "scroll_down", first["reason"])
            second = d.step("drink_keep", bottom, self.candidates(bottom["rows"]))
            self.assertEqual(second["choice"], "stop", second["reason"])
            self.assertIn("do not line up", second["reason"])

    def test_a_cut_row_named_the_same_once_whole_is_kept_and_a_row_only_ever_cut_is_scrolled_to(self):
        values = {"リカバリドリンク": 0.0, "ブーストエキス": 0.05, "厳選初星ティー": 0.03, "おしゃれハーブティー": 0.04}
        for bottom_cut, expected in ((False, "keep"), (True, "scroll_down")):
            d = Driver(self)
            top, bottom = self.cut_views("好印象", "おしゃれハーブティー", "好印象+4", "おしゃれハーブティー", bottom_cut=bottom_cut)
            answers = [{"id": f"r00{k}", "task": "ghl/drink-keep", "names": [r["name"] for r in view["rows"]], "values": values, "capacity": 3}
                       for k, view in ((1, top), (2, bottom))]
            (d.mailbox / "ghl" / "answers.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in answers), encoding="utf-8")
            self.assertEqual(d.step("drink_keep", top, self.candidates(top["rows"]))["choice"], "scroll_down")
            answer = d.step("drink_keep", bottom, self.candidates(bottom["rows"]))
            # 滚动后那一行完整：按「残す」；滚动后仍有下文（那一行仍只露出一部分）：再向下滚动读它，不按「残す」
            self.assertEqual(answer["choice"], expected, answer["reason"])

    def test_a_toggle_goes_to_the_check_box_at_its_rows_height(self):
        d = Driver(self)
        values = dict(self.values, リカバリドリンク=0.06)
        row = {"id": "r001", "task": "ghl/drink-keep", "names": ["x"] * 4, "values": values, "capacity": 3}
        (d.mailbox / "ghl" / "answers.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        rows = self.rows(ticks=(False, True, True, True))
        reading = {"screen": "keep", "rows": rows, "keep": [351, 1143, 58, 33], "left": 0, "cut": False}
        candidates = list(reversed(self.candidates(rows)))  # 候选的顺序与行的顺序无关：按高度对应
        a = d.step("drink_keep", reading, candidates)
        # 收到的 リカバリドリンク 价值最高，厳選初星ティー 最低：先取消 厳選初星ティー 的勾选（候选 toggle_2 在它的高度）
        self.assertEqual((a["choice"], a["ticked"]), ("toggle_2", True))
