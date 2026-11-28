"""规则决策者：不问任何模型，按脚本回答相谈、特别指导、饮料保留与卡牌编辑的逐步请求（GHL 的 docs/maagakumasu/NO_LLM.md v2 §5）。

opus_decider.py --no-llm 用它回答这四种请求：读请求的截图（visit_screens.py），按访问记住进度，回答 Agent 现有协议中的候选 id
（相谈与卡牌编辑为 tap 加坐标，饮料保留为固定候选，特别指导为其处理器给出的候选），点击附目标文字 expect 与画面核对 checks，
供 Agent 的点击守卫在新截图上核对。答复的 source 为 rule、strict 为 true（由 opus_decider 加上）。

访问：同一种请求连续出现（中间没有别的种类）为同一次访问，Agent 重新进入（交还后或重启后新的 session_key）也接着算；
步数、用时与「无进展」的上限跨重新进入累计。每个答复带 rule：访问的状态；决策者重启后从 decisions.jsonl 的最后一行恢复。
Agent 每次行动之后写回执（receipts/<请求 id>.json）：决策者据此知道上一个点击是否真的发出。

各种请求：
- consult（L2）：按 GHL 的计划（rule_plans.py）依次强化、删除与刷新，找卡读名字、付款只发一次并等可归因的证据；计划做完、
  没有计划或 GHL 不作计划时离开：主画面点「終了」，列表与确认框点「キャンセル」；离开要有正面证据（行动选择画面，或「終了」
  发出后连续三帧不是相谈）。
- customize（L3）：按计划依次改造（找卡、选项、実行する），之后结束（終了）并确认（終了する，仅特别指导结束确认框）；
  其余弹窗「キャンセル」，提示条点掉。
- drink_keep（L1）：读全勾选列表（列表贴底时滚动），取 GHL 的答复（ghl/answers.jsonl 中 task 为 ghl/drink-keep：各行饮料名与
  各饮料的价值），保留价值最高的 capacity 瓶（同价按行序），逐个切换勾选框并读回，全部一致且「あと0個選択」时点「残す」；
  GHL 不答时只在游戏的初始勾选完整时点「残す」，否则停止。
- deck_edit（L4）：付费的相谈列表点「キャンセル」后停止；事件或效果的选卡只在 GHL 的答复（task ghl/deck-edit）给出与画面
  相同的操作时执行：找到答复的卡，按动作按钮（只发一次），有确认框时核对后确认，选卡画面离开即完成；否则停止。

停止（stop）：上限、无进展、未知画面过多、付费列表等；Agent 落下停止闩、让任务结束，等人处理。
"""

import collections
import json
import unicodedata
import time
from pathlib import Path

import visit_screens
import rule_plans
from visit_screens import LABEL_ROI, TOAST_ROI, END_DIALOG_ROI

# 每次访问的步数与用时（秒）上限，跨重新进入累计（NO_LLM.md §5.5）
BUDGETS = {"consult": (200, 900), "customize": (120, 600), "drink_keep": (40, 240), "deck_edit": (60, 300)}
# 连续这么多帧没有进展（没有发出输入、访问状态没有变化）即停止
NO_PROGRESS = 12
# 访问开始前，剧情与获得物品的弹窗最多点这么多次（点画面中性处推进）
NUDGES = 30
NEUTRAL = (360, 300)
# 「終了」发出后，连续这么多帧不是相谈画面即视为已离开
AWAY_FRAMES = 3
# 「終了」最多尝试的次数（画面没有离开时重试）
EXIT_TRIES = 3
# 提示条连续这么多帧仍在时，点它的上部
TOAST_WAITS = 2
TOAST_TAP = [330, 970, 60, 30]
# 等 GHL 对饮料保留作答的秒数（从访问的第一个请求算起）
GHL_WAIT = 20.0


# 输入发出后画面未变时最多等的帧数
STALE_WAITS = 2
# 按「残す」之前等 GHL 对这一帧的答复的秒数（在本请求内轮询；审查 P2，NO_LLM.md §23）
GHL_FRAME_WAIT = 15


def signature(reading):
    """画面读数的签名：执行器据以作答的字段（不含图案指纹的细节，只含可见格的数目与第一格的大致图案）。"""
    keys = ("screen", "label", "p", "selected", "card", "toast", "dialog", "upgrade", "remove", "refreshes", "options", "cost", "left", "cut", "type")
    out = {key: reading.get(key) for key in keys if key in reading}
    if reading.get("rows") and isinstance(reading["rows"][0], dict):
        out["ticks"] = [row.get("ticked") for row in reading["rows"]]
    cells = reading.get("cells") or []
    out["cells"] = [len(cells)] + ([round(sum(cells[0][3][:30]) / 300)] if cells and cells[0][3] else [])
    return json.dumps(out, sort_keys=True, ensure_ascii=False, default=str)


class Visit:
    """一次访问的进度（可序列化：写入每个答复的 rule 字段）。"""

    FIELDS = {
        "kind": None, "key": None, "first_id": None, "started": None, "steps": 0, "idle": 0, "seen": False,
        "exit": None, "exit_tries": 0, "away": 0, "nudges": 0, "toast": 0, "last": None, "log": [],
        "drinks": None,
        # 按计划执行（rule_plans.py）：固定的计划、各操作的状态、当前操作的阶段、待定的付款、找卡的记忆、核对过的 P、本次已改造的卡
        "plan": None, "ops": {}, "stage": None, "pay": None, "grid": None, "pknown": None, "pchecks": 0, "cards": [], "opened": 0, "price": None,
        "mains": 0,
        # 上一个发出的输入所依据的画面签名，与等它变化的帧数（输入之后第一帧可能还是输入之前的画面）
        "sig": None, "stale": 0,
        # 相谈：没有发出「終了」时连续读到行动选择画面的帧数（一帧读错不算离开）；卡牌编辑：连续读到免费选卡画面的帧数
        "lefts": 0, "frees": 0,
    }

    def __init__(self, data):
        for name, default in self.FIELDS.items():
            setattr(self, name, data.get(name, json.loads(json.dumps(default))))

    def dump(self):
        out = {name: getattr(self, name) for name in self.FIELDS}
        out["log"] = self.log[-30:]
        return out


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


def ghl_waiting(reason):
    """等 GHL 的计划或答复：有 --ghl-wait 的期限，不算作没有进展（NO_PROGRESS 的帧数短于 60 秒；审查 P2，NO_LLM.md §23）。"""
    return {"choice": "wait", "reason": reason, "_ghl": True}


def progress_state(visit):
    """访问的进展状态：与上一帧相同即没有进展。不计步数与日志，也不计饮料保留记下的各帧请求（每帧都会添一条）。"""
    out = {k: v for k, v in visit.dump().items() if k not in ("steps", "idle", "log", "last")}
    if isinstance(out.get("drinks"), dict):
        out["drinks"] = {k: v for k, v in out["drinks"].items() if k != "seen"}
    return json.dumps(out, sort_keys=True, ensure_ascii=False)


def stop(reason):
    return {"choice": "stop", "reason": reason}


def label_check(text):
    return [{"roi": LABEL_ROI, "text": text}]


def same_row(a, b):
    """
    两次读取中的同一行：区段相同；两行都有饮料名（Hiro 的读取，NO_LLM.md §18）时名字相同，否则文字相同或一方是另一方的开头
    （贴底的行只读到前几行文字）。
    """
    if a.get("section") and b.get("section") and a["section"] != b["section"]:
        return False
    if a.get("name") and b.get("name"):
        return a["name"] == b["name"]
    x, y = a["text"], b["text"]
    return bool(x) and bool(y) and (x == y or x.startswith(y) or y.startswith(x))


def align(top, bottom):
    """滚动前（top）与滚动后（bottom）读到的行的重叠行数：top 的末尾与 bottom 的开头相同的最多行数。"""
    for k in range(min(len(top), len(bottom)), 0, -1):
        if all(same_row(a, b) for a, b in zip(top[-k:], bottom[:k])):
            return k
    return 0


def ambiguous(top, bottom, overlap):
    """重叠部分对齐得不唯一：另有别的重叠行数也能对上（重复的文字），无法确定两次读到的是哪几行。"""
    return any(k != overlap and all(same_row(a, b) for a, b in zip(top[-k:], bottom[:k])) for k in range(1, min(len(top), len(bottom)) + 1))


def toggle_for(request, row, ordinal):
    """
    这一行的勾选框对应的候选：候选带框时取与这一行的勾选框同一高度（相差不过 15 像素）的唯一一个（Agent 与读取各自找勾选框，
    Hiro 的行还可能没有可见的勾选框，所以不按序号）；候选不带框时按带框的行的序号。找不到或不唯一为 None。
    """
    toggles = [item for item in request["candidates"] if str(item["id"]).startswith("toggle_")]
    boxed = [item for item in toggles if item.get("box")]
    if boxed:
        y = row["box"][1] + row["box"][3] / 2
        near = [item for item in boxed if abs(item["box"][1] + item["box"][3] / 2 - y) <= 15]
        return near[0]["id"] if len(near) == 1 else None
    candidate = f"toggle_{ordinal}"
    return candidate if any(item["id"] == candidate for item in toggles) else None


def locate(merged, rows):
    """画面上的行在合并列表中的起点（与 merged 连续对应），对不上为 None。"""
    for offset in range(0, len(merged) - len(rows) + 1):
        if all(same_row(merged[offset + index], row) for index, row in enumerate(rows)):
            return offset
    return None


class RuleDecider:
    """
    Args:
        mailbox: 信箱目录（读截图、回执、GHL 的答复与决策日志）。
        ocr: ocr(array, roi) -> 文字列表（OfflineVision 的识别）。
        read_image: 路径 -> 画面数组（已归一化为 1280×720）。
        clock: 当前时间（测试替身）。
    """

    def __init__(self, mailbox, ocr, read_image, clock=time.time, stop_after=None):
        self.mailbox = Path(mailbox)
        # --stop-after：该种访问确认离开时答 stop（受监督的单次访问在其离开处停下）
        self.stop_after = stop_after
        self.ocr = ocr
        self.read_image = read_image
        self.clock = clock
        self.visit = None
        self.last_kind = None
        self.restored = False
        # 等 GHL 的访问计划与饮料保留答复的秒数（从访问的第一个请求算起）
        self.ghl_wait = GHL_WAIT
        # 按「残す」之前等 GHL 对这一帧的答复的秒数，与轮询的间隔（测试替身）
        self.frame_wait = GHL_FRAME_WAIT
        self.sleep = time.sleep

    # ---------------------------------------------------------------- 访问与恢复

    def observe(self, request):
        """Decider 每处理一个请求（任何种类）都告诉规则决策者，以判断访问是否连续。"""
        if request.get("kind") not in visit_screens.READERS:
            self.last_kind = request.get("kind")

    def visit_for(self, request):
        kind = request["kind"]
        if not self.restored:
            self.restored = True
            last = self.last_decision()
            # 上一次决策已答 done（访问已结束）的不恢复（审查，NO_LLM.md §24）
            if last and (last.get("request") or {}).get("kind") == kind and (last.get("response") or {}).get("choice") != "done":
                rule = (last.get("response") or {}).get("rule")
                if isinstance(rule, dict) and rule.get("kind") == kind:
                    self.visit, self.last_kind = Visit(rule), kind
        if self.visit is None or self.visit.kind != kind or self.last_kind != kind:
            key = (request.get("context") or {}).get("session_key") or f"{kind}-{request['id']}"
            self.visit = Visit({"kind": kind, "key": key, "first_id": request["id"], "started": request.get("created_at") or self.clock()})
        self.last_kind = kind
        return self.visit

    def last_decision(self):
        try:
            text = (self.mailbox / "decisions.jsonl").read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return None
        for line in reversed(text.split("\n")[:-1]):
            try:
                return json.loads(line)
            except ValueError:
                continue
        return None

    def receipt(self, request_id):
        try:
            return json.loads((self.mailbox / "receipts" / f"{request_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None

    def l0_only(self, kind):
        """
        --stop-after 某种访问（受监督的单次访问）时，其余三种只按 L0 安全离开：相谈与特别指导不按计划付款，饮料保留只在游戏的
        初始勾选完整时按「残す」，卡牌编辑停止（GHL 的 docs/maagakumasu/NO_LLM.md §15）。
        """
        return self.stop_after is not None and kind != self.stop_after

    def ghl_answers(self, task):
        """GHL 实况桥对 task 的答复（按请求 id）。"""
        rows = {}
        try:
            text = (self.mailbox / "ghl" / "answers.jsonl").read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return rows
        for line in text.split("\n")[:-1]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("task") == task:
                rows[row.get("id")] = row
        return rows

    # ---------------------------------------------------------------- 作答

    def answer(self, request):
        """回答一个请求：返回答复字段（choice、reason，可有 x、y、expect、checks），另带 rule（访问状态）与 reading（读数摘要）。"""
        previous = self.visit
        visit = self.visit_for(request)
        if previous is not None and previous is not visit and previous.pay:
            # 上一次访问的付款结果未定时出现了另一次访问：不再继续，等人处理（NO_LLM.md §11 #8）
            return {"choice": "stop", "reason": f"a new {request['kind']} visit while payment {previous.pay.get('op')} of the last visit is unresolved",
                    "rule": visit.dump(), "reading": {}}
        kind = request["kind"]
        visit.steps += 1
        # 上一个答复的回执：是否真的发出了输入（算作进展）
        dispatched = False
        if visit.last and visit.last.get("request_id") != request["id"]:
            receipt = self.receipt(visit.last["request_id"])
            # claimed 而没有最终回执：不可撤回的输入可能已发出，按已发出处理（之后只观察）
            dispatched = bool(receipt and receipt.get("dispatched"))
            if dispatched and visit.last.get("marks_exit"):
                visit.exit = "dispatched"
            if dispatched and str(visit.last.get("choice", "")).startswith("toggle_") and visit.drinks is not None:
                visit.drinks["mutated"] = True
            if visit.pay and visit.last.get("op") == visit.pay.get("op") and visit.pay.get("dispatched") is None:
                # 付款点击的回执：没有发出（守卫拒绝、画面已变）就撤销；已发出或只有 claimed（可能已发出）都按已发出观察
                visit.pay["dispatched"] = bool(receipt and receipt.get("dispatched")) if receipt and receipt.get("dispatched") is not False else (False if receipt else True)
        before = progress_state(visit)
        try:
            reading = visit_screens.read_visit(kind, self.read_image(self.mailbox / request["frame"]), self.ocr, self.mailbox / request["frame"])
        except Exception as exc:
            reading = {"screen": "unknown", "error": f"{type(exc).__name__}: {exc}"}
        sig = signature(reading)
        if dispatched and visit.sig is not None and sig == visit.sig and visit.stale < STALE_WAITS:
            # 输入已发出，画面却与输入之前完全相同：多半是游戏还没更新，等它变化，不按这一帧推进（至多 STALE_WAITS 帧）
            visit.stale += 1
            answer = wait("the screen has not changed since the last input")
        else:
            visit.stale = 0
            answer = getattr(self, f"_{kind}")(request, visit, reading)
            visit.sig = sig if answer["choice"] not in ("wait", "done", "stop") else None
        after = progress_state(visit)
        waiting_ghl = bool(answer.pop("_ghl", False))
        visit.idle = 0 if dispatched or before != after else visit.idle + (0 if waiting_ghl else 1)
        limit_steps, limit_seconds = BUDGETS[kind]
        elapsed = (request.get("created_at") or self.clock()) - (visit.started or self.clock())
        if answer["choice"] not in ("done", "stop"):
            if visit.idle >= NO_PROGRESS:
                answer = stop(f"no progress for {visit.idle} frames ({reading.get('screen')})")
            elif visit.steps >= limit_steps:
                answer = stop(f"the visit used its {limit_steps} steps")
            elif elapsed > limit_seconds:
                answer = stop(f"the visit took {elapsed:.0f} s, over {limit_seconds} s")
        if answer["choice"] == "done" and self.stop_after == kind:
            answer = stop(f"--stop-after {kind}: the visit ended ({answer['reason']}); stopped as asked")
        step = (request.get("context") or {}).get("step")
        visit.log.append(f"{step}:{reading.get('screen')}->{answer['choice']}")
        answer.pop("_scroll", None)
        visit.last = {"request_id": request["id"], "choice": answer["choice"], "marks_exit": bool(answer.pop("_exit", False)), "op": answer.get("op")}
        answer["rule"] = visit.dump()
        answer["reading"] = {key: value for key, value in reading.items() if key in ("screen", "label", "p", "toast", "selected", "error", "left", "cut")}
        if answer["choice"] == "done" and kind in ("deck_edit", "drink_keep"):
            # 卡牌编辑与饮料保留每次只有一个选择：答了 done 就结束这次访问。紧接着的下一次（中间没有别种请求）是新的访问，
            # 用它自己的 GHL 答复，不沿用上一次的（审查，NO_LLM.md §24）
            self.visit = None
        return answer

    # ---------------------------------------------------------------- 相谈（L0：安全离开）

    def _consult(self, request, visit, reading):
        screen = reading["screen"]
        own = screen in ("main", "list", "service_dialog", "exchange_dialog", "toast", "notice")
        if own:
            visit.seen = True
            visit.lefts = 0
        if visit.seen and screen == "left" and not visit.pay:
            # 见过相谈画面之后出现行动选择画面：相谈已经结束（正面的证据）。没有发出「終了」时须连续 AWAY_FRAMES 帧（一帧过渡画面
            # 可能读成行动选择画面）
            visit.lefts = (visit.lefts or 0) + 1
            if visit.exit == "dispatched" or visit.lefts >= AWAY_FRAMES:
                return {"choice": "done", "reason": "left the 相談 (the week screen)"}
            return wait("the week screen before 終了 was sent: making sure the 相談 is over")
        if screen != "left":
            visit.lefts = 0
        if visit.exit == "dispatched":
            if not own:
                visit.away += 1
                if visit.away >= AWAY_FRAMES:
                    return {"choice": "done", "reason": f"left the 相談 ({visit.away} frames away from it)"}
                return wait("leaving the 相談")
            visit.away = 0
            if screen == "main" and reading.get("exit"):
                # 「終了」发出后仍在相谈主画面：第一帧可能是点击之前的画面，等一帧；连续两帧仍在才再试，至多 EXIT_TRIES 次
                visit.mains = (visit.mains or 0) + 1
                if visit.mains < 2:
                    return wait("終了 was sent: waiting for the scene to change")
                if visit.exit_tries >= EXIT_TRIES:
                    return stop("終了 did not leave the 相談")
                visit.exit, visit.mains = None, 0
        if visit.seen and visit.exit is None:
            plan = None if self.l0_only("consult") else rule_plans.pin_plan(self, visit, request)
            if plan == "wait":
                return ghl_waiting("waiting for GHL's plan for this visit")
            if plan is not None:
                answer = rule_plans.consult_step(self, visit, reading)
                if answer is not None:
                    return answer
        if not visit.seen:
            if screen in ("story", "popup") and visit.nudges < NUDGES:
                visit.nudges += 1
                checks = [{"roi": [0, 1150, 720, 90], "any": ["SKIP", "AUTO", "ログ"]}] if screen == "story" else [{"roi": [60, 760, 600, 340], "any": ["獲得", "ターン"]}]
                return tap(None, f"{screen} before the 相談: tap a neutral point", checks=checks, point=NEUTRAL)
            if screen in ("left", "transition", "unknown", "story", "popup"):
                return wait("the 相談 is not on screen yet")
        if screen == "notice":
            return wait("a P-item notice is showing")
        if screen == "main":
            if reading.get("exit"):
                visit.exit_tries += 1
                answer = tap(reading["exit"], "L0: leave the 相談 (終了)", "終了", None if reading.get("banner") else label_check("相談"))
                answer["_exit"] = True
                return answer
            return wait("終了 is not read")
        if screen in ("list", "service_dialog", "exchange_dialog", "other_dialog"):
            if reading.get("cancel"):
                checks = label_check("強化" if reading.get("service") == "upgrade" else "削除") if screen == "list" else None
                return tap(reading["cancel"], f"L0: cancel the {screen}", "キャンセル", checks)
            return wait(f"{screen}: キャンセル is not read")
        if screen == "toast":
            visit.toast += 1
            if visit.toast > TOAST_WAITS:
                visit.toast = 0
                return tap(TOAST_TAP, "dismiss the message", "しました")
            return wait("a message is showing")
        if screen in ("story", "popup", "transition", "unknown"):
            return wait(f"{screen} during the 相談")
        if screen == "left":
            return wait("the week screen before the exit: waiting")
        return wait(f"unknown screen ({reading.get('label')})")

    # ---------------------------------------------------------------- 特别指导（L0：安全离开）

    def _customize(self, request, visit, reading):
        ids = [item["id"] for item in request["candidates"]]
        screen = reading["screen"]
        if screen in ("list", "list_selected", "preview", "toast", "end_dialog", "notice"):
            visit.seen = True
        own = screen in ("list", "list_selected", "preview", "toast", "end_dialog", "notice")
        if visit.seen and "done" in ids:
            # 处理在离开特别指导之后再问一次（严格模式，候选 done、wait、stop）：处理的模板与这里的读取都说不是特别指导的画面，
            # 访问结束（--stop-after 据此停止）。之后的画面不一定是行动选择画面（剧情、事件等），所以不要求 left
            if not own:
                return {"choice": "done", "reason": f"left 特別指導 (now {screen})"}
            return wait(f"the handler saw 特別指導 left, but this frame reads {screen}")
        if visit.seen and visit.exit is None and screen != "end_dialog" and not self.l0_only("customize"):
            plan = rule_plans.pin_plan(self, visit, request)
            if plan == "wait":
                return ghl_waiting("waiting for GHL's plan for this visit")
            if plan is not None:
                answer = rule_plans.customize_step(self, visit, reading, ids, request)
                if answer is not None:
                    return answer
        if screen == "end_dialog" and "dialog_confirm" in ids:
            return {"choice": "dialog_confirm", "reason": "L0: confirm leaving 特別指導 (終了する)", "checks": [{"roi": END_DIALOG_ROI, "text": "終了確認"}]}
        if "dialog_cancel" in ids:
            return {"choice": "dialog_cancel", "reason": f"L0: close the dialog ({screen})"}
        if screen == "toast" and "dismiss" in ids:
            return {"choice": "dismiss", "reason": "dismiss the message over 終了", "checks": [{"roi": TOAST_ROI, "text": "しました"}]}
        if screen == "notice":
            return wait("a P-item notice is showing")
        if "finish" in ids and screen in ("list", "list_selected", "preview"):
            visit.exit = "requested"
            return {"choice": "finish", "reason": "L0: leave 特別指導 (終了)", "checks": label_check("特別指導")}
        if "dismiss" in ids and screen == "toast":
            return {"choice": "dismiss", "reason": "dismiss the message over 終了"}
        return wait(f"{screen}: 終了 is not on screen")

    # ---------------------------------------------------------------- 饮料保留（L1）

    def _drink_keep(self, request, visit, reading):
        ids = {item["id"] for item in request["candidates"]}
        screen = reading["screen"]
        if screen != "keep":
            if visit.seen and visit.exit == "dispatched":
                return {"choice": "done", "reason": "the drink-keep window closed after 残す"}
            if visit.seen and screen == "left":
                # 只有「残す」能关掉这个窗口：没有发出「残す」就读到已离开，是读错或别的意外，停下等人（不算完成）
                return stop("the drink-keep window read as closed before 残す was sent; stopped for a person")
            return wait(f"drink keep: {screen}")
        visit.seen = True
        rows = reading["rows"]
        title = [{"roi": [0, 70, 720, 330], "text": "所持上限"}]
        st = visit.drinks or {"merged": None, "views": [], "target": None, "why": None, "ticks": None, "mutated": False}
        visit.drinks = st
        if not rows:
            return wait("no check box read")
        # 1. 读全列表：列表有下文时先向下滚动读完，再合并两次读到的行（按文字对齐重叠部分）
        if st["merged"] is None:
            # 列表可能有下文：读到贴底的行，或手持的行少于三瓶（游戏持有三瓶；只有两瓶时一次收到两瓶是唯一的例外，滚动一次也
            # 就知道）：向下滚动读完（滚动不改变游戏里的任何东西）
            held = sum(1 for row in rows if row["section"] == "held")
            # 列表有下文（cut）时，即使每一行都有 Hiro 给的名字也先滚动：贴底的那一行只露出一部分，它的名字只有 Hiro 按残缺的
            # 文字认出（截断到四个字以内时会认错，审查，HIRO_READERS.md §11），要读到完整的一行再定目标（NO_LLM.md §25）
            if (reading.get("cut") or held < 3) and not st["views"]:
                st["views"].append({"request": request["id"], "rows": [dict(row) for row in rows], "cut": bool(reading.get("cut"))})
                return {"choice": "scroll_down", "reason": "the checklist goes on below: read the rest", "checks": title}
            if st["views"]:
                top = st["views"][0]["rows"]
                overlap = align(top, rows)
                if not overlap:
                    # 滚动约两行，前后两次读到的行必有重叠；对不上（如贴底的行前后两次被认成不同的饮料）就停下，不合并出重复的行
                    return stop("drink keep: the rows after the scroll do not line up with those before (a row read differently?)")
                if overlap and ambiguous(top, rows, overlap):
                    return stop("drink keep: the rows before and after the scroll cannot be told apart (repeated texts)")
                st["merged"] = [{"section": row["section"], "text": row["text"], "name": row.get("name")} for row in top + rows[overlap:]]
                st["views"].append({"request": request["id"], "rows": [dict(row) for row in rows], "cut": bool(reading.get("cut"))})
            else:
                st["merged"] = [{"section": row["section"], "text": row["text"], "name": row.get("name")} for row in rows]
                st["views"].append({"request": request["id"], "rows": [dict(row) for row in rows], "cut": bool(reading.get("cut"))})
            st["ticks"] = [None] * len(st["merged"])
            if len(st["views"]) > 1:
                # 滚动前那一帧读到的勾选（滚动不改变勾选）：先滚动读完整之后不必为了它们再滚动回去
                for index, row in enumerate(st["views"][0]["rows"]):
                    if row.get("ticked") is not None:
                        st["ticks"][index] = row["ticked"]
        merged = st["merged"]
        offset = locate(merged, rows)
        if offset is None:
            return stop("drink keep: the rows on screen do not match the list read before")
        for index, row in enumerate(rows):
            if row.get("ticked") is not None:
                # 贴底的行可能没有可见的勾选框（Hiro 读到的行）：不覆盖别的画面上读到的勾选
                st["ticks"][offset + index] = row["ticked"]
        st.setdefault("seen", []).append([request["id"], offset, len(rows), bool(reading.get("cut"))])
        # 2. 目标：GHL 的答复（各行饮料名与各饮料的价值），保留价值最高的 capacity 瓶
        if st["target"] is None:
            target, why = (None, f"--stop-after {self.stop_after}: L0 only") if self.l0_only("drink_keep") else self.drink_target(visit, st)
            if target is None and why == "wait":
                # 等 Decider 的 --ghl-wait（--no-llm 时 60 秒），从访问的第一个请求算起（含 Hiro sidecar 的启动、滚动后第二个读取的答复）
                if self.clock() - (visit.started or self.clock()) < self.ghl_wait:
                    return ghl_waiting("waiting for GHL's drink-keep answer")
                why = "no GHL answer in time"
            st["target"], st["why"] = target, why
            if target is None and self.stop_after == "drink_keep":
                # 受监督的饮料保留：要看的是 GHL 的答复。没有可用的答复（超时、两种读取不一致、未认出、没有价值、行数不符）就停下
                # 等人，不按游戏的默认勾选保留（审查 P1，NO_LLM.md §21；其余原因 §23）
                return stop(f"drink keep: {why} on the supervised visit; stopped for a person")
        target = st["target"]
        if target is None:
            # GHL 没有答复：只在游戏的初始勾选完整时保留（手持的全部勾选、收到的不勾选、あと0個、一屏读全）
            # 合并后的每一行在最后读到时都是游戏的默认勾选（手持的勾选、收到的不勾选），且没有切换过、「あと0個」
            sections = [row["section"] for row in merged]
            complete = (
                not st["mutated"] and reading.get("left") == 0 and all(tick is not None for tick in st["ticks"])
                and all(st["ticks"][index] == (sections[index] == "held") for index in range(len(merged))) and "held" in sections
            )
            if complete and "keep" in ids:
                visit.exit = "requested"
                return {"choice": "keep", "reason": f"L0 rule ({st['why']}): keep the drinks the game ticks", "expect": "残す", "checks": title, "_exit": True}
            return stop(f"drink keep: {st['why']}, and the game's initial ticks are not complete")
        # 3. 逐个切换画面上的勾选框（读回后再切下一个）；画面外的行、勾选框不可见的行需要时滚动过去。先取消勾选、再勾选：
        #    游戏在「あと0個」时多半不接受第四个勾选（存档里 Claude 都是先取消；审查 P1，NO_LLM.md §21）
        boxed = [index for index, row in enumerate(rows) if row.get("box") is not None and row.get("ticked") is not None]
        reachable = {offset + index for index in boxed}
        for want in (False, True):
            for index in boxed:
                row = rows[index]
                if row["ticked"] != target[offset + index] and target[offset + index] == want:
                    candidate = toggle_for(request, row, boxed.index(index))
                    if candidate is None or candidate not in ids:
                        # Agent 与读取各自找勾选框：同一高度没有唯一的候选就不切换（NO_LLM.md §15、§18）
                        return stop(f"drink keep: no check box offered at the height of row {index + 1}")
                    label = row.get("name") or row["text"][:24]
                    return {"choice": candidate, "reason": f"{'tick' if want else 'untick'} {label}", "checks": title, "ticked": row["ticked"]}
            hidden = [m for m in range(len(merged)) if m not in reachable and st["ticks"][m] != target[m] and target[m] == want]
            if hidden:
                m = hidden[0]
                # 画面上方之外向上滚；画面下方之外，或在画面下部而勾选框不可见（贴底的行）向下滚
                down = m >= offset + len(rows) or (offset <= m < offset + len(rows) and (rows[m - offset].get("y") or 1280) > 640)
                return {"choice": "scroll_down" if down else "scroll_up", "reason": "a row to change is off screen or its check box is not visible", "checks": title}
        # 按「残す」之前每一行都要至少完整读到一次：列表有下文的那一帧的最后一行只读到一部分，它的名字不作数。没读完整的行在
        # 列表的下端：向下滚动读它（之后各帧的答复与名字由 drink_contradiction 核对；滚动的次数受步数与时间的预算限制）
        whole = set()
        for view in st["views"]:
            start = locate(merged, view["rows"])
            if start is not None:
                whole.update(range(start, start + len(view["rows"]) - (1 if view.get("cut") else 0)))
        for _, start, count, *cut in st.get("seen", []):
            whole.update(range(start, start + count - (1 if cut and cut[0] else 0)))
        partial = [m + 1 for m in range(len(merged)) if m not in whole]
        if partial:
            return {"choice": "scroll_down", "reason": f"row(s) {partial} read only cut at the list's edge: read whole before 残す", "checks": title}
        if reading.get("left") != 0:
            return wait(f"the boxes match GHL's answer, but 「あと N個選択」 reads {reading.get('left')}")
        if "keep" not in ids:
            return wait("残す is not read")
        # 这一帧的 GHL 答复（含两种读取是否一致）要在按「残す」之前到：贴底的行可能在这一帧才第一次完整读到（审查 P2，NO_LLM.md §23）
        if self.ghl_answer_for("ghl/drink-keep", request["id"]) is None:
            return stop(f"drink keep: GHL's answer to this frame did not arrive in {self.frame_wait:g} s; stopped before 残す for a person")
        contradiction = self.drink_contradiction(st, rows, offset)
        if contradiction:
            return stop(f"drink keep: {contradiction}; stopped before 残す for a person")
        visit.exit = "requested"
        return {"choice": "keep", "reason": f"keep: {st['why']}", "expect": "残す", "checks": title, "_exit": True}

    def ghl_answer_for(self, task, request_id):
        """GHL 对某个请求的答复；还没到时在本请求内至多等 frame_wait 秒（不发新的请求，Agent 的严格超时是 90 秒）。"""
        deadline = time.monotonic() + self.frame_wait
        while True:
            row = self.ghl_answers(task).get(request_id)
            if row is not None or time.monotonic() >= deadline:
                return row
            self.sleep(0.25)

    def drink_contradiction(self, st, rows, offset):
        """
        按「残す」之前：目标按最初一两次读取的饮料名定下；之后各帧的读取（此刻画面上 Hiro 给的名字）与 GHL 已到的答复（各行
        饮料名、两种读取不一致的行）若与之矛盾，返回原因（审查 P1，NO_LLM.md §21）。某帧某行没有读出名字不算矛盾。
        """
        names = st.get("names")
        if not names:
            return None
        key = lambda name: unicodedata.normalize("NFKC", str(name)).replace(" ", "").replace("\u3000", "")
        for index, row in enumerate(rows):
            if row.get("name") and key(row["name"]) != names[offset + index]:
                return f"row {offset + index + 1} now reads {row['name']}, the target was made for {names[offset + index]}"
        answers = self.ghl_answers("ghl/drink-keep")
        for request_id, start, count, *_ in st.get("seen", []):
            answer = answers.get(request_id)
            if not answer:
                continue
            if answer.get("conflicts"):
                return f"GHL's answer to {request_id} has rows the two readers name differently ({answer['conflicts']})"
            for index, name in enumerate((answer.get("names") or [])[:count]):
                if name and start + index < len(names) and key(name) != names[start + index]:
                    return f"GHL's answer to {request_id} names row {start + index + 1} {name}, the target was made for {names[start + index]}"

    def drink_target(self, visit, st):
        """
        GHL 对本次访问的作答 → 合并后各行是否保留，或 (None, 原因)。各次读取（滚动前后）的请求各有一行答复：各行的饮料名
        与各饮料的价值；保留价值最高的 capacity 瓶，同价按行序。有行未认出时不作答；没有答复时返回 (None, "wait")。
        """
        answers = self.ghl_answers("ghl/drink-keep")
        merged = st["merged"]
        names, values, capacity, policy = [None] * len(merged), {}, 3, "deck-value"
        for view in st["views"]:
            row = answers.get(view["request"])
            if row is None:
                return None, "wait"
            # 两个读取对同一行说出不同的饮料（GHL 的答复列为 conflicts）：这一行不读，不猜（HIRO_READERS.md §10 的规则）
            if row.get("conflicts"):
                return None, f"the two readers name row(s) {row['conflicts']} differently"
            # 行自带的饮料名（Hiro 的读取，NO_LLM.md §18）优先；没有时用 GHL 按文字认出的名字
            own = [item.get("name") for item in view["rows"]]
            view_names = row.get("names") or []
            if not all(own):
                if row.get("skip") and not view_names:
                    return None, f"GHL skipped: {row['skip']}"
                if len(view_names) != len(view["rows"]):
                    return None, f"GHL's answer names {len(view_names)} rows, the screen showed {len(view['rows'])}"
            offset = locate(merged, view["rows"])
            if offset is None:
                return None, "a view's rows do not line up with the list read before"
            for index in range(len(view["rows"])):
                name = own[index] or (view_names[index] if index < len(view_names) else None)
                if names[offset + index] is None:
                    names[offset + index] = name
            values.update(row.get("values") or {})
            capacity = int(row.get("capacity") or capacity)
            policy = row.get("policy", policy)
        if any(name is None for name in names):
            return None, f"a row is not identified ({names})"
        # GHL 的价值表按它的名字写（NFKC、去空白之后与 Hiro 的主数据名字相同）
        key = lambda name: unicodedata.normalize("NFKC", str(name)).replace(" ", "").replace("\u3000", "")
        values = {key(name): value for name, value in values.items()}
        names = [key(name) for name in names]
        if any(name not in values for name in names):
            return None, "GHL's answer has no value for a row's drink"
        # 同价时先保留此刻已勾选的（同一种饮料的几瓶是同一样东西：保留已勾选的那瓶不用多点），再按行序
        ticked = {}
        for view in st["views"]:
            offset = locate(merged, view["rows"])
            for index, row in enumerate(view["rows"]):
                if row.get("ticked") is not None:
                    ticked.setdefault(offset + index, bool(row.get("ticked")))
        st["names"] = names
        order = sorted(range(len(merged)), key=lambda index: (-values[names[index]], 0 if ticked.get(index) else 1, index))
        keep = set(order[:capacity])
        if policy == "B1v2":
            # B1v2 的规则（运行的 deck 选项不含饮料时，NO_LLM.md §20.3）：每收到一瓶扔掉稀有度最低的，同稀有度扔持有最久的。
            # 合起来就是按稀有度、再按新旧（持有的各行自上而下，然后收到的各行自上而下）保留前 capacity 瓶；
            # 同一种饮料的几瓶仍先保留已勾选的那瓶
            age = {index: n for n, index in enumerate([i for i, row in enumerate(merged) if row.get("section") == "held"] + [i for i, row in enumerate(merged) if row.get("section") != "held"])}
            want = collections.Counter(names[index] for index in sorted(range(len(merged)), key=lambda index: (-values[names[index]], -age[index]))[:capacity])
            keep = set()
            for index in sorted(range(len(merged)), key=lambda index: (0 if ticked.get(index) else 1, index)):
                if want[names[index]] > 0:
                    keep.add(index)
                    want[names[index]] -= 1
        return [index in keep for index in range(len(merged))], f"GHL {policy}: keep {', '.join(names[index] for index in sorted(keep))}"

    # ---------------------------------------------------------------- 卡牌编辑（L0）

    def _deck_edit(self, request, visit, reading):
        screen = reading["screen"]
        answer = rule_plans.deck_edit_step(self, visit, reading, request)
        if answer is not None:
            return answer
        if screen == "list_paid":
            if reading.get("cancel") and not visit.exit:
                visit.exit = "requested"
                return tap(reading["cancel"], "a paid 相談 list reached the deck-edit handler: cancel it", "キャンセル")
            return stop("a paid 相談 list is not an effect's pick: stopped for a person")
        if screen == "dialog":
            return stop("deck edit: a dialog before any edit was sent; stopped for a person")
        if visit.exit and screen != "list_paid":
            return stop("the paid list was cancelled; stopped for a person")
        return wait(f"deck edit: {screen}")
