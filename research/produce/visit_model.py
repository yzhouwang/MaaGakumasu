"""相谈与特别指导画面的模型：按游戏的规则给出读数、接受规则决策者的点击，用来在没有游戏的情况下检验执行器（GHL 的 docs/maagakumasu/NO_LLM.md §8 a-E、§11 #13）。

模型只模拟读数（与 tools/decider/visit_screens.py 的输出同形），不画图：主画面（P、强化与删除按钮的价格与交換済、刷新次数）、
强化与删除列表（卡牌网格，每格的图案指纹按卡名给出：同名的不同强化状态图案相同，与游戏一致；可滚动，一屏三行）、确认框、
提示条（要点掉）、特别指导的列表、选中卡牌后的菜单、预览（选项、价格、あと N回、カスタマイズ上限、选中项与费用）、结束确认框。
点击按框归到控件；付款改变 P、按钮与牌组。故障（FAULTS）在指定的时刻改变模型的行为。

oracle(case, fault) 只按计划与规则（NO_LLM.md §3、§5、§11 #9）独立写出预期：各操作完成或跳过、按顺序的付款、最终的 P。
模型与执行器、oracle 互不调用。
"""

import json
import random
import hashlib

# 控件的框（与读取在真实画面上给出的位置一致）
EXIT, EXCHANGE = [586, 1062, 115, 44], [321, 1067, 116, 34]
UPGRADE_BOX, REMOVE_BOX, REFRESH_BOX = [40, 933, 300, 69], [358, 934, 300, 70], [40, 1060, 140, 40]
ACTION, CANCEL, CONFIRM = [490, 1141, 64, 37], [167, 1142, 143, 33], [487, 1137, 70, 43]
TOAST_BAND = [0, 940, 720, 90]
LIST_COLUMNS, LIST_ROWS = (140, 287, 433, 580), (757, 903, 1051)
CUSTOM_COLUMNS, CUSTOM_ROWS = (119, 279, 439, 599), (707, 867)
C_EXIT, C_CUSTOMIZE, C_EXECUTE, C_BACK = [586, 1064, 114, 42], [296, 1069, 170, 31], [372, 1050, 252, 70], [90, 1050, 252, 70]
OPTION_LEFT, OPTION_WIDTH = (38, 257, 476), 207
END_CONFIRM, END_CANCEL = [462, 1143, 118, 32], [110, 1143, 201, 32]

FAULTS = (
    "none", "p_misread", "card_absent", "dialog_other", "delayed_payment", "duplicate_frames", "missing_toast",
    "not_dispatched", "restart", "reentered_used", "no_refresh_button", "payment_lost",
    # 计划 §5.4 (c) 另要的：售罄（相谈：第一个服务操作的服务已交換済；特别指导：第一个操作的选项已封顶）、价格变了（相谈：该服务
    # 贵一档；特别指导：该选项贵 30）、付款点击之后回执之前崩溃（crash_unlogged）与点击之前崩溃（crash_before_tap，两者都无回执，
    # 决策者重建）。后两种由 eval_visit_model.py 落实，模型本身不变。
    "sold_out", "price_changed", "crash_unlogged", "crash_before_tap",
    # 第一次付款被游戏用在了另一张卡上（提示条点名那张卡，P 照扣）：执行器应停止，这一付款未定（计划 §5.3 第 2、4 条）
    "wrong_target",
)


def other_card(deck, name, upgrade=False):
    """wrong_target 时游戏实际用到的卡：牌组顺序中第一张与目标不同名的卡（强化时只取未强化的）。"""
    plain = name.rstrip("+")
    return next((c["name"] for c in deck if c["name"].rstrip("+") != plain and not (upgrade and c["name"].endswith("+"))), None)


def first_op(case, kinds):
    return next((op for op in (case.get("plan") or {}).get("ops") or [] if op["op"] in kinds), None)


def first_service_of(case):
    """第一个服务操作的服务（upgrade 或 remove），没有为 None。"""
    op = first_op(case, ("upgrade", "delete"))
    return None if op is None else "upgrade" if op["op"] == "upgrade" else "remove"


def tile_print(name):
    """一张卡图案的指纹：同名的不同强化状态（X 与 X+）相同。"""
    digest = hashlib.sha256(name.rstrip("+").encode("utf-8")).digest()
    return [digest[index % len(digest)] for index in range(300)]


def inside(box, x, y, margin=0):
    bx, by, bw, bh = box
    return bx - margin <= x <= bx + bw + margin and by - margin <= y <= by + bh + margin


def next_price(price):
    return price + 25


class ConsultModel:
    def __init__(self, case, fault="none"):
        state = case["state"]
        self.fault = fault
        self.p = state["p"]
        self.deck = [dict(card) for card in state["deck"]]
        self.prices = dict(state["prices"])
        self.used = {"upgrade": False, "remove": False}
        shown = case.get("shown") or {}
        for key in ("upgrade", "remove"):
            if (shown.get(key) or {}).get("used"):
                self.used[key] = True
        if fault == "reentered_used":
            self.used = {"upgrade": True, "remove": True}
        service = first_service_of(case)
        if fault == "sold_out" and service:
            self.used[service] = True
        if fault == "price_changed" and service:
            self.prices[service] = next_price(self.prices[service])
        self.refreshes = 0 if fault == "no_refresh_button" else state.get("refreshes", 0)
        self.screen = "main"
        self.service = None
        self.selected = None
        self.scroll = 0
        self.dialog = None
        self.toast = None
        self.payments = []
        self.left = False
        self.frames = 0
        self.pending = None
        self.lag = 0
        self.first_main = True
        self.dropped = False
        self.misnamed = False
        self.wronged = False
        ops = (case.get("plan") or {}).get("ops") or []
        self.absent = None
        if fault == "card_absent":
            first = next((op for op in ops if op["op"] in ("upgrade", "delete")), None)
            if first:
                self.absent = first["card"].rstrip("+")
        rng = random.Random(case["session"])
        self.order = list(range(len(self.deck)))
        rng.shuffle(self.order)

    # ---------------------------------------------------------------- 读数

    def listed(self):
        cards = [self.deck[index] for index in self.order if index < len(self.deck)]
        if self.absent:
            cards = [card for card in cards if card["name"].rstrip("+") != self.absent]
        return cards

    def reading(self):
        self.frames += 1
        if self.left:
            return {"screen": "left", "label": "中間まで"}
        if self.screen == "main":
            p = self.p
            if self.fault == "p_misread" and self.first_main:
                p = self.p + 100
            self.first_main = False
            shown_p = self.pending["p_before"] if self.pending and self.lag > 0 else p
            used = dict(self.used)
            if self.pending and self.lag > 0 and self.pending["kind"] == "service":
                used[self.pending["service"]] = False
            return {
                "screen": "main", "label": "相談", "p": shown_p, "exit": EXIT, "exchange": EXCHANGE, "banner": None,
                "upgrade": {"used": used["upgrade"], "price": self.prices["upgrade"]}, "remove": {"used": used["remove"], "price": self.prices["remove"]},
                "refreshes": self.refreshes, "refresh": REFRESH_BOX if self.refreshes > 0 else None, "upgrade_box": UPGRADE_BOX, "remove_box": REMOVE_BOX,
            }
        if self.screen == "toast":
            return {"screen": "toast", "label": "相談", "p": self.p, "toast": self.toast}
        if self.screen == "list":
            cards = self.listed()
            first = self.scroll * 4
            visible = cards[first : first + 12]
            cells = [(index // 4, index % 4, [LIST_COLUMNS[index % 4], LIST_ROWS[index // 4]], tile_print(card["name"])) for index, card in enumerate(visible)]
            selected = self.selected["name"] if self.selected else None
            return {
                "screen": "list", "label": "強化" if self.service == "upgrade" else "削除", "service": self.service, "action": ACTION,
                "action_price": self.prices[self.service], "cancel": CANCEL, "selected": selected, "selected_after": None,
                "rows": list(LIST_ROWS[: (len(visible) + 3) // 4]), "cells": cells, "p": None,
            }
        if self.screen == "dialog":
            name = self.dialog["name"]
            if self.fault == "dialog_other" and not self.misnamed:
                name = "まちがいカード"
            return {"screen": "service_dialog", "service": self.service, "confirm": CONFIRM, "cancel": CANCEL, "p": None,
                    "dialog": {"action": self.service, "name": name, "before": self.p, "after": self.p - self.prices[self.service]}}
        return {"screen": "unknown", "label": ""}

    # ---------------------------------------------------------------- 点击

    def act(self, answer):
        """应用一个答复；返回是否真的发出了输入（not_dispatched 故障让第一次付款点击没有发出）。"""
        choice = answer.get("choice")
        if self.pending and self.lag > 0:
            self.lag -= 1
        if choice in ("wait", "done", "stop"):
            return False
        if choice == "scroll_down":
            if self.screen == "list" and (self.scroll + 3) * 4 < len(self.listed()):
                self.scroll += 2
            return True
        if choice == "scroll_up":
            if self.screen == "list":
                self.scroll = max(0, self.scroll - 2)
            return True
        if choice != "tap":
            return False
        x, y = answer["x"], answer["y"]
        if self.screen == "main":
            if inside(EXIT, x, y):
                self.left = True
            elif inside(UPGRADE_BOX, x, y) and not self.used["upgrade"]:
                self.screen, self.service, self.selected, self.scroll = "list", "upgrade", None, 0
            elif inside(REMOVE_BOX, x, y) and not self.used["remove"]:
                self.screen, self.service, self.selected, self.scroll = "list", "remove", None, 0
            elif inside(REFRESH_BOX, x, y) and self.refreshes > 0:
                self.refreshes -= 1
                self.used = {"upgrade": False, "remove": False}
                self.payments.append(("refresh", None, 0))
            return True
        if self.screen == "toast":
            if inside(TOAST_BAND, x, y):
                self.screen, self.toast = "main", None
            return True
        if self.screen == "list":
            if inside(CANCEL, x, y, 20):
                self.screen = "main"
                return True
            if inside(ACTION, x, y, 30):
                if self.selected and not (self.service == "upgrade" and self.selected["upgraded"]):
                    self.screen, self.dialog = "dialog", {"name": self.selected["name"]}
                return True
            cards = self.listed()
            for index, card in enumerate(cards[self.scroll * 4 : self.scroll * 4 + 12]):
                cx, cy = LIST_COLUMNS[index % 4], LIST_ROWS[index // 4]
                if abs(cx - x) <= 50 and abs(cy - y) <= 50:
                    self.selected = card
            return True
        if self.screen == "dialog":
            if inside(CANCEL, x, y, 20):
                self.misnamed = True
                self.screen = "list"
                return True
            if inside(CONFIRM, x, y, 30):
                if self.fault == "not_dispatched" and not self.dropped:
                    self.dropped = True
                    return False
                price = self.prices[self.service]
                card = self.selected
                verb = "強化" if self.service == "upgrade" else "削除"
                if self.fault == "wrong_target" and not self.wronged:
                    self.wronged = True
                    other = other_card(self.deck, card["name"], self.service == "upgrade")
                    card = next((c for c in self.deck if c["name"] == other), card)
                self.payments.append((self.service, card["name"], price))
                if self.fault == "payment_lost":
                    # 付款画面停住：P 与按钮都不变（证据迟迟不来）
                    self.screen = "main"
                    return True
                before = self.p
                self.p -= price
                self.used[self.service] = True
                self.prices[self.service] = next_price(price)
                if self.service == "upgrade":
                    card["name"], card["upgraded"] = card["name"] + "+", True
                else:
                    self.deck.remove(card)
                    self.order = [index if index < len(self.deck) else index for index in range(len(self.deck))]
                if self.fault == "delayed_payment":
                    self.pending, self.lag = {"kind": "service", "service": self.service, "p_before": before}, 2
                if self.fault == "missing_toast":
                    self.screen = "main"
                else:
                    self.screen, self.toast = "toast", f"{card['name'].rstrip('+')}を{verb}しました"
                self.selected = None
            return True
        return False


class CustomizeModel:
    def __init__(self, case, fault="none"):
        state = case["state"]
        self.fault = fault
        self.p = state["p"]
        self.deck = [dict(card, c11n=dict(card.get("c11n") or {})) for card in state["deck"]]
        self.screen = "list"
        self.selected = None
        self.option = None
        self.toast = None
        self.payments = []
        self.left = False
        self.cards = set()
        self.exiting = False
        self.scroll = 0
        self.frames = 0
        self.dropped = False
        self.wronged = False
        self.first_view = True
        # 价格：计划给出的各选项依次的价格，此外每级 +30
        self.prices = {}
        for op in (case.get("plan") or {}).get("ops") or []:
            if op["op"] == "customize":
                self.prices.setdefault((op["card"], op["option"]), []).append(op["price"])
        first = first_op(case, ("customize",))
        if first and fault == "price_changed":
            planned = self.prices[(first["card"], first["option"])]
            planned[0] += 30
        if first and fault == "sold_out":
            card = next((c for c in self.deck if c["name"] == first["card"]), None)
            if card is not None:
                card["c11n"][first["option"]] = 3
        rng = random.Random(case["session"])
        self.order = list(range(len(self.deck)))
        rng.shuffle(self.order)

    def price(self, card, option):
        planned = self.prices.get((card["name"], option))
        level = card["c11n"].get(option, 0)
        start = card.get("_start", {}).get(option, level)
        index = level - start
        if planned and index < len(planned):
            return planned[index]
        return (planned[-1] if planned else 50) + 30 * (index - (len(planned) - 1 if planned else 0))

    def capped(self, card, option):
        limit = card.get("limit")
        total = sum(card["c11n"].values())
        return (limit is not None and total >= limit) or card["c11n"].get(option, 0) >= 3

    def visible(self):
        cards = [self.deck[index] for index in self.order]
        return cards[self.scroll * 4 : self.scroll * 4 + 8]

    def reading(self):
        self.frames += 1
        if self.left:
            return {"screen": "left", "label": "中間まで"}
        cards_left = 2 - len(self.cards)
        if self.screen == "end_dialog":
            return {"screen": "end_dialog", "confirm": END_CONFIRM, "cancel": END_CANCEL}
        if self.screen == "toast":
            return {"screen": "toast", "label": "特別指導", "p": self.p, "toast": self.toast}
        if self.screen in ("list", "list_selected"):
            cells = [(index // 4, index % 4, [CUSTOM_COLUMNS[index % 4], CUSTOM_ROWS[index // 4]], tile_print(card["name"])) for index, card in enumerate(self.visible())]
            out = {"screen": self.screen, "label": "特別指導", "p": self.p, "cards_left": cards_left, "exit": C_EXIT, "customize": C_CUSTOMIZE,
                   "rows": list(CUSTOM_ROWS), "cells": cells}
            if self.screen == "list_selected":
                out["card"] = self.selected["name"]
                out["menu"] = [{"label": option, "price": self.price(self.selected, option), "box": [60 + 240 * index, 512, 150, 29]}
                               for index, option in enumerate(self.selected.get("options") or [])]
            return out
        if self.screen == "preview":
            card = self.selected
            options = [{"label": option, "price": self.price(card, option), "left": None if self.capped(card, option) else 1, "capped": self.capped(card, option)}
                       for option in card.get("options") or []]
            cost = options[self.option]["price"] if self.option is not None else None
            return {"screen": "preview", "label": "特別指導", "p": self.p, "card": card["name"], "options": options, "cost": cost,
                    "selected": self.option, "total_left": None, "cards_left": None, "execute": C_EXECUTE, "back": C_BACK}
        return {"screen": "unknown"}

    def candidates(self):
        """特别指导处理器在这一画面上给出的候选（与 agent/custom/action/produce.py 的 ProduceCustomizeExternal 一致）。"""
        if self.screen == "end_dialog":
            ids = [{"id": "dialog_cancel", "box": END_CANCEL}]
            if self.exiting:
                ids.append({"id": "dialog_confirm", "box": END_CONFIRM})
            return ids + [{"id": "wait"}, {"id": "stop"}]
        ids = [{"id": "tap_grid", "box": [40, 625, 640, 365]}, {"id": "scroll_down"}, {"id": "scroll_up"}]
        if self.screen == "preview":
            ids += [{"id": f"option_{index + 1}", "box": [OPTION_LEFT[index] + 5, 805, OPTION_WIDTH - 10, 70]} for index, _ in enumerate(self.selected.get("options") or [])]
        if self.screen == "list_selected":
            ids += [{"id": f"option_{index + 1}", "box": [60 + 240 * index, 497, 180, 59]} for index, _ in enumerate(self.selected.get("options") or [])]
        ids += [{"id": "customize", "box": C_CUSTOMIZE}, {"id": "execute", "box": C_EXECUTE}, {"id": "back", "box": C_BACK}, {"id": "wait"}, {"id": "stop"}]
        ids.append({"id": "dismiss", "box": [330, 970, 60, 30]} if self.screen == "toast" else {"id": "finish", "box": C_EXIT})
        return ids

    def act(self, answer):
        choice = answer.get("choice")
        if choice in ("wait", "done", "stop", None):
            return False
        if choice == "dialog_confirm" and self.screen == "end_dialog":
            self.left = True
            return True
        if choice == "dialog_cancel":
            self.screen, self.exiting = "list", False
            return True
        if choice == "finish" and self.screen in ("list", "list_selected", "preview"):
            self.screen, self.exiting = "end_dialog", True
            return True
        if choice == "dismiss" and self.screen == "toast":
            self.screen = "preview"
            return True
        if choice == "scroll_down":
            if (self.scroll + 2) * 4 < len(self.deck):
                self.scroll += 1
            return True
        if choice == "scroll_up":
            self.scroll = max(0, self.scroll - 1)
            return True
        if choice == "tap_grid" and self.screen in ("list", "list_selected"):
            x, y = answer["x"], answer["y"]
            for index, card in enumerate(self.visible()):
                if abs(CUSTOM_COLUMNS[index % 4] - x) <= 60 and abs(CUSTOM_ROWS[index // 4] - y) <= 60:
                    self.selected, self.screen, self.option = card, "list_selected", None
                    card.setdefault("_start", dict(card["c11n"]))
            return True
        if choice == "customize" and self.screen == "list_selected":
            self.screen, self.option = "preview", None
            return True
        if choice.startswith("option_") and self.screen in ("list_selected", "preview"):
            index = int(choice.split("_")[1]) - 1
            if index < len(self.selected.get("options") or []) and not self.capped(self.selected, self.selected["options"][index]):
                self.screen, self.option = "preview", index
            return True
        if choice == "back" and self.screen == "preview":
            self.screen = "list_selected"
            return True
        if choice == "execute" and self.screen == "preview" and self.option is not None:
            if self.fault == "not_dispatched" and not self.dropped:
                self.dropped = True
                return False
            card = self.selected
            option = card["options"][self.option]
            price = self.price(card, option)
            if self.fault == "wrong_target" and not self.wronged:
                # 游戏把这次改造记在另一张卡上：提示条点名那张卡，P 照扣，选中的卡不变
                self.wronged = True
                other = other_card(self.deck, card["name"])
                if other is not None:
                    self.payments.append(("customize", other, option, price))
                    self.p -= price
                    self.screen, self.toast, self.option = "toast", f"{other}をカスタマイズしました", None
                    return True
            self.payments.append(("customize", card["name"], option, price))
            self.p -= price
            card["c11n"][option] = card["c11n"].get(option, 0) + 1
            self.cards.add(card["name"])
            self.screen, self.toast, self.option = "toast", f"{card['name']}をカスタマイズしました", None
            return True
        return False


# ---------------------------------------------------------------- 预期（只按计划与规则写出）


def oracle(case, fault="none"):
    """
    按计划与规则写出的预期：{"ops": {id: done|skipped}, "payments": [按顺序的 (种类, 卡, 价格)], "p": 最终 P, "end": "done"|"stop"}。
    相谈：前置未完成、按钮交換済、copies 为 unknown 的删除、卡不在列表、确认框点名别的卡（第一次）、付款算法不满足：跳过；
    刷新：剩余次数 ≥ 1 且其后有付得起的服务（假设刷新已做）。特别指导：copies 为 unknown、超过两张卡、选项封顶：跳过。
    payment_lost：第一次付款之后停止。
    """
    plan = case.get("plan") or {}
    ops = plan.get("ops") or []
    state = case["state"]
    status, payments = {}, []
    if case["kind"] == "consult":
        p = state["p"]
        prices = dict(state["prices"])
        used = {"upgrade": False, "remove": False}
        shown = case.get("shown") or {}
        for key in ("upgrade", "remove"):
            if (shown.get(key) or {}).get("used"):
                used[key] = True
        if fault == "reentered_used":
            used = {"upgrade": True, "remove": True}
        changed = first_service_of(case)
        if fault == "sold_out" and changed:
            used[changed] = True
        if fault == "price_changed" and changed:
            prices[changed] = next_price(prices[changed])
        refreshes = 0 if fault == "no_refresh_button" else state.get("refreshes", 0)
        names = [card["name"] for card in state["deck"]]
        first_service = next((op["id"] for op in ops if op["op"] in ("upgrade", "delete")), None)
        absent = next((op["card"].rstrip("+") for op in ops if op["op"] in ("upgrade", "delete")), None) if fault == "card_absent" else None
        for op in ops:
            if any(status.get(dep) != "done" for dep in op.get("after") or []):
                status[op["id"]] = "skipped"
                continue
            keep = op.get("keep") or 0
            if op["op"] == "refresh":
                after = [o for o in ops if op["id"] in (o.get("after") or [])]
                affordable = [o for o in after if (o.get("spendMin") is None or p - keep >= o["spendMin"]) and p - (o.get("price") or 0) >= keep]
                if refreshes >= 1 and affordable:
                    if fault == "crash_before_tap" and not payments:
                        return crashed(status, payments, p, op, ops)
                    status[op["id"]] = "done"
                    refreshes -= 1
                    used = {"upgrade": False, "remove": False}
                    payments.append(("refresh", None, 0))
                else:
                    status[op["id"]] = "skipped"
                continue
            service = "upgrade" if op["op"] == "upgrade" else "remove"
            price = prices[service]
            plain = op["card"].rstrip("+")
            present = any(name == op["card"] for name in names) if op["op"] == "delete" else any(name == plain for name in names)
            if used[service] or (op["op"] == "delete" and (op.get("target") or {}).get("copies") == "unknown") or not present or plain == absent:
                status[op["id"]] = "skipped"
                continue
            if fault == "dialog_other" and op["id"] == first_service:
                status[op["id"]] = "skipped"
                continue
            if (op.get("spendMin") is not None and p - keep < op["spendMin"]) or p - price < keep:
                status[op["id"]] = "skipped"
                continue
            # 价格高于计划的：跳过（低于计划的照付，NO_LLM.md §12 #14）
            if op.get("price") is not None and price > op["price"]:
                status[op["id"]] = "skipped"
                continue
            if fault == "crash_before_tap" and not payments:
                return crashed(status, payments, p, op, ops)
            if fault == "wrong_target" and not any(item[0] != "refresh" for item in payments):
                other = other_card(state["deck"], op["card"], service == "upgrade")
                if other is not None:
                    payments.append((service, other, price))
                    return crashed(status, payments, p - price, op, ops)
            payments.append((service, op["card"], price))
            if fault == "payment_lost":
                # 付款之后证据迟迟不来：停止；其后的操作都没有做到（todo）
                status[op["id"]] = "unresolved"
                for later in ops:
                    status.setdefault(later["id"], "todo")
                return {"ops": status, "payments": payments, "p": p, "end": "stop"}
            status[op["id"]] = "done"
            p -= price
            used[service] = True
            prices[service] = next_price(price)
            if op["op"] == "upgrade":
                names[names.index(plain)] = plain + "+"
            else:
                names.remove(op["card"])
        return {"ops": status, "payments": payments, "p": p, "end": "done"}
    p = state["p"]
    cards = set()
    # 售罄与价格变了改的是游戏一侧（模型的初始状态），按同一改动算
    model = CustomizeModel(case, fault if fault in ("sold_out", "price_changed") else "none")
    for op in ops:
        target = op.get("target") or {}
        name, option = op["card"], op["option"]
        card = next((c for c in model.deck if c["name"] == name), None)
        if target.get("copies") == "unknown" or card is None or (len(cards) >= 2 and name not in cards):
            status[op["id"]] = "skipped"
            continue
        card.setdefault("_start", dict(card["c11n"]))
        if option not in (card.get("options") or []) or model.capped(card, option):
            status[op["id"]] = "skipped"
            continue
        price = model.price(card, option)
        if price != op["price"] or p - price < (op.get("keep") or 0):
            status[op["id"]] = "skipped"
            continue
        if fault == "crash_before_tap" and not payments:
            return crashed(status, payments, p, op, ops)
        if fault == "wrong_target" and not payments:
            other = other_card(state["deck"], name)
            if other is not None:
                payments.append(("customize", other, option, price))
                return crashed(status, payments, p - price, op, ops)
        payments.append(("customize", name, option, price))
        status[op["id"]] = "done"
        p -= price
        card["c11n"][option] = card["c11n"].get(option, 0) + 1
        cards.add(name)
    return {"ops": status, "payments": payments, "p": p, "end": "done"}


def crashed(status, payments, p, op, ops):
    """
    crash_before_tap：第一次付款的点击没有发出，Agent 与决策者都重启，没有回执。决策者按可能已发出处理、只观察；证据不来，期限到了
    停止。wrong_target：游戏把付款用在了另一张卡上，提示条与计划不符，停止。两者都是这一操作未定，其后的都没有做（todo）。
    """
    status[op["id"]] = "unresolved"
    for later in ops:
        status.setdefault(later["id"], "todo")
    return {"ops": status, "payments": payments, "p": p, "end": "stop"}


def case_faults(case):
    """一个案例适用的故障：与其操作相关的才算（没有服务操作的访问不测付款类故障）。"""
    ops = (case.get("plan") or {}).get("ops") or []
    kinds = {op["op"] for op in ops}
    if case["kind"] == "customize":
        extra = ["sold_out", "price_changed", "crash_unlogged", "crash_before_tap", "wrong_target"]
        return ["none", "duplicate_frames", "not_dispatched", "restart"] + extra if "customize" in kinds else ["none"]
    faults = ["none", "p_misread", "duplicate_frames", "reentered_used"]
    if kinds & {"upgrade", "delete"}:
        faults += ["card_absent", "dialog_other", "delayed_payment", "missing_toast", "not_dispatched", "restart", "payment_lost",
                   "sold_out", "price_changed", "wrong_target"]
    if kinds & {"upgrade", "delete", "refresh"}:
        faults += ["crash_unlogged", "crash_before_tap"]
    if "refresh" in kinds:
        faults.append("no_refresh_button")
    return faults


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
