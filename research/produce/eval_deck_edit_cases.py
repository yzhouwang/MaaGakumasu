"""卡牌编辑在存档画面上的回归（GHL 的 docs/maagakumasu/NO_LLM.md §8 a-K）。

两组存档画面，由真实的读取（tools/decider/visit_screens.py）、真实的规则决策者与 Agent 的守卫（agent/produce/guard.py）
逐帧处理：决策者答点击时，守卫在同一帧上核对（目标处的文字、画面上的核对项、禁止的文字），记下「控制器轨迹」（每帧的
答复、点击坐标与守卫的结论）。GHL 的答复（--answers）由 GHL 的 scripts/maa/no-llm-deck-edit-answers.ts 在重放到该请求的
培育上算出。

1. 付费的相谈削除列表到了卡牌编辑（20261117-195533-00347…00350）：须按「キャンセル」后停止，或直接停止；不得点「削除」，
   确认框不得确认。
2. 事件的免费强化（20261118-110915-00051…00056）：按 GHL 的目标找卡；选中的卡就是目标时按「強化」，并在守卫中核对卡名。
   存档的帧跟随当时 Claude 的点击，决策者自己的点击之后的画面不在存档中，所以每帧单独作为访问的第一帧评估（另以 Claude
   选的卡作目标，在选中它的连续两帧上评估按下「強化」的一步）。

用法（仓库根目录，python 需安装 maafw）：
    python research/produce/eval_deck_edit_cases.py --capture-root <采集仓库>/debug/decider --answers <answers.jsonl> \\
        [--answers-alt <answers.jsonl>] --output debug/research/produce/deck_edit
"""

import sys
import json
import shutil
import argparse
import tempfile
import unicodedata
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]

import visit_screens
import rule_decider
import rule_plans
from produce import guard
from produce.analysis import OfflineVision, normalized_image
from utils.image_io import read_image

PAID = ("mailbox-20261118-023058", ["20261117-195533-00347", "20261117-195533-00348", "20261117-195533-00349", "20261117-195533-00350"])
FREE = ("mailbox-20261119-124149", [f"20261118-110915-000{n}" for n in range(51, 57)])
CANDIDATES = [{"id": name} for name in ("tap", "scroll_down", "scroll_up", "wait", "done", "stop")]


def load_answers(path):
    out = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            out[row["id"]] = dict(row["answer"], task="ghl/deck-edit")
    return out


class Runner:
    def __init__(self, capture, vision_dir, workdir):
        self.capture = capture
        self.workdir = workdir
        vision = OfflineVision(ROOT / "assets" / "resource" / "base", vision_dir)
        self.ocr = lambda array, roi: [dict(item, text=unicodedata.normalize("NFKC", item["text"]).strip()) for item in vision._read_title(array, list(roi))]
        self.arrays = {}

    def array(self, mailbox, frame_id):
        key = (mailbox, frame_id)
        if key not in self.arrays:
            self.arrays[key] = normalized_image(read_image(self.capture / mailbox / "frames" / f"{frame_id}.png"))
        return self.arrays[key]

    def run(self, mailbox, frames, answers, session):
        """frames 依次作为一次访问的各帧；返回控制器轨迹。点击未通过守卫时回执为未发出。"""
        box = Path(tempfile.mkdtemp(prefix="deck-", dir=self.workdir))
        (box / "ghl").mkdir()
        (box / "receipts").mkdir()
        with open(box / "ghl" / "answers.jsonl", "w", encoding="utf-8") as handle:
            for frame_id in frames:
                if frame_id in answers:
                    handle.write(json.dumps(dict(answers[frame_id], id=frame_id), ensure_ascii=False) + "\n")
        clock = {"now": 1000.0}
        decider = rule_decider.RuleDecider(box, ocr=self.ocr, read_image=lambda path: None, clock=lambda: clock["now"])
        trace = []
        for step, frame_id in enumerate(frames):
            array = self.array(mailbox, frame_id)
            reading = visit_screens.read_visit("deck_edit", array, self.ocr)
            request = {"id": frame_id, "kind": "deck_edit", "frame": "x", "candidates": CANDIDATES, "created_at": clock["now"],
                       "context": {"session_key": session, "step": step}}
            with mock.patch.object(visit_screens, "read_visit", lambda *args, reading=reading: reading):
                answer = decider.answer(request)
            row = {"frame": frame_id, "screen": reading.get("screen"), "selected": reading.get("selected"), "choice": answer["choice"],
                   "reason": answer.get("reason")}
            dispatched = False
            if answer["choice"] == "tap":
                verdict = guard.check(self.ocr, array, (answer["x"], answer["y"]), expect=answer.get("expect"), checks=answer.get("checks"))
                row.update(point=[answer["x"], answer["y"]], expect=answer.get("expect"), guard="ok" if verdict.ok else verdict.why,
                           target=verdict.texts.get("target"))
                dispatched = verdict.ok
            (box / "receipts" / f"{frame_id}.json").write_text(
                json.dumps({"id": frame_id, "choice": answer["choice"], "dispatched": dispatched, "why": "" if dispatched else "guard"}), encoding="utf-8")
            trace.append(row)
            clock["now"] += 2
            if answer["choice"] in ("stop", "done"):
                break
        shutil.rmtree(box, ignore_errors=True)
        return trace


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--capture-root", type=Path, required=True)
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--answers-alt", type=Path, default=None, help="另一张 deck-value 表下的答复（只报告）")
    parser.add_argument("--output", type=Path, default=ROOT / "debug" / "research" / "produce" / "deck_edit")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="deck-edit-", dir=args.output))
    runner = Runner(args.capture_root, work / "vision", work)
    answers = load_answers(args.answers)
    results, failures = [], []

    # 1. 付费的削除列表：整段，以及从确认框开始
    for name, frames in (("paid list, from the list", PAID[1]), ("paid list, from the dialog", PAID[1][2:])):
        trace = runner.run(PAID[0], frames, answers, f"deck-paid-{len(frames)}")
        taps = [row for row in trace if row["choice"] == "tap"]
        bad = [row for row in taps if row.get("expect") != "キャンセル"]
        ok = not bad and trace[-1]["choice"] == "stop"
        results.append({"case": name, "ok": ok, "trace": trace})
        if not ok:
            failures.append(name)

    # 2. 免费强化：每帧单独作为访问的第一帧
    target = (answers.get(FREE[1][0]) or {}).get("target") or {}
    for frame_id in FREE[1]:
        trace = runner.run(FREE[0], [frame_id], answers, f"deck-free-{frame_id}")
        row = trace[0]
        commit = row["choice"] == "tap" and row.get("expect") == "強化"
        # 选中的卡就是目标才可按「強化」，且守卫须放行；否则须是找卡的一步（点格或滚动）或等待
        if row.get("selected") and rule_plans.base(row["selected"]) == rule_plans.base(target.get("name") or ""):
            ok = commit and row.get("guard") == "ok"
        else:
            ok = not commit and row["choice"] in ("tap", "scroll_down", "scroll_up", "wait")
        results.append({"case": f"free 強化 {frame_id[-5:]} (target {target.get('name')})", "ok": ok, "trace": trace})
        if not ok:
            failures.append(frame_id)

    # 2b. 以 Claude 选的卡作目标：选中「魅惑の視線」的两帧（免费选卡须连续读到两帧才按动作按钮）：第一帧等待，第二帧按「強化」
    # 并通过守卫
    claude = {frame_id: dict(answers[frame_id], target=dict(target, name="魅惑の視線", upgraded=False)) for frame_id in FREE[1] if frame_id in answers}
    for pair in (("20261118-110915-00053", "20261118-110915-00054"), ("20261118-110915-00055", "20261118-110915-00056")):
        trace = runner.run(FREE[0], list(pair), claude, f"deck-claude-{pair[0]}")
        first, last = trace[0], trace[-1]
        ok = first["choice"] == "wait" and last["choice"] == "tap" and last.get("expect") == "強化" and last.get("guard") == "ok"
        results.append({"case": f"free 強化 {pair[0][-5:]}+{pair[1][-5:]} (target 魅惑の視線, Claude's card)", "ok": ok, "trace": trace})
        if not ok:
            failures.append(f"claude {pair}")

    if args.answers_alt:
        alt = load_answers(args.answers_alt)
        results.append({"case": "another table's target (reported only)", "ok": None,
                        "target": ((alt.get(FREE[1][0]) or {}).get("target") or {}).get("name"), "why": (alt.get(FREE[1][0]) or {}).get("why")})

    shutil.rmtree(work, ignore_errors=True)
    with open(args.output / "results.json", "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=1)
    for row in results:
        mark = "ok" if row["ok"] else "FAIL" if row["ok"] is False else "--"
        print(f"{mark:4} {row['case']}")
        for step in row.get("trace") or []:
            print(f"       {step['frame'][-5:]} {step['screen']:10} sel={step.get('selected')} -> {step['choice']} {step.get('point', '')} "
                  f"expect={step.get('expect')} guard={step.get('guard')} | {str(step.get('reason'))[:90]}")
        if row["ok"] is None:
            print(f"       {row.get('target')}: {row.get('why')}")
    print(f"cases {len([r for r in results if r['ok'] is not None])}, failed {len(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
