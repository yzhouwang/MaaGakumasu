"""非凡（アノマリー）HUD 字段从画面到 GHL 帧的链路（GHL docs/integration/ANOMALY_READINESS.md §5，B4）。

第一部分不读截图：anomaly_block 只在读取器确认非凡 HUD 时给出 anomaly 字段，读不到的为 None，热意取自 Buff 列，
逻辑与感性的帧没有这个键。
第二部分读合成帧（research/produce/compose_anomaly_frames.py 用登记表的模板合成）：设置 ANOMALY_FRAMES_DIR 为合成
目录时，用真实的 MaaFramework OCR 与模板匹配读取每一帧，核对姿态、阶段、全力值、下一姿态与回合、保留张数与上限、
热意，并核对 ghl_frame 的 anomaly 字段；设置 ANOMALY_FRAMES_OUT 时把各帧的 GHL 帧写入该文件（GHL 的回放测试用）。
需要 MaaGakumasu.app 的 Python（maafw），且单独运行（与其他测试模块同一进程时 maafw 无法再创建 Resource，读帧部分会跳过）：
    ANOMALY_FRAMES_DIR=<目录> $APPPY -m unittest research.produce.test_anomaly_frames
"""

import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]
from ghl_frame import anomaly_block, ghl_frame  # noqa: E402

FIELDS = {
    "stance": "stance",
    "stance_stage": "stage",
    "full_power_charge": "charge",
    "next_stance": "next",
    "transition_after_turns": "turns",
    "held_cards_count": "held",
    "held_cards_capacity": "cap",
}


def observed(value):
    return {"value": value, "status": "observed"}


class AnomalyBlockTest(unittest.TestCase):
    def test_no_block_without_the_anomaly_hud(self):
        self.assertIsNone(anomaly_block({}))
        self.assertIsNone(anomaly_block({"anomaly": {"hud_present": False, "stance": observed(None)}}))
        frame = ghl_frame({"battle_state": {"layout": "exam", "hud_present": True, "fields": {}, "buffs": [], "anomaly": {"hud_present": False}}})
        self.assertNotIn("anomaly", frame)

    def test_fields_unread_stay_none_and_enthusiasm_comes_from_the_buffs(self):
        state = {
            "anomaly": {
                "hud_present": True,
                "stance": observed("strength"),
                "stance_stage": observed(2),
                "full_power_charge": {"value": None, "status": "unknown"},
                "next_stance": observed("preservation"),
                "transition_after_turns": observed(2),
                "held_cards_count": observed(1),
                "held_cards_capacity": observed(2),
            },
            "buffs": [{"key": "enthusiasm", "value": 5}, {"key": "goodImpressionTurns", "value": 3}],
        }
        self.assertEqual(
            anomaly_block(state),
            {"stance": "strength", "stage": 2, "fullPowerCharge": None, "nextStance": "preservation", "turnsToNext": 2, "held": 1, "heldCap": 2, "enthusiasm": 5},
        )
        self.assertIsNone(anomaly_block({**state, "buffs": []})["enthusiasm"])

    def test_held_count_and_enthusiasm_survive_an_unconfirmed_stance(self):
        """姿态图标未确认（のんびり 无模板等）时，单独读到的保留张数与热意照样转发，姿态各字段为 None。"""
        state = {
            "anomaly": {"hud_present": False, "stance": {"value": None, "status": "unknown"}, "held_cards_count": observed(1), "held_cards_capacity": observed(2)},
            "buffs": [{"key": "enthusiasm", "value": 10}],
        }
        self.assertEqual(
            anomaly_block(state),
            {"stance": None, "stage": None, "fullPowerCharge": None, "nextStance": None, "turnsToNext": None, "held": 1, "heldCap": 2, "enthusiasm": 10},
        )
        self.assertEqual(anomaly_block({**state, "buffs": []})["held"], 1)
        self.assertIsNone(anomaly_block({"anomaly": {"hud_present": False, "held_cards_count": {"value": None}}, "buffs": []}))


@unittest.skipUnless(os.environ.get("ANOMALY_FRAMES_DIR"), "ANOMALY_FRAMES_DIR 未设置：没有合成帧")
class AnomalyFramesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from produce.analysis import OfflineVision, normalized_image
        from produce.state import BattleStateReader
        from utils.image_io import read_image

        cls.dir = Path(os.environ["ANOMALY_FRAMES_DIR"])
        cls.expected = json.loads((cls.dir / "expected.json").read_text(encoding="utf-8"))["frames"]
        resource = ROOT / "assets" / "resource" / "base"
        try:
            vision = OfflineVision(resource, cls.dir / "vision_log")
        except RuntimeError as error:
            # 与其他测试模块同一进程运行时，maafw 无法再创建 Resource：此测试需单独运行（见模块说明）。
            raise unittest.SkipTest(f"maafw 的 Resource 在本进程中无法创建，请单独运行：{error}")
        vision.state_reader = BattleStateReader(ROOT / "assets" / "data" / "battle_buff_templates.json", vision._read_title, vision.match_buff_templates, resource / "image")
        cls.states = {}
        for name in cls.expected:
            cls.states[name] = vision.state_reader.read(normalized_image(read_image(cls.dir / f"{name}.png")))

    def test_every_field_is_read_as_composed_and_reaches_the_ghl_frame(self):
        frames = {}
        for name, want in self.expected.items():
            state = self.states[name]
            self.assertTrue(state["hud_present"], name)
            anomaly = state["anomaly"]
            self.assertTrue(anomaly["hud_present"], name)
            for field, key in FIELDS.items():
                self.assertEqual(anomaly[field]["value"], want[key], f"{name} {field}")
            enthusiasm = next((buff["value"] for buff in state["buffs"] if buff["key"] == "enthusiasm"), None)
            self.assertEqual(enthusiasm, want["enthusiasm"], f"{name} 热意")
            frame = ghl_frame({"battle_state": state, "cards": []})
            block = frame["anomaly"]
            self.assertEqual(
                block,
                {
                    "stance": want["stance"],
                    "stage": want["stage"],
                    "fullPowerCharge": want["charge"],
                    "nextStance": want["next"],
                    "turnsToNext": want["turns"],
                    "held": want["held"],
                    "heldCap": want["cap"],
                    "enthusiasm": want["enthusiasm"],
                },
                name,
            )
            frames[name] = frame
        if os.environ.get("ANOMALY_FRAMES_OUT"):
            Path(os.environ["ANOMALY_FRAMES_OUT"]).write_text(json.dumps(frames, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
