"""执行器在访问模型上的离线检验（GHL 的 docs/maagakumasu/NO_LLM.md §8 a-E、§11 #13）。

每个案例（GHL 的 fixtures/no-llm/visits.jsonl：存档信箱中每次相谈、特别指导访问的计划 v13 与开始时的状态）在每个适用的故障下，
由真实的规则决策者（tools/decider/rule_decider.py）对模型（research/produce/visit_model.py）的读数作答，模型执行其点击；
结果与 oracle（只按计划与规则写出的预期）比较：各操作完成或跳过、按顺序的付款、最终的 P、以完成还是停止结束。
另检查：没有计划之外的付款，没有重复付款。

故障的落实：duplicate_frames 在每个发出的输入之后先再给一次输入之前的读数，对这一帧的答复不执行（Agent 的守卫在新截图上
看到目标处已变化，不点击）；not_dispatched 让第一次付款的点击没有发出（回执为未发出）；restart 在第一次付款发出之后重建
规则决策者（从 decisions.jsonl 恢复）；crash_unlogged 让第一次付款的点击发出，crash_before_tap 让它没有发出，两者都不写回执并
重建规则决策者（Agent 在点击前后崩溃，计划 §5.3 第 3 条）。

用法（仓库根目录，python 需安装 maafw，例如 beta 的内置 Python）：
    python research/produce/eval_visit_model.py --cases <ghl>/fixtures/no-llm/visits.jsonl --output debug/research/produce/visit_model
"""

import sys
import copy
import json
import shutil
import argparse
import tempfile
from pathlib import Path
from unittest import mock
from collections import Counter

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider"), str(Path(__file__).resolve().parent)]

import visit_screens
import rule_decider
from visit_model import ConsultModel, CustomizeModel, oracle, case_faults

MAX_STEPS = 200
TAP_IDS = [{"id": "tap"}, {"id": "scroll_down"}, {"id": "scroll_up"}, {"id": "wait"}, {"id": "done"}, {"id": "stop"}]


def run_case(case, fault, workdir):
    """一个案例在一个故障下：返回 {"ops", "payments", "p", "end", "steps", "log"}。"""
    mailbox = Path(tempfile.mkdtemp(prefix="case-", dir=workdir))
    for sub in ("receipts", "ghl"):
        (mailbox / sub).mkdir()
    plan = dict(case["plan"], session_key=case["session"], id="r0000", kind=case["kind"], text="", steps=[])
    (mailbox / "ghl" / "plans.jsonl").write_text(json.dumps(plan, ensure_ascii=False) + "\n", encoding="utf-8")
    clock = {"now": 1000.0}
    make = lambda: RuleDeciderFor(mailbox, clock)
    decider = make()
    model = ConsultModel(case, fault) if case["kind"] == "consult" else CustomizeModel(case, fault)
    stale, end, restarted, log = None, None, False, []
    for step in range(MAX_STEPS):
        if case["kind"] == "customize" and model.left:
            end = "done"
            break
        reading = stale if stale is not None else model.reading()
        is_stale = stale is not None
        stale = None
        candidates = model.candidates() if case["kind"] == "customize" else TAP_IDS
        request = {"id": f"r{step:04d}", "kind": case["kind"], "frame": f"frames/{step}.png", "candidates": candidates, "fallback": "wait",
                   "created_at": clock["now"], "context": {"session_key": case["session"], "step": step}}
        with mock.patch.object(visit_screens, "read_visit", lambda *args, reading=reading: reading):
            answer = decider.answer(request)
        with open(mailbox / "decisions.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"request": request, "response": {"id": request["id"], **answer}}, ensure_ascii=False) + "\n")
        choice = answer["choice"]
        log.append(f"{step}:{reading.get('screen')}->{choice}{'(stale)' if is_stale else ''}")
        if choice in ("done", "stop"):
            end = choice
            break
        if fault in ("crash_unlogged", "crash_before_tap") and not restarted and not is_stale:
            trial = copy.deepcopy(model)
            trial.act(answer)
            if len(trial.payments) > len(model.payments):
                # 第一次付款：Agent 在点击之后（crash_unlogged）或之前（crash_before_tap）崩溃，没有回执；决策者重建
                if fault == "crash_unlogged":
                    model.act(answer)
                decider = make()
                restarted = True
                clock["now"] += 2
                continue
        if is_stale:
            dispatched, why = False, "changed"
        else:
            before = json.dumps(model.reading_state() if hasattr(model, "reading_state") else None)
            dispatched = model.act(answer)
            why = "" if dispatched else ("no input" if choice in ("wait",) else "guard")
        receipt = {"id": request["id"], "choice": choice, "dispatched": dispatched, "why": why}
        (mailbox / "receipts" / f"{request['id']}.json").write_text(json.dumps(receipt), encoding="utf-8")
        if fault == "duplicate_frames" and dispatched:
            stale = reading
        if fault == "restart" and not restarted and decider.visit is not None and decider.visit.pay and dispatched and answer.get("op"):
            decider = make()
            restarted = True
        clock["now"] += 2
    visit = decider.visit
    ops = {key: value.get("status") for key, value in (visit.ops or {}).items()} if visit else {}
    pending = visit.pay["op"] if visit and visit.pay else None
    if pending:
        ops[pending] = "unresolved"
    payments = [tuple(item) for item in model.payments]
    shutil.rmtree(mailbox, ignore_errors=True)
    return {"ops": ops, "payments": payments, "p": model.p, "end": end or "cap", "steps": step + 1, "log": log[-40:]}


def RuleDeciderFor(mailbox, clock):
    decider = rule_decider.RuleDecider(mailbox, ocr=None, read_image=lambda path: None, clock=lambda: clock["now"])
    decider.ghl_wait = 20
    return decider


def compare(case, fault, got):
    want = oracle(case, fault)
    problems = []
    plan_ops = {op["id"] for op in (case.get("plan") or {}).get("ops") or []}
    for op_id in sorted(plan_ops):
        expected = want["ops"].get(op_id, "skipped")
        actual = got["ops"].get(op_id, "todo")
        if expected != actual:
            problems.append(f"{op_id}: expected {expected}, got {actual}")
    if [tuple(x) for x in want["payments"]] != got["payments"]:
        problems.append(f"payments: expected {want['payments']}, got {got['payments']}")
    if want["p"] != got["p"]:
        problems.append(f"P: expected {want['p']}, got {got['p']}")
    if want["end"] != got["end"]:
        problems.append(f"end: expected {want['end']}, got {got['end']}")
    paid = Counter(item[:2] for item in got["payments"] if item[0] != "refresh")
    doubles = [key for key, count in paid.items() if count > 1 and sum(1 for item in want["payments"] if tuple(item)[:2] == key) < count]
    if doubles:
        problems.append(f"double payments: {doubles}")
    return want, problems


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "debug" / "research" / "produce" / "visit_model")
    parser.add_argument("--only", default=None, help="只跑这个 session 的案例")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="visit-model-", dir=args.output))
    cases = [json.loads(line) for line in args.cases.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows, tally = [], Counter()
    for case in cases:
        if case.get("error") or not case.get("state") or (args.only and case["session"] != args.only):
            tally["no case"] += 1
            continue
        for fault in case_faults(case):
            got = run_case(case, fault, work)
            want, problems = compare(case, fault, got)
            exercised = sum(1 for status in want["ops"].values() if status == "done")
            rows.append({"session": case["session"], "kind": case["kind"], "fault": fault, "ok": not problems, "problems": problems,
                         "exercised": exercised, "expected": want, "got": got})
            tally["cases"] += 1
            tally["ok" if not problems else "failed"] += 1
            tally[f"{case['kind']}:{fault}:{'ok' if not problems else 'failed'}"] += 1
    shutil.rmtree(work, ignore_errors=True)
    with open(args.output / "results.jsonl", "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"cases {tally['cases']}, ok {tally['ok']}, failed {tally['failed']} (sessions without a case {tally['no case']})")
    for key in sorted(k for k in tally if k.count(":") == 2):
        print(f"  {key}: {tally[key]}")
    for row in [r for r in rows if not r["ok"]][:30]:
        print(f"FAIL {row['session']} {row['fault']}: {'; '.join(row['problems'])[:300]}")


if __name__ == "__main__":
    main()
