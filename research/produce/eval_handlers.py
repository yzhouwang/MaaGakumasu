"""Agent 的四个访问处理在 MaaFramework 中、由不问模型的决策者作答时的检验（GHL 的 docs/maagakumasu/NO_LLM.md §8 b2、§11）。

信箱回放（b1）只检验决策者进程；本脚本让生产代码的处理本身运行：MaaFramework 在本进程中载入资源，注册 Agent 的
ProduceConsultExternal、ProduceCustomizeExternal、ProduceDeckEditExternal、ProduceKeepDrinkAuto，控制器（FrameController）
按顺序给出一次存档访问的画面（每个输入、每个等待的答复之后换下一帧）并记下输入；真实的决策者进程（tools/decider/opus_decider.py --no-llm，
PATH 上没有 claude）作答；GHL 的计划与答复由本脚本按存档写入信箱（替身：计划取自 GHL 的 fixtures/no-llm/visits.jsonl，
饮料保留与卡牌编辑的答复取自 GHL 的 scripts/maa/no-llm-drink-answers.ts、no-llm-deck-edit-answers.ts 对同一帧的作答）。

存档的帧跟随当时 Claude 的点击，规则决策者的点击之后的画面不一定是它的点击造成的，所以这里只检验机制，不检验买了什么：
1. 没有模型作答：答复的 source 都是 rule；决策者日志中没有模型调用；
2. 没有原有逻辑接手：consumed 的 source 只有 decider（守卫拒绝、画面已变时为 guard、changed），没有 invalid、timeout；
3. 每个输入都有回执：控制器收到的每个点击、滑动，都对应一个已发出的回执（同一请求、同一位置）；停止之后没有输入；
4. 以完成（决策者答 done，处理返回）或停止（stopped.json、停止闩、任务停止）结束，步数在预算之内。

用法（仓库根目录，python 需安装 maafw，例如 beta 的内置 Python）：
    python research/produce/eval_handlers.py --ghl <GHL 工作树> --capture-root <采集仓库>/debug/decider \\
        --drink-answers <drink-answers.jsonl> --deck-answers <deck-answers.jsonl> --output debug/research/produce/handlers
"""

import os
import sys
import json
import time
import shutil
import argparse
import threading
import subprocess
from pathlib import Path
from collections import defaultdict

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]

KINDS = ["consult", "customize", "drink_keep", "deck_edit"]
# 每种访问：入口节点与覆盖（只运行这一个处理：识别直接命中，没有后继）
ENTRIES = {
    "consult": ("ProduceConsultExternal", {"ProduceConsultExternal": {"next": []}}),
    "customize": ("ProduceCustomizeExternal", {"ProduceCustomizeExternal": {"recognition": "DirectHit", "next": []}}),
    "deck_edit": ("ProduceDeckEditExternal", {"ProduceDeckEditExternal": {"recognition": "DirectHit", "next": []}}),
    "drink_keep": ("ProduceKeepDrinkFlag", {"ProduceKeepDrinkFlag": {"recognition": "DirectHit", "next": []}}),
    # 主循环的入口：只保留相谈的两个后继（严格模式的节点与原有的商店标志），检验相谈画面走规则决策者而不是商店节点
    # （GHL 的 docs/maagakumasu/NO_LLM.md §15）；访问结束之后入口找不到后继，任务在超时后结束
    "consult_entry": ("ProduceEntry", {"ProduceEntry": {"next": ["[JumpBack]ProduceConsultExternalStrict", "[JumpBack]ProduceShoppingFlag"], "timeout": 5000}}),
}
CASES = [
    ("consult", "mailbox-20261118-035247", "consult-20261118-024451"),
    ("consult", "mailbox-20261120-043854", "consult-20261119-222538"),
    ("consult", "mailbox-20261119-163549", "consult-20261119-125616"),
    ("customize", "mailbox-20261119-124149", "customize-20261118-112242"),
    ("customize", "mailbox-20261120-043854", "customize-20261119-222901"),
    ("customize", "mailbox-20261118-035247", "customize-20261118-024921"),
    ("deck_edit", "mailbox-20261118-023058", None),
    ("deck_edit", "mailbox-20261119-124149", None),
]
DRINK_CASES = 3
NO_CLAUDE_PATH = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if not p.rstrip("/").endswith(".local/bin"))


def jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def controller_class():
    from maa.controller import CustomController

    class FrameController(CustomController):
        """按顺序给出存档的帧：每个点击或滑动之后换下一帧（最后一帧之后停在最后一帧），记下每个输入与当时的帧。"""

        def __init__(self, frames, mailbox):
            super().__init__()
            self.frames, self.index, self.inputs, self.lock = frames, 0, [], threading.Lock()
            self.mailbox, self.seen = mailbox, None

        @property
        def current(self):
            return self.frames[self.index][0]

        def _newest(self):
            names = sorted(p.name for p in (self.mailbox / "responses").glob("*.json"))
            return names[-1] if names else None

        def _input(self, record):
            with self.lock:
                self.inputs.append(dict(record, frame=self.current, at=time.time()))
                self.index = min(self.index + 1, len(self.frames) - 1)
                self.seen = self._newest()
            return True

        def connect(self):
            return True

        def request_uuid(self):
            return "no-llm-handlers"

        def screencap(self):
            # 存档中每个请求一帧：等待（wait）的答复之后画面也换到下一帧（存档里下一帧是时间过去之后的画面）；
            # 点击、滑动在输入时换帧。每个答复只换一次。
            with self.lock:
                newest = self._newest()
                if newest and newest != self.seen:
                    self.seen = newest
                    try:
                        choice = json.loads((self.mailbox / "responses" / newest).read_text(encoding="utf-8")).get("choice")
                    except (OSError, ValueError):
                        choice = None
                    if choice == "wait":
                        self.index = min(self.index + 1, len(self.frames) - 1)
                return self.frames[self.index][1]

        def click(self, x, y):
            return self._input({"input": "click", "point": [x, y]})

        def swipe(self, x1, y1, x2, y2, duration):
            return self._input({"input": "swipe", "point": [x1, y1], "to": [x2, y2]})

        def touch_down(self, contact, x, y, pressure):
            # MaaFramework 的点击、滑动可经触摸实现：按下记起点，抬起时算一个输入（起点为其位置）
            self.touch = {"point": [x, y], "to": [x, y]}
            return True

        def touch_move(self, contact, x, y, pressure):
            if getattr(self, "touch", None):
                self.touch["to"] = [x, y]
            return True

        def touch_up(self, contact):
            touch, self.touch = getattr(self, "touch", None) or {}, None
            moved = touch.get("point") != touch.get("to")
            return self._input({"input": "swipe" if moved else "click", "point": touch.get("point"), "to": touch.get("to"), "touch": True})

        def _refuse(self, name, *args):
            self.inputs.append({"input": name, "args": list(args), "frame": self.current, "at": time.time(), "refused": True})
            return False

        def click_key(self, keycode):
            return self._refuse("click_key", keycode)

        def input_text(self, text):
            return self._refuse("input_text", text)

        def start_app(self, intent):
            return self._refuse("start_app", intent)

        def stop_app(self, intent):
            return self._refuse("stop_app", intent)

        def key_down(self, keycode):
            return self._refuse("key_down", keycode)

        def key_up(self, keycode):
            return self._refuse("key_up", keycode)

    return FrameController


class FakeGhl(threading.Thread):
    """GHL 的替身：访问的第一个请求时写计划；饮料保留与卡牌编辑的每个请求，按其画面（控制器当时给出的存档帧）写答复。"""

    def __init__(self, mailbox, controller, plan, answers, task):
        super().__init__(daemon=True)
        self.mailbox, self.controller, self.plan, self.answers, self.task = mailbox, controller, plan, answers, task
        self.seen, self.sessions, self.done = set(), set(), threading.Event()

    def run(self):
        ghl = self.mailbox / "ghl"
        ghl.mkdir(exist_ok=True)
        while not self.done.is_set():
            for path in sorted((self.mailbox / "requests").glob("*.json")):
                if path.name in self.seen:
                    continue
                try:
                    request = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    continue
                self.seen.add(path.name)
                frame = self.controller.current
                key = (request.get("context") or {}).get("session_key")
                if self.plan is not None and key and key not in self.sessions:
                    self.sessions.add(key)
                    row = dict(self.plan, session_key=key, id=request["id"], kind=request["kind"], text="", steps=[])
                    with open(ghl / "plans.jsonl", "a", encoding="utf-8") as handle:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                if self.answers is not None and frame in self.answers:
                    row = dict(self.answers[frame], id=request["id"], task=self.task, frame=frame)
                    with open(ghl / "answers.jsonl", "a", encoding="utf-8") as handle:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            time.sleep(0.1)


def run_case(case, args, resource, FrameController, out_dir):
    from maa.tasker import Tasker
    from produce import decider as decider_module
    from produce.decider import ExternalDecider, STOP
    from produce.analysis import normalized_image
    from utils.image_io import read_image

    name = case["name"]
    work = out_dir / name
    shutil.rmtree(work, ignore_errors=True)
    mailbox = work / "mailbox"
    for sub in ("requests", "responses", "consumed", "receipts", "frames", "ghl"):
        (mailbox / sub).mkdir(parents=True)
    config = work / "decider.json"
    config.write_text(json.dumps({"enabled": True, "kinds": KINDS, "timeout_s": 120, "mailbox": str(mailbox)}), encoding="utf-8")
    decider_module.CONFIG_PATH = config
    ExternalDecider._cached, ExternalDecider._cached_mtime = None, None
    STOP.update(latched=False, reason=None)

    frames = [(frame_id, normalized_image(read_image(args.capture_root / case["mailbox"] / "frames" / f"{frame_id}.png"))) for frame_id in case["frames"]]
    controller = FrameController(frames, mailbox)
    if not controller.post_connection().wait().succeeded:
        raise RuntimeError("frame controller did not connect")
    tasker = Tasker()
    if not tasker.bind(resource, controller):
        raise RuntimeError("tasker bind failed")

    log = open(work / "decider.log", "w", encoding="utf-8")
    env = dict(os.environ, PATH=NO_CLAUDE_PATH)
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "decider" / "opus_decider.py"), "--mailbox", str(mailbox), "--no-llm"],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 60
    while not (mailbox / "mode.json").exists() and time.time() < deadline:
        time.sleep(0.2)
    ghl = FakeGhl(mailbox, controller, case.get("plan"), case.get("answers"), case.get("task"))
    ghl.start()
    entry, override = ENTRIES[case.get("entry") or case["kind"]]
    started = time.time()
    job = tasker.post_task(entry, override)
    while not job.done and time.time() - started < args.case_timeout:
        time.sleep(0.5)
    elapsed = time.time() - started
    status = "succeeded" if job.succeeded else "failed" if job.failed else "running"
    if status == "running":
        tasker.post_stop().wait()
    ghl.done.set()
    time.sleep(1.0)
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
    log.close()
    return judge(case, mailbox, work, controller.inputs, status, elapsed, dict(STOP))


def judge(case, mailbox, work, inputs, status, elapsed, stop):
    responses = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (mailbox / "responses").glob("*.json")}
    consumed = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (mailbox / "consumed").glob("*.json")}
    receipts = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (mailbox / "receipts").glob("*.json")}
    requests = sorted(p.stem for p in (mailbox / "requests").glob("*.json"))
    # 输出目录的路径（例如 /private/tmp/claude-501/...）不算提到 claude：去掉工作目录再查
    log = (work / "decider.log").read_text(encoding="utf-8", errors="replace").replace(str(work), "<work>").replace(str(mailbox), "<mailbox>")
    problems = []
    sources = defaultdict(int)
    for rid in requests:
        sources[(responses.get(rid) or {}).get("source", "none")] += 1
    if set(sources) - {"rule"}:
        problems.append(f"answers not by the rule decider: {dict(sources)}")
    model_lines = [line for line in log.splitlines() if "claude" in line.lower() or "call_model" in line or "模型调用" in line]
    if model_lines:
        problems.append(f"model call attempts in the decider log: {model_lines[:3]}")
    consumed_sources = defaultdict(int)
    for row in consumed.values():
        consumed_sources[row.get("source")] += 1
    # guard、changed：守卫拒绝或画面已变，什么也没做（不是原有逻辑接手）
    if set(consumed_sources) - {"decider", "stopped", "guard", "changed"}:
        problems.append(f"consumed by the old logic: {dict(consumed_sources)}")
    # 每个输入对应一个已发出的回执（按时间顺序一一对应）
    sent = sorted((r for r in receipts.values() if r.get("dispatched") is True), key=lambda r: r.get("at") or 0)
    moves = [i for i in inputs if i["input"] in ("click", "swipe") and not i.get("refused")]
    refused = [i for i in inputs if i.get("refused")]
    if refused:
        problems.append(f"inputs outside click and swipe: {refused}")
    if len(sent) != len(moves):
        problems.append(f"{len(moves)} inputs but {len(sent)} dispatched receipts")
    else:
        for move, receipt in zip(moves, sent):
            point = receipt.get("point")
            if point and list(point) != list(move.get("point") or []):
                problems.append(f"input at {move.get('point')} but its receipt says {point} ({receipt.get('id')})")
                break
    stopped = (mailbox / "stopped.json").exists()
    last = (responses.get(requests[-1]) or {}) if requests else {}
    if stopped:
        stop_at = json.loads((mailbox / "stopped.json").read_text(encoding="utf-8")).get("at")
        late = [i for i in moves if stop_at and i["at"] > _epoch(stop_at)]
        if late:
            problems.append(f"{len(late)} inputs after the stop")
        if not stop.get("latched"):
            problems.append("stopped.json without the stop latch")
        end = "stop"
    elif last.get("choice") == "done" and (status == "succeeded" or case.get("entry")):
        end = "done"
    elif case["kind"] == "customize" and status == "succeeded" and last.get("choice") in ("finish", "dialog_confirm"):
        # 特别指导由处理本身离开：按「終了」（有剩余 P 时再按确认框的「終了する」）之后画面离开特别指导，处理返回
        end = "done"
    else:
        end = f"neither done nor stop (task {status}, last answer {last.get('choice')})"
        problems.append(end)
    if case.get("entry") and not requests:
        problems.append("the main loop's entry did not reach the rule decider's 相談 handler")
    budget = {"consult": 200, "customize": 120, "drink_keep": 40, "deck_edit": 60}[case["kind"]]
    if len(requests) > budget:
        problems.append(f"{len(requests)} requests over the budget {budget}")
    return {
        "case": case["name"], "kind": case["kind"], "frames": len(case["frames"]), "requests": len(requests), "inputs": len(moves),
        "end": end, "stop_reason": stop.get("reason") if stopped else None, "sources": dict(sources), "consumed": dict(consumed_sources),
        "status": status, "seconds": round(elapsed, 1), "ok": not problems, "problems": problems,
        "answers": [f"{(responses.get(r) or {}).get('choice')}: {str((responses.get(r) or {}).get('reason'))[:80]}" for r in requests][-6:],
    }


def _epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return time.mktime(time.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def build_cases(args):
    manifest = jsonl(args.ghl / "fixtures" / "no-llm" / "manifest.jsonl")
    visits = {(row["mailbox"], row["session"]): row for row in jsonl(args.ghl / "fixtures" / "no-llm" / "visits.jsonl")}
    by_session = defaultdict(list)
    for row in manifest:
        by_session[(row["mailbox"], row["session"])].append(row)
    requests = {}

    def after(mailbox, last):
        """访问之后的第一帧（存档中下一个有画面的请求）：画面已离开访问。"""
        if mailbox not in requests:
            requests[mailbox] = sorted(p.stem for p in (args.capture_root / mailbox / "requests").glob("*.json"))
        later = [rid for rid in requests[mailbox] if rid > last and (args.capture_root / mailbox / "frames" / f"{rid}.png").exists()]
        return later[0] if later else None

    drink_answers = {row["id"]: row["answer"] for row in jsonl(args.drink_answers) if "answer" in row}
    deck_answers = {row["id"]: row["answer"] for row in jsonl(args.deck_answers) if "answer" in row}
    cases = []
    for kind, mailbox, session in CASES:
        if kind == "deck_edit":
            rows = [r for r in manifest if r["mailbox"] == mailbox and r["kind"] == "deck_edit"]
            frames = [r["id"] for r in rows]
            name = f"deck_edit-{'paid' if '023058' in mailbox else 'free'}"
            cases.append({"name": name, "kind": kind, "mailbox": mailbox, "frames": frames + [after(mailbox, frames[-1])], "answers": deck_answers,
                          "task": "ghl/deck-edit"})
            continue
        rows = by_session[(mailbox, session)]
        frames = [r["id"] for r in sorted(rows, key=lambda r: r["step"])]
        plan = visits[(mailbox, session)]["plan"]
        cases.append({"name": f"{kind}-{session}", "kind": kind, "mailbox": mailbox, "frames": frames + [after(mailbox, frames[-1])], "plan": plan})
    # 主循环入口上的相谈：从访问的第一帧相谈主画面（人工标注）开始
    rows = sorted(by_session[("mailbox-20261118-035247", "consult-20261118-024451")], key=lambda r: r["step"])
    start = next(k for k, r in enumerate(rows) if (r.get("label") or {}).get("class") == "main")
    frames = [r["id"] for r in rows[start:]]
    cases.append({"name": "consult_entry-consult-20261118-024451", "kind": "consult", "entry": "consult_entry", "mailbox": "mailbox-20261118-035247",
                  "frames": frames + [after("mailbox-20261118-035247", frames[-1])], "plan": visits[("mailbox-20261118-035247", "consult-20261118-024451")]["plan"]})
    # 饮料保留：三个不同信箱中帧数最少的访问
    taken = set()
    sessions = sorted(((k, v) for k, v in by_session.items() if v[0]["kind"] == "drink_keep"), key=lambda kv: len(kv[1]))
    for (mailbox, session), rows in sessions:
        if mailbox in taken or len(taken) >= DRINK_CASES or not all(r["id"] in drink_answers for r in rows):
            continue
        taken.add(mailbox)
        frames = [r["id"] for r in sorted(rows, key=lambda r: r["step"])]
        cases.append({"name": f"drink_keep-{session}", "kind": "drink_keep", "mailbox": mailbox, "frames": frames + [after(mailbox, frames[-1])],
                      "answers": drink_answers, "task": "ghl/drink-keep"})
    for case in cases:
        case["frames"] = [f for f in case["frames"] if f]
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ghl", type=Path, required=True)
    parser.add_argument("--capture-root", type=Path, required=True)
    parser.add_argument("--drink-answers", type=Path, required=True)
    parser.add_argument("--deck-answers", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "debug" / "research" / "produce" / "handlers")
    parser.add_argument("--only", default=None, help="只跑名字含此串的案例")
    parser.add_argument("--case-timeout", type=int, default=900)
    args = parser.parse_args()
    if shutil.which("claude", path=NO_CLAUDE_PATH):
        raise SystemExit("claude is still on the PATH given to the decider")
    args.output.mkdir(parents=True, exist_ok=True)

    from maa.define import LoggingLevelEnum
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.toolkit import Toolkit

    # Agent 的模块经 maa.agent.agent_server 的装饰器注册；导入真模块会把库切到 AgentServer（不能再建 Resource）。
    # 这里换成只返回原类的装饰器，处理由下面的 register_custom_action 注册到本进程的资源上。
    import types

    stub = types.ModuleType("maa.agent.agent_server")
    stub.AgentServer = types.SimpleNamespace(custom_action=lambda name: (lambda cls: cls), custom_recognition=lambda name: (lambda cls: cls))
    sys.modules["maa.agent.agent_server"] = stub
    import custom.action.produce as produce_actions
    from produce.options import ProduceKeepDrinkAuto

    Toolkit.init_option(str(args.output / "maa"))
    Tasker.set_stdout_level(LoggingLevelEnum.Error)
    resource = Resource()
    if not resource.post_bundle(ROOT / "assets" / "resource" / "base").wait().succeeded:
        raise RuntimeError("resource did not load")
    if not resource.register_custom_recognition("ProduceConsultStrictReady", produce_actions.ProduceConsultStrictReady()):
        raise RuntimeError("cannot register ProduceConsultStrictReady")
    for name, instance in (
        ("ProduceConsultExternal", produce_actions.ProduceConsultExternal()),
        ("ProduceCustomizeExternal", produce_actions.ProduceCustomizeExternal()),
        ("ProduceDeckEditExternal", produce_actions.ProduceDeckEditExternal()),
        ("ProduceKeepDrinkAuto", ProduceKeepDrinkAuto()),
    ):
        if not resource.register_custom_action(name, instance):
            raise RuntimeError(f"cannot register {name}")
    FrameController = controller_class()
    results = []
    for case in build_cases(args):
        if args.only and args.only not in case["name"]:
            continue
        result = run_case(case, args, resource, FrameController, args.output)
        results.append(result)
        print(f"{'ok' if result['ok'] else 'FAIL':4} {result['case']}: {result['requests']} requests, {result['inputs']} inputs, end {result['end']}"
              f"{' (' + str(result['stop_reason'])[:80] + ')' if result['stop_reason'] else ''}, {result['seconds']} s", flush=True)
        for problem in result["problems"]:
            print(f"       {problem}", flush=True)
    with open(args.output / "results.json", "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=1)
    failed = [r for r in results if not r["ok"]]
    print(f"cases {len(results)}, failed {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
