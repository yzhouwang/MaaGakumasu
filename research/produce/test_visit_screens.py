"""相谈与卡牌编辑画面读取（tools/decider/visit_screens.py）的回归：合成的 OCR 结果，只检验类别与字段的判定逻辑。"""

import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]

import visit_screens as vs


def fake_ocr(items):
    """items: [(text, [x, y, w, h])]；返回框中心落在区域内的文字（与 OfflineVision 同格式）。"""

    def ocr(array, roi):
        x0, y0, w, h = roi
        out = []
        for text, box in items:
            cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
            if x0 <= cx < x0 + w and y0 <= cy < y0 + h:
                out.append({"text": text, "box": list(box), "confidence": 0.95})
        return out

    return ocr


def frame(items, array=None):
    return vs.Frame(np.zeros((1280, 720, 3), dtype=np.uint8) if array is None else array, fake_ocr(items))


MAIN = [
    ("相談", [60, 40, 60, 30]),
    ("強化", [123, 955, 60, 30]),
    ("125", [230, 955, 50, 30]),
    ("削除", [439, 955, 60, 30]),
    ("100", [550, 955, 50, 30]),
    ("交換する", [320, 1070, 120, 30]),
    ("終了", [620, 1070, 60, 30]),
]


class ConsultReaderTest(unittest.TestCase):
    def test_trigger_banner_is_a_notice_not_the_service_dialog(self):
        # P 道具的触发横幅「メンタルスキルカード強化時、ボーカル上昇+5」盖在相谈主画面上：含「スキルカード強化」，但不是确认框
        items = MAIN + [("メンタルスキルカード強化", [170, 465, 290, 30]), ("時、ボーカル上昇+5", [125, 500, 230, 30])]
        self.assertEqual(vs.read_consult(frame(items))["screen"], "notice")

    def test_banner_on_one_line_is_a_notice(self):
        items = MAIN + [("メンタルスキルカード強化時、ボーカル上昇+5", [125, 480, 400, 30])]
        self.assertEqual(vs.read_consult(frame(items))["screen"], "notice")

    def test_remove_dialog_over_a_list_with_its_upgrade_check_button(self):
        # 删除确认框：列表上方的「強化確認」按钮也在确认框的区域里，服务仍按问句与标题读为删除
        items = [
            ("削除", [60, 40, 60, 30]),
            ("強化確認", [68, 275, 80, 25]),
            ("スキルカード削除", [60, 635, 250, 35]),
            ("Pポイントを使用してスキルカードを削除しますか?", [55, 720, 560, 30]),
            ("キャンセル", [170, 1145, 140, 30]),
            ("削除", [495, 1145, 60, 30]),
        ]
        reading = vs.read_consult(frame(items))
        self.assertEqual(reading["screen"], "service_dialog")
        self.assertEqual(reading["service"], "remove")
        self.assertIsNotNone(reading["confirm"])

    def test_upgrade_dialog(self):
        items = [
            ("強化", [60, 40, 60, 30]),
            ("スキルカード強化", [60, 255, 250, 35]),
            ("Pポイントを使用してスキルカードを強化しますか?", [55, 340, 560, 30]),
            ("キャンセル", [170, 1145, 140, 30]),
            ("強化", [495, 1145, 60, 30]),
        ]
        reading = vs.read_consult(frame(items))
        self.assertEqual((reading["screen"], reading["service"]), ("service_dialog", "upgrade"))


def painted_grid(rows_y):
    """在卡牌网格的各列画出彩色的格（卡框内部颜色丰富），行中心为 rows_y。"""
    array = np.full((1280, 720, 3), 60, dtype=np.uint8)
    rng = np.random.default_rng(0)
    spec = vs.GRIDS["list"]
    width, height = spec["cell"]
    for y in rows_y:
        for x in spec["columns"]:
            array[y - height // 2 : y + height // 2, x - width // 2 : x + width // 2] = rng.integers(0, 255, (height // 2 * 2, width // 2 * 2, 3))
    return array


class DeckEditReaderTest(unittest.TestCase):
    def test_free_list_with_a_wide_number_under_the_button_is_free(self):
        # 免费的选卡：按钮下方模糊背景上读到横跨全宽的「000」，不是价格
        items = [("強化", [25, 40, 60, 30]), ("魅惑の視線", [195, 110, 150, 30]), ("強化", [349, 1141, 63, 37]), ("000", [0, 1176, 720, 50])]
        reading = vs.read_deck_edit(frame(items))
        self.assertEqual(reading["screen"], "list_free")
        self.assertIsNone(reading["price"])

    def test_paid_list_has_a_price_under_the_button(self):
        items = [("削除", [25, 40, 60, 30]), ("キャンセル", [166, 1141, 145, 34]), ("削除", [491, 1140, 63, 38]), ("125", [500, 1185, 60, 30])]
        reading = vs.read_deck_edit(frame(items))
        self.assertEqual((reading["screen"], reading["price"]), ("list_paid", 125))

    def test_the_grid_cells_are_read_for_the_search(self):
        # 找卡要点格：读取给出各格的中心（与相谈列表同一网格）
        items = [("強化", [25, 40, 60, 30]), ("強化", [349, 1141, 63, 37])]
        reading = vs.read_deck_edit(frame(items, painted_grid([757, 904, 1051])))
        self.assertEqual(len(reading["rows"]), 3)
        self.assertEqual(len(reading["cells"]), 12)
        self.assertEqual(reading["cells"][0][2], [140, reading["rows"][0]])


if __name__ == "__main__":
    unittest.main()
