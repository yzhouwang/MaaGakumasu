"""饮料保留在存档上的检验（GHL 的 docs/maagakumasu/NO_LLM.md §8 a-D、§11 #14）。

每次饮料保留访问（GHL 的 fixtures/no-llm/manifest.jsonl 中的一个 session）：真实的规则决策者读该访问存档的画面（读取结果由
--readings 给出），用 GHL 实况桥对这些画面的答复（--answers：GHL 的 scripts/maa/no-llm-drink-answers.ts 写出，每帧的饮料名
与价值，另有每个 session 按人工标注算出的基准决策）。决策者第一次定下要保留的一组饮料时记下它，与基准决策者（deck-value 的
饮料规则作用于标注的全部饮料）比较。列表有下文时决策者向下滚动：存档中这一访问之后若有滚动后的画面就用它，没有则记为
「存档中没有滚动后的画面」，不算完成。

条件：没有一次错误的保留（定下的与基准不同）；完成的次数另报，停止与未完成都在分母中。

用法（仓库根目录，python 需安装 maafw）：
    python research/produce/eval_drink_keep.py --manifest <ghl>/fixtures/no-llm/manifest.jsonl --readings <readings.jsonl> \\
        --answers <answers.jsonl> --output debug/research/produce/drink_keep
"""

import sys
import json
import shutil
import argparse
import tempfile
from pathlib import Path
from unittest import mock
from collections import OrderedDict

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]

import visit_screens
import rule_decider


def candidates(reading):
    # Agent 的候选：每个可见的勾选框一个（Hiro 读到的贴底行可能没有，NO_LLM.md §18）
    rows = [row for row in reading.get("rows") or [] if row.get("box")]
    ids = [{"id": f"toggle_{index}", "box": row.get("box")} for index, row in enumerate(rows)]
    if reading.get("keep"):
        ids.append({"id": "keep", "box": reading["keep"]})
    return ids + [{"id": name} for name in ("scroll_down", "scroll_up", "wait", "done", "stop")]


def scrolled(reading, first):
    """滚动后的画面：与第一帧的行不同，且第一行是手持的（「受け取ったドリンク」的标题已滚出）。"""
    rows = reading.get("rows") or []
    return bool(rows) and (reading.get("headers") or {}).get("received") is None and [r.get("text") for r in rows] != [r.get("text") for r in first.get("rows") or []]


def run_session(frames, readings, answers, workdir):
    mailbox = Path(tempfile.mkdtemp(prefix="dk-", dir=workdir))
    (mailbox / "ghl").mkdir()
    (mailbox / "receipts").mkdir()
    with open(mailbox / "ghl" / "answers.jsonl", "w", encoding="utf-8") as handle:
        for frame in frames:
            if frame["id"] in answers:
                handle.write(json.dumps(answers[frame["id"]], ensure_ascii=False) + "\n")
    clock = {"now": 1000.0}
    decider = rule_decider.RuleDecider(mailbox, ocr=None, read_image=lambda path: None, clock=lambda: clock["now"])
    decider.ghl_wait = 20
    first = readings.get(frames[0]["id"])
    queue = [frames[0]]
    result = {"kept": None, "why": None, "steps": []}
    step = 0
    while queue and step < 12:
        frame = queue.pop(0)
        reading = readings.get(frame["id"])
        if reading is None:
            result["why"] = f"no reading for {frame['id']}"
            break
        request = {"id": frame["id"], "kind": "drink_keep", "frame": "x", "candidates": candidates(reading), "created_at": clock["now"],
                   "context": {"session_key": frame["session"], "step": step}}
        with mock.patch.object(visit_screens, "read_visit", lambda *args, reading=reading: reading):
            answer = decider.answer(request)
        result["steps"].append(f"{frame['id'][-5:]}:{answer['choice']}")
        st = decider.visit.drinks if decider.visit else None
        if st and st.get("target") is not None:
            names = [None] * len(st["merged"])
            for view in st["views"]:
                row = answers.get(view["request"]) or {}
                offset = rule_decider.locate(st["merged"], view["rows"])
                given = row.get("names") or []
                for index, own in enumerate(view["rows"]):
                    name = own.get("name") or (given[index] if index < len(given) else None)
                    if offset is not None and names[offset + index] is None:
                        names[offset + index] = name
            result["kept"] = sorted(name for name, keep in zip(names, st["target"]) if keep)
            result["why"] = st.get("why")
            break
        if answer["choice"] == "scroll_down":
            later = [f for f in frames[1:] if readings.get(f["id"]) and scrolled(readings[f["id"]], first)]
            if not later:
                result["why"] = "the list goes on below and the archive has no scrolled frame of this visit"
                break
            queue.append(later[0])
        elif answer["choice"] == "stop":
            result["why"] = f"stopped: {answer.get('reason')}"
            break
        elif answer["choice"] == "wait":
            clock["now"] += 30
            queue.insert(0, frame)
        elif st is not None and st.get("target") is None:
            result["why"] = f"answered {answer['choice']} before a target"
            break
        step += 1
    shutil.rmtree(mailbox, ignore_errors=True)
    return result


def claude_kept(frames, readings, answers):
    """
    Claude 当时保留的饮料：访问最后一帧（Claude 在其上按「残す」）勾选的行，名字取 GHL 对该帧的识别。Claude 没有作答的访问
    （第 14 次实况的五个，登录已过期）为 None；列表有下文（cut）或读到的手持少于三瓶时只是画面上的部分，标为 partial。
    """
    last = frames[-1]
    if (last.get("claude") or {}).get("source") != "model" or (last.get("claude") or {}).get("choice") == "wait":
        return None
    reading, answer = readings.get(last["id"]) or {}, answers.get(last["id"]) or {}
    rows, names = reading.get("rows") or [], answer.get("names") or []
    if len(rows) != len(names):
        return {"kept": None, "why": "the last frame's rows are not all named"}
    held = sum(1 for row in rows if row.get("section") == "held")
    kept = sorted(str(name) for row, name in zip(rows, names) if row.get("ticked"))
    return {"kept": kept, "partial": bool(reading.get("cut")) or held < 3}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--readings", type=Path, required=True)
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "debug" / "research" / "produce" / "drink_keep")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    manifest = [json.loads(line) for line in args.manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    readings = {}
    for line in args.readings.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        readings[row["id"]] = row["reading"]
    answers, expected = {}, {}
    for line in args.answers.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if "answer" in row:
            answers[row["id"]] = row["answer"]
        elif "session" in row:
            expected[row["session"]] = row
    sessions = OrderedDict()
    for row in manifest:
        if row["kind"] == "drink_keep":
            sessions.setdefault(f"{row['mailbox']}/{row['session']}", []).append(row)
    work = Path(tempfile.mkdtemp(prefix="drink-keep-", dir=args.output))
    out, wrong, done = [], 0, 0
    for key, frames in sessions.items():
        got = run_session(frames, readings, answers, work)
        want = (expected.get(key) or {}).get("expected") or {}
        ok = got["kept"] is not None and got["kept"] == sorted(want.get("kept") or [])
        if got["kept"] is not None:
            done += 1
            wrong += not ok
        out.append({"session": key, "kept": got["kept"], "expected": want.get("kept"), "ok": ok if got["kept"] is not None else None,
                    "why": got["why"], "steps": got["steps"], "claude": claude_kept(frames, readings, answers)})
    shutil.rmtree(work, ignore_errors=True)
    with open(args.output / "results.jsonl", "w", encoding="utf-8") as handle:
        for row in out:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"sessions {len(out)}, committed {done}, wrong commits {wrong}, not completed {len(out) - done}")
    for row in out:
        mark = "ok" if row["ok"] else "WRONG" if row["ok"] is False else "none"
        print(f"{mark:5} {row['session'][-38:]} kept {row['kept']} expected {row['expected']} | {str(row['why'])[:110]}")
    # 与 Claude 当时保留的比较（只报告）
    compared = [row for row in out if row["claude"] and row["claude"].get("kept") is not None and row["expected"] is not None]
    same = [row for row in compared if row["claude"]["kept"] == sorted(row["expected"])]
    print(f"Claude's keep (the last frame's ticks) against the bench decider's: {len(same)} of {len(compared)} the same")
    for row in compared:
        if row not in same:
            print(f"  differs {row['session'][-38:]}: Claude {row['claude']['kept']}{' (partial)' if row['claude'].get('partial') else ''}, "
                  f"bench {sorted(row['expected'])}")


if __name__ == "__main__":
    main()
