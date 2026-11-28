"""规则决策者按 GHL 的访问计划执行相谈的强化、删除与刷新（L2）和特别指导（L3）（GHL 的 docs/maagakumasu/NO_LLM.md §5、§11）。

计划（ghl/plans.jsonl，ghl-maa-plan-v13）的 ops 是数据：每个操作的 id、种类、卡牌与哪一张（copies：single、equivalent、unknown）、
价格、keep（操作之后须留下的 P）、spendMin（操作之前可花的 P，即画面 P 减 keep，须至少这么多）、after（须先完成的操作）。
计划在访问的第一个答复时固定（只认该访问第一个会话的计划），之后的计划不再接手。

找卡：点一格（只选中、不花钱），读详情面板上的卡名，名字对才继续；每格的图案指纹记下读到的名字，滚动后据此跳过读过的格；
看完画面上的格再向下滚动，每个操作至多 MAX_PROBES 次点选与 MAX_SCROLLS 次滚动，找不到就取消、跳过该操作。指纹表在整次访问中保留
（同一图案对应的卡名不因操作而变），每个操作的点选与滚动次数另计。
付款（确认框的确认、実行する、リフレッシュ）：记下付款前的基线，只发出一次；发出之后只观察，直到出现可归因于这次付款的证据
（P 正好减少价格，且提示条点名这张卡或按钮显示交換済，或刷新次数减一）；PAY_FRAMES 帧仍无证据即停止，不再有别的付款。
"""

import json
import hashlib
import unicodedata

import visit_screens
from visit_screens import LABEL_ROI, DETAIL_NAME_ROIS, TOAST_ROI, same_tile
from ghl_readings import P_COUNTER_ROI, CUSTOMIZE_COST_ROI

MAX_PROBES, MAX_SCROLLS = 40, 12
PAY_FRAMES = 10
P_RECHECKS = 3
# 列表的滚动：从格子区中部起手，向上拖约两行
SCROLL = {"list": ((360, 1000), (360, 700)), "customize": ((360, 930), (360, 690))}
DIALOG_TITLE_ROI = [0, 240, 720, 150]
P_LINE_ROI = [80, 990, 560, 60]


def norm(text):
    return unicodedata.normalize("NFKC", text or "").replace(" ", "").strip()


def base(name):
    # 卡名按 OCR 比较：「タ」常被读成形近的「夕」，「値」读成「值」（选项名已这样处理；审查，GHL 的 NO_LLM.md §24）
    return norm(name).replace("夕", "タ").replace("值", "値").rstrip("+")


def tap(box, reason, expect=None, checks=None, point=None):
    x, y = point or visit_screens.box_center(box)
    answer = {"choice": "tap", "x": int(x), "y": int(y), "reason": reason}
    if expect:
        answer["expect"] = expect
    if checks:
        answer["checks"] = checks
    return answer


def wait(reason):
    return {"choice": "wait", "reason": reason}


def stop(reason):
    return {"choice": "stop", "reason": reason}


# ---------------------------------------------------------------- 计划


def pin_plan(decider, visit, request):
    """
    访问的计划：已固定的直接返回；否则按访问第一个会话的 session_key 从 ghl/plans.jsonl 取（v13 的 ops）。返回 dict（ops 可空），
    "wait"（还在等 GHL），或 None（GHL 不作计划或超时：按 L0 安全离开）。
    """
    if visit.plan is not None:
        return visit.plan if visit.plan.get("ops") is not None else None
    plans = {}
    try:
        text = (decider.mailbox / "ghl" / "plans.jsonl").read_bytes().decode("utf-8", errors="replace")
        for line in text.split("\n")[:-1]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("session_key"):
                plans.setdefault(row["session_key"], row)
    except OSError:
        pass
    plan = plans.get(visit.key)
    if plan is None:
        if decider.clock() - (visit.started or decider.clock()) < decider.ghl_wait:
            return "wait"
        visit.plan = {"ops": None, "why": "no GHL plan in time"}
        return None
    if plan.get("skip") or not isinstance(plan.get("ops"), list):
        visit.plan = {"ops": None, "why": plan.get("skip") or f"plan {plan.get('version')} has no ops"}
        return None
    digest = hashlib.sha256(json.dumps(plan.get("ops"), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    visit.plan = {"id": plan.get("id"), "version": plan.get("version"), "hash": digest, "ops": plan["ops"], "p": plan.get("p")}
    visit.ops = {op["id"]: {"status": "todo"} for op in plan["ops"]}
    return visit.plan


def next_op(visit):
    """下一个要做的操作：按计划顺序第一个 todo 的；其前置被跳过的操作也跳过。"""
    for op in visit.plan["ops"]:
        state = visit.ops.get(op["id"], {})
        if state.get("status") != "todo":
            continue
        blocked = [dep for dep in op.get("after") or [] if visit.ops.get(dep, {}).get("status") != "done"]
        if blocked:
            visit.ops[op["id"]] = {"status": "skipped", "why": f"its prerequisite {blocked[0]} was not done"}
            continue
        return op
    return None


def skip(visit, op, why):
    visit.ops[op["id"]] = {"status": "skipped", "why": why}
    visit.stage = None
    return None


def spendable_ok(op, p, price):
    """付款算法（NO_LLM.md §11 #9）：操作之前 P − keep ≥ spendMin，操作之后 P − price ≥ keep。"""
    keep = op.get("keep") or 0
    if op.get("spendMin") is not None and p - keep < op["spendMin"]:
        return False, f"P {p} − keep {keep} < {op['spendMin']}"
    if p - price < keep:
        return False, f"P {p} − {price} < keep {keep}"
    return True, ""


# ---------------------------------------------------------------- 找卡


def probe(visit, reading, target, grid, list_checks, upgraded=None):
    """
    在列表上找 target：先把上一次点的格与这次读到的名字记进指纹表（同一图案可对应同名的不同强化状态，记下全部名字）；选中的就是
    target 则返回 "found"。否则在画面上选下一格：先点图案读到过与 target 同名的格，再点图案没读到过名字的格；图案读到的名字全是
    别的卡的格跳过，本画面（这次滚动之后）点过的位置不再点。都没有则滚动（位置记录清空）；用完次数返回 "absent"。
    返回 ("found" | "absent" | 答复)。
    """
    g = visit.grid or {"tiles": [], "probes": 0, "scrolls": 0, "last": None, "view": [], "op": None}
    visit.grid = g
    cells = reading.get("cells") or []
    if g.get("op") != target:
        # 新的操作：点选与滚动的次数、本画面点过的位置重新计；指纹表保留；先向下找，到底后向上
        g.update(probes=0, scrolls=0, last=None, view=[], op=target, direction="down", turned=False, seen=None, scrolled=False, exhausted=False)
    prints = [cell[3] for cell in cells if cell[3]]
    if g.get("scrolled") and g.get("seen") is not None:
        # 刚滚动过：画面上的格与滚动前完全相同，说明已到这一头，换个方向（只换一次）
        same = len(prints) == len(g["seen"]) and all(same_tile(a, b) for a, b in zip(prints, g["seen"]))
        if same and not g.get("turned"):
            g["direction"], g["turned"] = ("up" if g.get("direction") == "down" else "down"), True
        elif same:
            g["exhausted"] = True
    g["scrolled"] = False
    g["seen"] = prints
    selected = reading.get("selected") if grid == "list" else reading.get("card")
    if g["last"] is not None and selected:
        entry = next((tile for tile in g["tiles"] if same_tile(tile[0], g["last"]["print"])), None)
        if entry is None:
            g["tiles"].append([g["last"]["print"], [selected]])
        elif selected not in entry[1]:
            entry[1].append(selected)
        g["last"] = None
    if selected and base(selected) == base(target) and (upgraded is None or selected.endswith("+") == upgraded):
        return "found"
    names = lambda tile: next((entry[1] for entry in g["tiles"] if same_tile(entry[0], tile)), [])
    fresh = [cell for cell in cells if cell[3] and [cell[0], cell[1]] not in g["view"]]
    likely = [cell for cell in fresh if any(base(name) == base(target) for name in names(cell[3]))]
    unread = [cell for cell in fresh if not names(cell[3])]
    if g["probes"] >= MAX_PROBES:
        return "absent"
    choice = (likely or unread or [None])[0]
    if choice is not None:
        g["probes"] += 1
        g["last"] = {"print": choice[3]}
        g["view"].append([choice[0], choice[1]])
        return tap(None, f"select a card in the grid (row {choice[0] + 1}, column {choice[1] + 1}) to read its name", checks=list_checks, point=choice[2])
    if g["scrolls"] >= MAX_SCROLLS or g.get("exhausted"):
        return "absent"
    g["scrolls"] += 1
    g["view"] = []
    g["scrolled"] = True
    begin, end = SCROLL[grid]
    direction = g.get("direction", "down")
    return {"choice": f"scroll_{direction}", "reason": f"every card on screen read: scroll the grid {direction}", "checks": list_checks, "_scroll": [begin, end]}


# ---------------------------------------------------------------- 付款


def start_payment(visit, op, kind, baseline):
    visit.pay = {"op": op["id"], "kind": kind, "baseline": baseline, "frames": 0, "dispatched": None}


def settle(decider, visit, reading):
    """
    付款发出之后的观察：可归因的证据出现即记为完成；没有发出（回执）就撤销付款状态；证据迟迟不来则停止。返回答复或 None（已结算）。
    """
    pay = visit.pay
    if pay.get("dispatched") is False:
        visit.pay = None
        visit.stage = pay.get("stage_back")
        return None
    pay["frames"] += 1
    base_line = pay["baseline"]
    screen = reading.get("screen")
    p = reading.get("p")
    op = next(o for o in visit.plan["ops"] if o["id"] == pay["op"])
    resolved = False
    if pay["kind"] in ("service", "customize"):
        # 付款之后的提示条点名别的卡或别的服务：画面与计划不符，停止（计划 §5.3 第 2、4 条；存档中同一服务确认之后的 32 个提示条
        # 都点名所确认的卡）。「交換」「獲得」的提示条不是这里的付款，不作证据也不算矛盾。
        verb, name = visit_screens.toast_fields(reading.get("toast") or "")
        want = base_line["verb"] if pay["kind"] == "service" else "カスタマイズ"
        if verb in ("強化", "削除", "カスタマイズ") and (verb != want or base(name) != base(base_line["card"])):
            return stop(f"payment {op['id']}: the game says 「{reading.get('toast')}」 after the {want} of {base_line['card']} was confirmed: "
                        f"the screen contradicts the plan, stopped for a person")
    if pay["kind"] == "service":
        toast = reading.get("toast") or ""
        verb, name = visit_screens.toast_fields(toast)
        named = name is not None and base(name) == base(base_line["card"]) and verb == base_line["verb"]
        button = reading.get(base_line["button"]) if screen == "main" else None
        resolved = p == base_line["p"] - base_line["price"] and (named or bool(button and button.get("used")))
    elif pay["kind"] == "customize":
        toast = reading.get("toast") or ""
        verb, name = visit_screens.toast_fields(toast)
        named = name is not None and base(name) == base(base_line["card"]) and verb == "カスタマイズ"
        resolved = p == base_line["p"] - base_line["price"] and (named or screen == "preview")
    elif pay["kind"] == "refresh":
        count = reading.get("refreshes")
        services_open = all((reading.get(key) or {}).get("used") is False for key in ("upgrade", "remove"))
        resolved = screen == "main" and count is not None and count == base_line["refreshes"] - 1 and services_open
    if resolved:
        visit.ops[op["id"]] = {"status": "done", "p_after": p}
        visit.pknown = p
        visit.pay, visit.stage = None, None
        if pay["kind"] == "customize":
            visit.cards = sorted(set(visit.cards or []) | {base(base_line["card"])})
        return None
    if pay["frames"] >= PAY_FRAMES:
        return stop(f"payment {op['id']} ({pay['kind']}) not confirmed after {pay['frames']} frames: stopped for a person")
    return wait(f"payment {op['id']} sent: waiting for its evidence")


# ---------------------------------------------------------------- 相谈（L2）


def consult_step(decider, visit, reading):
    """相谈画面上按计划的下一步；没有剩余操作时返回 None（由调用方离开）。"""
    screen = reading.get("screen")
    if visit.pay:
        answer = settle(decider, visit, reading)
        if answer is not None:
            return answer
    if screen in ("toast",):
        visit.toast += 1
        if visit.toast > 1:
            visit.toast = 0
            return tap([330, 970, 60, 30], "dismiss the message", "しました")
        return wait("a message is showing")
    if screen in ("notice", "popup", "transition", "story"):
        return wait(f"{screen} during the 相談")
    # 访问开始的 P 与计划的 P（NO_LLM.md §7）：不符时多读几帧；稳定不符时以画面为准
    if screen == "main" and reading.get("p") is not None and visit.pknown is None:
        planned = visit.plan.get("p")
        if planned is not None and reading["p"] != planned and visit.pchecks < P_RECHECKS:
            visit.pchecks += 1
            return wait(f"P reads {reading['p']}, the plan says {planned}: read again")
        visit.pknown = reading["p"]
    while True:
        op = next_op(visit)
        if op is None:
            return None
        answer = consult_op(decider, visit, op, reading)
        if answer is not None:
            return answer


def consult_op(decider, visit, op, reading):
    """一个操作在这一帧上的一步；操作被跳过时返回 None（调用方接着看下一个）。"""
    screen = reading.get("screen")
    kind = op["op"]
    if kind == "refresh":
        if screen != "main":
            return cancel_to_main(reading, "a refresh is due: back to the 相談 screen first")
        count, p = reading.get("refreshes"), reading.get("p")
        if count is None or p is None:
            return wait("the refresh count or P is not read")
        if count < 1 or not reading.get("refresh"):
            return skip(visit, op, "no refresh left")
        ok, why = spendable_ok(op, p, 0)
        if not ok:
            return skip(visit, op, why)
        following = [o for o in visit.plan["ops"] if op["id"] in (o.get("after") or []) and visit.ops[o["id"]]["status"] == "todo"]
        # 刷新之后的服务可行：其余前置操作已完成（刷新本身视为已完成），且可花的 P 够（NO_LLM.md §3、§11 #9）
        feasible = [
            o for o in following
            if all(a == op["id"] or visit.ops.get(a, {}).get("status") == "done" for a in o.get("after") or []) and spendable_ok(o, p, o.get("price") or 0)[0]
        ]
        if not feasible:
            return skip(visit, op, "no service after the refresh is feasible")
        start_payment(visit, op, "refresh", {"refreshes": count})
        visit.pay["stage_back"] = None
        answer = tap(reading["refresh"], f"{op['id']}: refresh (renews 強化 and 削除)", "リフレッシュ", [{"roi": LABEL_ROI, "text": "相談"}])
        answer["op"] = op["id"]
        return answer
    service = "upgrade" if kind == "upgrade" else "remove"
    word = "強化" if kind == "upgrade" else "削除"
    target = op.get("target") or {}
    if kind == "delete" and target.get("copies") == "unknown":
        return skip(visit, op, "copies of this card cannot be told apart: a removal is skipped")
    stage = visit.stage or "open"
    if stage == "open":
        if screen == "list":
            return cancel_to_main(reading, "a list is open before its op: cancel")
        if screen != "main":
            return wait(f"{op['id']}: waiting for the 相談 screen")
        button, p = reading.get(service), reading.get("p")
        if button is None or p is None or not reading.get(f"{service}_box"):
            return wait(f"{op['id']}: the {word} button or P is not read")
        if button.get("used"):
            return skip(visit, op, f"{word} shows 交換済")
        # 不付比计划更多的 P：按钮上读到的价格高于计划就跳过，读不到就等。低于计划可以付（计划按前面的服务都做了定价，前面的被跳过时
        # 服务的价格没有涨上去；之后的 P 仍须 ≥ keep）（NO_LLM.md §5.1、§15）
        price = button.get("price")
        if price is None:
            return wait(f"{op['id']}: the {word} button's price is not read")
        if op.get("price") is not None and price > op["price"]:
            return skip(visit, op, f"{word} asks {price} P, more than the plan's {op['price']}")
        ok, why = spendable_ok(op, p, price)
        if not ok:
            return skip(visit, op, why)
        visit.stage, visit.opened = "list", 0
        visit.price = price
        return tap(reading[f"{service}_box"], f"{op['id']}: open {word} for {op['card']} ({price} P)", word, [{"roi": LABEL_ROI, "text": "相談"}])
    if stage == "list":
        if screen == "main":
            visit.opened = (visit.opened or 0) + 1
            if visit.opened > 2:
                return skip(visit, op, f"{word} did not open")
            visit.stage = "open"
            return None if False else consult_op(decider, visit, op, reading)
        if screen != "list" or reading.get("service") != service:
            return wait(f"{op['id']}: waiting for the {word} list")
        checks = [{"roi": LABEL_ROI, "text": word}, {"roi": [0, 1120, 360, 80], "text": "キャンセル"}]
        upgraded = False if kind == "upgrade" else target.get("upgraded")
        found = probe(visit, reading, op["card"], "list", checks, upgraded)
        if found == "absent":
            skip(visit, op, f"{op['card']} not found in the {word} list")
            return cancel_to_main(reading, f"{op['card']} not found: cancel the list")
        if found != "found":
            return found
        visit.stage = "act"
        return consult_op(decider, visit, op, reading)
    if stage == "act":
        if screen == "service_dialog":
            visit.stage = "dialog"
            return consult_op(decider, visit, op, reading)
        if screen != "list" or base(reading.get("selected")) != base(op["card"]):
            visit.stage = "list"
            return wait(f"{op['id']}: the selection changed")
        if not reading.get("action") or reading.get("action_price") != visit.price:
            return wait(f"{op['id']}: the {word} button's price is not {visit.price}")
        visit.stage = "dialog"
        checks = [{"roi": LABEL_ROI, "text": word}, {"roi": DETAIL_NAME_ROIS["list"], "text": base(op["card"])}]
        return tap(reading["action"], f"{op['id']}: {word} {op['card']} ({visit.price} P)", word, checks)
    if stage == "dialog":
        if screen == "list":
            visit.opened = (visit.opened or 0) + 1
            if visit.opened > 3:
                skip(visit, op, "the confirm dialog did not open")
                return cancel_to_main(reading, "the confirm dialog did not open: cancel")
            visit.stage = "act"
            return consult_op(decider, visit, op, reading)
        if screen != "service_dialog":
            return wait(f"{op['id']}: waiting for the confirm dialog")
        dialog = reading.get("dialog") or {}
        before, after, name = dialog.get("before"), dialog.get("after"), dialog.get("name")
        if None in (before, after, name):
            return wait(f"{op['id']}: the dialog is not fully read")
        problems = []
        if base(name) != base(op["card"]):
            problems.append(f"the dialog names {name}")
        if visit.pknown is not None and before != visit.pknown:
            problems.append(f"P before {before}, expected {visit.pknown}")
        if before - after != visit.price:
            problems.append(f"the dialog charges {before - after}, expected {visit.price}")
        if problems:
            skip(visit, op, "; ".join(problems))
            return tap(reading["cancel"], f"{op['id']}: {'; '.join(problems)}: cancel", "キャンセル") if reading.get("cancel") else stop("cannot cancel a wrong dialog")
        if not reading.get("confirm"):
            # 确认按钮没有读到：不发出付款，等下一帧（没有进展时由 NO_PROGRESS 停止；审查，NO_LLM.md §24）
            return wait(f"{op['id']}: the dialog's {word} button is not read")
        start_payment(visit, op, "service", {"p": before, "price": visit.price, "card": op["card"], "verb": word, "button": service})
        visit.pay["stage_back"] = "dialog"
        checks = [{"roi": DIALOG_TITLE_ROI, "text": f"スキルカード{word}"}, {"roi": P_LINE_ROI, "text": str(before)}]
        answer = tap(reading["confirm"], f"{op['id']}: confirm {word} {op['card']} ({before} → {after} P)", word, checks)
        answer["op"] = op["id"]
        return answer
    return wait(f"{op['id']}: stage {stage}")


def cancel_to_main(reading, why):
    if reading.get("cancel"):
        return tap(reading["cancel"], why, "キャンセル")
    return wait(why + " (キャンセル not read)")


# ---------------------------------------------------------------- 特别指导（L3）


def option_index(options, wanted):
    """
    菜单中与计划选项名对得上的位置：去掉末尾的「+」「-」后完全相同（OCR 常丢掉末尾的符号）；没有时取字符相似度至少 0.85、
    且比次高的高出 0.1 的那个（OCR 读错一两个字）；都没有为 None。不用前缀匹配：「元気+」不能当作「元気分パラメータ追加」。
    """
    import difflib

    clean = lambda text: norm(text).replace("夕", "タ").replace("值", "値").rstrip("+-＋－")
    want = clean(wanted)
    labels = [clean(option.get("label")) for option in options or []]
    exact = [index for index, label in enumerate(labels) if label and label == want]
    if len(exact) == 1:
        return exact[0]
    scores = sorted(((difflib.SequenceMatcher(None, label, want).ratio(), index) for index, label in enumerate(labels) if label), reverse=True)
    if scores and scores[0][0] >= 0.85 and (len(scores) == 1 or scores[0][0] - scores[1][0] >= 0.1):
        return scores[0][1]
    return None


def customize_step(decider, visit, reading, ids, request):
    """特别指导画面上按计划的下一步；没有剩余操作时返回 None（由调用方离开）。"""
    screen = reading.get("screen")
    if visit.pay:
        answer = settle(decider, visit, reading)
        if answer is not None:
            return answer
    if screen == "toast":
        return {"choice": "dismiss", "reason": "dismiss the message", "checks": [{"roi": TOAST_ROI, "text": "しました"}]} if "dismiss" in ids else wait("a message is showing")
    if screen in ("notice", "popup", "transition", "story", "end_dialog", "other_dialog"):
        if screen == "other_dialog" and "dialog_cancel" in ids:
            return {"choice": "dialog_cancel", "reason": "close the dialog"}
        return wait(f"{screen} during 特別指導")
    while True:
        op = next_op(visit)
        if op is None:
            return None
        answer = customize_op(decider, visit, op, reading, ids, request)
        if answer is not None:
            return answer


def customize_op(decider, visit, op, reading, ids, request):
    screen = reading.get("screen")
    target = op.get("target") or {}
    if target.get("copies") == "unknown":
        return skip(visit, op, "copies of this card cannot be told apart: skipped")
    if visit.cards and len(visit.cards) >= 2 and base(op["card"]) not in visit.cards:
        return skip(visit, op, "this visit has customized two cards already")
    stage = visit.stage or "find"
    if stage == "find":
        if screen == "preview":
            if base(reading.get("card")) == base(op["card"]):
                visit.stage = "option"
                return customize_op(decider, visit, op, reading, ids, request)
            return {"choice": "back", "reason": f"{op['id']}: another card is on the preview: back to the list"} if "back" in ids else wait("一覧に戻る not offered")
        if screen not in ("list", "list_selected"):
            return wait(f"{op['id']}: waiting for the card list")
        checks = [{"roi": LABEL_ROI, "text": "特別指導"}]
        found = probe(visit, reading, op["card"], "customize", checks, target.get("upgraded"))
        if found == "absent":
            return skip(visit, op, f"{op['card']} not found in the list")
        if found != "found":
            if found.get("choice") == "tap":
                found = {"choice": "tap_grid", "x": found["x"], "y": found["y"], "reason": found["reason"], "checks": checks}
            return found
        visit.stage = "open"
        return customize_op(decider, visit, op, reading, ids, request)
    if stage == "open":
        if screen == "preview":
            visit.stage = "option"
            return customize_op(decider, visit, op, reading, ids, request)
        if screen != "list_selected" or base(reading.get("card")) != base(op["card"]):
            visit.stage = "find"
            return wait(f"{op['id']}: the selection changed")
        if "customize" not in ids:
            return wait("カスタマイズ is not offered")
        return {"choice": "customize", "reason": f"{op['id']}: open the preview of {op['card']}", "checks": [{"roi": DETAIL_NAME_ROIS["customize"], "text": base(op["card"])}]}
    if stage == "option":
        if screen != "preview" or base(reading.get("card")) != base(op["card"]):
            visit.stage = "find"
            return wait(f"{op['id']}: not on {op['card']}'s preview")
        options = reading.get("options") or []
        index = option_index(options, op.get("option"))
        if index is None:
            return skip(visit, op, f"the menu has no {op.get('option')}")
        if options[index].get("capped"):
            return skip(visit, op, f"{op.get('option')} shows カスタマイズ上限")
        if reading.get("selected") != index:
            candidate = option_candidate(request, index)
            if candidate is None:
                return wait(f"{op['id']}: the option {op.get('option')} is not offered as a candidate")
            return {"choice": candidate, "reason": f"{op['id']}: select {op.get('option')}"}
        p, cost = reading.get("p"), reading.get("cost")
        if p is None or cost is None:
            return wait(f"{op['id']}: P or the cost bubble is not read")
        if cost != op.get("price"):
            return skip(visit, op, f"{op.get('option')} costs {cost}, the plan says {op.get('price')}")
        ok, why = spendable_ok(op, p, cost)
        if not ok:
            return skip(visit, op, why)
        if "execute" not in ids:
            return wait("実行する is not offered")
        start_payment(visit, op, "customize", {"p": p, "price": cost, "card": op["card"]})
        visit.pay["stage_back"] = "option"
        answer = {"choice": "execute", "reason": f"{op['id']}: customize {op['card']} with {op.get('option')} ({cost} P)",
                  # 付款的数字也在新截图上核对：卡名、P 与花费的气泡（NO_LLM.md §11 #4）
                  "checks": [{"roi": [180, 150, 400, 56], "text": base(op["card"])}, {"roi": P_COUNTER_ROI, "text": str(p)},
                             {"roi": CUSTOMIZE_COST_ROI, "text": str(cost)}], "op": op["id"]}
        return answer
    return wait(f"{op['id']}: stage {stage}")


def option_candidate(request, index):
    """预览画面上第 index 个选项对应的候选 id（处理器按 OCR 的选项框给出 option_N：取框中心落在该选项位置的那个）。"""
    left = visit_screens.OPTION_LEFT[index]
    for item in request.get("candidates") or []:
        if not str(item.get("id", "")).startswith("option_"):
            continue
        x, y, w, h = item.get("box") or (0, 0, 0, 0)
        cx, cy = x + w / 2, y + h / 2
        if left <= cx <= left + visit_screens.OPTION_WIDTH and 790 <= cy <= 940:
            return item["id"]
    return None


# ---------------------------------------------------------------- 卡牌编辑（L4）

DECK_OPS = {"strengthen": ("upgrade", "強化"), "delete": ("delete", "削除")}


def deck_answer(decider, visit, request):
    """GHL 对本次卡牌编辑的作答（task ghl/deck-edit，按访问的请求 id）；没有为 None。"""
    answers = decider.ghl_answers("ghl/deck-edit")
    for key in (request["id"], visit.first_id):
        if key in answers:
            return answers[key]
    return None


def deck_edit_step(decider, visit, reading, request):
    """
    事件或效果的选卡（list_free）：只在 GHL 的答复给出与画面相同的操作时执行（这是「这一次选卡归事件所有」的证据，NO_LLM.md §11 #3），
    找到答复的卡后按动作按钮（不可撤回：只发一次，之后只观察），有确认框时核对卡名再确认；画面离开即完成。返回答复或 None（交给调用方）。
    """
    screen = reading.get("screen")
    if visit.pay:
        pay = visit.pay
        if pay.get("dispatched") is False:
            visit.pay = None
        else:
            pay["frames"] += 1
            if screen == "transition":
                # 没有标签的画面：可能是确认框的遮罩盖住了标签，不算选卡已关闭（审查，NO_LLM.md §24）
                return wait("the edit was sent: no label on this frame (a dialog's dim, or the picker closing)")
            if screen == "left":
                visit.ops = {"edit": {"status": "done"}}
                visit.pay = None
                return {"choice": "done", "reason": f"the {pay['baseline']['verb']} of {pay['baseline']['card']} is done: the picker closed"}
            if screen == "dialog" and pay["kind"] == "deck_action":
                if reading.get("paid"):
                    # 确认框有 P 的增减：这是相谈的付费删除或强化，不是效果的免费选卡（NO_LLM.md §15）
                    visit.pay = None
                    return tap(reading["cancel"], "a dialog with a P line is a paid service, not an effect's pick: cancel", "キャンセル") \
                        if reading.get("cancel") else stop("a dialog with a P line and no キャンセル read")
                if reading.get("confirm"):
                    pay["kind"] = "deck_confirm"
                    pay["frames"] = 0
                    answer = tap(reading["confirm"], f"confirm the {pay['baseline']['verb']} of {pay['baseline']['card']}", pay["baseline"]["verb"],
                                 [{"roi": [0, 200, 720, 900], "text": base(pay["baseline"]["card"])}])
                    answer["op"] = pay["op"]
                    return answer
            if pay["frames"] >= PAY_FRAMES:
                return stop(f"the {pay['baseline']['verb']} of {pay['baseline']['card']} was sent but the picker did not close")
            return wait("the edit was sent: waiting for the picker to close")
    if screen != "list_free":
        visit.frees = 0
        return None
    visit.frees = (visit.frees or 0) + 1
    if decider.l0_only("deck_edit"):
        return stop(f"--stop-after {decider.stop_after}: deck edits are not run in this visit; stopped for a person")
    kind = reading.get("type")
    if kind not in DECK_OPS:
        return stop(f"deck edit {kind}: no rule for it; stopped for a person")
    want_op, word = DECK_OPS[kind]
    answer_row = deck_answer(decider, visit, request)
    if answer_row is None:
        if decider.clock() - (visit.started or decider.clock()) < decider.ghl_wait:
            return {**wait("waiting for GHL's deck-edit answer"), "_ghl": True}
        return stop("deck edit: no GHL answer in time; stopped for a person")
    if answer_row.get("skip") or answer_row.get("op") != want_op:
        return stop(f"deck edit: GHL does not own this pick ({answer_row.get('skip') or answer_row.get('op')}); stopped for a person")
    target = answer_row.get("target") or {}
    name = target.get("name")
    if not name:
        return stop("deck edit: GHL's answer names no card")
    if want_op == "delete" and target.get("copies") not in ("single", "equivalent"):
        # 删除只在 GHL 说得出是哪一张时执行：同名的几张有不同的定制、牌组里同时有 X 与 X+（只靠 OCR 的「+」区分），或答复没有
        # copies（旧的 GHL 只给 equivalent）都停下（审查，GHL 的 NO_LLM.md §24）
        return stop(f"deck edit: copies of {name} cannot be told apart ({target.get('copies')}); stopped for a person")
    checks = [{"roi": LABEL_ROI, "text": word}]
    upgraded = False if want_op == "upgrade" else target.get("upgraded")
    found = probe(visit, reading, name, "list", checks, upgraded)
    if found == "absent":
        return stop(f"deck edit: {name} not found in the picker; stopped for a person")
    if found != "found":
        return found
    if not reading.get("action"):
        return wait(f"the {word} button is not read")
    if visit.frees < 2:
        # 免费选卡的画面须连续两帧（没有价格、没有キャンセル），一帧读漏价格的付费列表不按动作按钮
        return wait("a free pick: reading it once more before the action button")
    visit.pay = {"op": "edit", "kind": "deck_action", "baseline": {"card": name, "verb": word}, "frames": 0, "dispatched": None}
    answer = tap(reading["action"], f"{word} {name} (GHL {answer_row.get('policy', '')}: {answer_row.get('why', '')})"[:200], word,
                 checks + [{"roi": DETAIL_NAME_ROIS["list"], "text": base(name)}])
    answer["op"] = "edit"
    return answer
