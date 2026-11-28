"""MaaFramework 培育动作入口及奖励领取适配。"""

import time
import unicodedata

import numpy as np
from utils import logger
from produce.battle import ProduceCardsAuto
from produce.events import ProduceChooseEventAuto, ProduceChooseEventBase, ProduceChooseNIAEventAuto
from produce.console import policy_name
from produce.decider import ExternalDecider, GUARD_REFUSALS, LAST_LOOP, STOP, guarded_swipe, guarded_tap, run_interactive, stop_task
from produce.options import ProduceKeepDrinkAuto, ProduceChooseWorkAuto, ProduceChooseMirrorAuto, ProduceChooseOptionsAuto
from produce.rewards import (
    LEGEND_TAKE_BUTTON,
    LEGEND_TITLE_ROI,
    OFFER_CHANGE_ROI,
    RewardPreview,
    reward_layout,
    button_enabled,
    legend_pick_layout,
    offer_icons_changed,
    offer_change_buttons,
)
from produce.sessions import SESSIONS
from maa.custom_action import CustomAction
from maa.agent.agent_server import AgentServer
from maa.custom_recognition import CustomRecognition

__all__ = [
    "ProduceChooseEventBase", "ProduceChooseEventAuto", "ProduceChooseNIAEventAuto", "ProduceCardsAuto",
    "ProduceChooseWorkAuto", "ProduceChooseOptionsAuto", "ProduceChooseMirrorAuto", "ProduceKeepDrinkAuto", "ProduceRewardConfirm",
    "ProduceRewardExternalReady", "ProduceChooseRewardExternal", "ProduceCustomizeExternalReady", "ProduceCustomizeExternal",
    "ProduceConsultExternal", "ProduceConsultStrictReady", "ProduceDeckEditExternalReady", "ProduceDeckEditExternal", "ProduceLegendPick",
    "ProduceSkipShowAuto",
]


@AgentServer.custom_action("ProduceSkipShowAuto")
class ProduceSkipShowAuto(CustomAction):
    """按固定坐标尝试右上角两次、左上角一次，并限制点击在当前画面内（v1.5.3）。"""

    def run(self, context, argv):
        for target_x, target_y in ((1192, 80), (1192, 80), (20, 20)):
            image = context.tasker.controller.post_screencap().wait().get()
            if image is None or image.size == 0:
                return False
            height, width = image.shape[:2]
            if height >= width:
                # 演出已结束或尚在切屏，交还流水线判断，避免点击结算页面。
                return True

            x = max(0, min(width - 1, target_x))
            y = max(0, min(height - 1, target_y))
            if not context.tasker.controller.post_click(x, y).wait().succeeded:
                return False
            time.sleep(0.3)

        return True


@AgentServer.custom_action("ProduceConsultExternal")
class ProduceConsultExternal(CustomAction):
    """
    相谈（购买技能卡/饮料、强化、删除等）：逐步把当前画面交给外部决策者，按答复点击，直到其回到行动选择画面。

    点击只允许落在安全区域：画面中部与底部操作按钮带；顶部状态栏与最底部菜单栏（可进入放弃培育等菜单）不可点击。
    """

    def run(self, context, argv):
        decider = ExternalDecider.load()
        if not decider:
            return True
        # 最后一次相谈要强化、购买、刷新后再强化和购买：50 步不够（2026-10-29 第 50 步时还剩 583 P）；严格模式（规则决策者）下
        # 找卡逐格点选，步数由决策者的预算管（GHL 的 docs/maagakumasu/NO_LLM.md §5.5：200 步），这里放宽到 210
        return run_interactive(
            context, decider, "consult", is_done=lambda image: False,
            session_key=f"consult-{time.strftime('%Y%m%d-%H%M%S')}", screen_info={"type": "consult"}, max_steps=210 if decider.strict else 80,
        )


DECK_EDIT_ICONS = {
    "strengthen": "produce/strengthen_icon.png",
    "delete": "produce/delete_icon.png",
    "copy": "produce/copy_icon.png",
    "exchange": "produce/exchange_icon.png",
}


def deck_edit_type(context, image):
    """按左上角图标识别卡牌强化/删除/复制/变换画面，返回类型或 None。"""
    for kind, template in DECK_EDIT_ICONS.items():
        detail = context.run_recognition(
            "ProduceDeckEditIcon", image,
            pipeline_override={"ProduceDeckEditIcon": {"recognition": "TemplateMatch", "roi": [0, 28, 182, 58], "template": template}},
        )
        if detail and detail.hit:
            return kind
    return None


@AgentServer.custom_recognition("ProduceConsultStrictReady")
class ProduceConsultStrictReady(CustomRecognition):
    """
    严格模式（规则决策者，--no-llm）下主循环遇到相谈画面时命中，交给 ProduceConsultExternal，而不是原有的商店节点
    （ProduceShoppingFlag 之后的 ProduceShoppingBuySale、ProduceShoppingBuy、ProduceShoppingDecide 会按模板购买）。
    相谈通常经事件进入；中途停止后重新启动、处理提前结束等情况下主循环会直接看到相谈画面（GHL 的 docs/maagakumasu/NO_LLM.md §15）。
    非严格模式不命中，原有流程不变。
    """

    def analyze(self, context, argv):
        decider = ExternalDecider.load()
        if not decider or not decider.strict or not decider.handles("consult"):
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "非严格模式"})
        flag = context.run_recognition("ProduceShoppingFlag", argv.image)
        if not (flag and flag.hit):
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "非相谈画面"})
        return CustomRecognition.AnalyzeResult(box=[0, 0, 1, 1], detail={"detail": "相谈（严格模式）"})


@AgentServer.custom_recognition("ProduceDeckEditExternalReady")
class ProduceDeckEditExternalReady(CustomRecognition):
    """外部决策启用（deck_edit）且处于卡牌强化/删除/复制/变换画面时命中，否则交给原有的固定位置节点。"""

    def analyze(self, context, argv):
        decider = ExternalDecider.load()
        if not decider or not decider.handles("deck_edit"):
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "外部决策未启用"})
        kind = deck_edit_type(context, argv.image)
        if not kind:
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "非卡牌编辑画面"})
        return CustomRecognition.AnalyzeResult(box=[0, 28, 182, 58], detail={"detail": kind})


@AgentServer.custom_action("ProduceDeckEditExternal")
class ProduceDeckEditExternal(CustomAction):
    """
    卡牌强化/删除/复制/变换：由外部决策者逐步选择目标卡并确认，画面左上角图标消失即视为完成。

    决策者未完成时回退原有的 ProduceChooseStrengthenFlag / ProduceChooseDeleteFlag 固定位置流程，避免主循环反复进入本节点。
    """

    def run(self, context, argv):
        decider = ExternalDecider.load()
        image = context.tasker.controller.post_screencap().wait().get()
        kind = deck_edit_type(context, image)
        if not decider or not kind:
            return True
        # 严格模式下步数由决策者的预算管（60 步），这里放宽到 65
        finished = run_interactive(
            context, decider, "deck_edit", is_done=lambda frame: deck_edit_type(context, frame) is None,
            session_key=f"deck-edit-{time.strftime('%Y%m%d-%H%M%S')}", screen_info={"type": kind}, max_steps=65 if decider.strict else 50,
        )
        if not finished:
            return False
        if deck_edit_type(context, context.tasker.controller.post_screencap().wait().get()):
            if LAST_LOOP["strict"] or getattr(decider, "strict", False):
                # 规则决策者（--no-llm）不用固定位置的流程：决策者说完成而画面仍是卡牌编辑，停止任务等人处理
                return stop_task(context, decider, "deck_edit", None, "卡牌编辑画面仍在，决策者却已答完成")
            logger.info("卡牌编辑未由决策者完成，改用原有流程")
            context.run_task("ProduceChooseStrengthenFlag" if kind == "strengthen" else "ProduceChooseDeleteFlag")
        return True


@AgentServer.custom_recognition("ProduceCustomizeExternalReady")
class ProduceCustomizeExternalReady(CustomRecognition):
    """
    外部决策启用（customize）时命中特别指导画面，包括被弹窗或面板盖住时（主循环在通用按钮节点之前经此进入，
    弹窗与面板都由 ProduceCustomizeExternal 处理）；否则交给原有的「终了」节点。
    """

    def analyze(self, context, argv):
        decider = ExternalDecider.load()
        if not decider or not decider.handles("customize"):
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "外部决策未启用"})
        if ProduceCustomizeExternal.guide_state(context, argv.image) == "left":
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "非特别指导画面"})
        return CustomRecognition.AnalyzeResult(box=[0, 0, 1, 1], detail={"detail": "特别指导自定义"})


@AgentServer.custom_action("ProduceCustomizeExternal")
class ProduceCustomizeExternal(CustomAction):
    """
    特别指导的卡牌自定义：逐步把当前画面与一组受限操作交给外部决策者，直到画面离开特别指导。

    可选操作只有：在卡牌网格内点选（选中卡牌，不消耗 P 点）、滚动网格、点选自定义选项、カスタマイズ、
    実行する（消耗 P 点）、一覧に戻る、等待与结束（由本动作点击「終了」）；「…をカスタマイズしました」提示遮住「終了」时改为点掉提示。
    左侧为「キャンセル」的弹窗（P 点有剩余时「終了」的确认框、误开的 P 饮料详情等）打开时只提供弹窗左右两个按钮与等待：
    弹窗按钮与最底部菜单栏同高，网格点选够不到；主循环的通用按钮节点按得分会点「キャンセル」，弹窗淡出时还会再点一次、
    落到底部菜单栏（2026-10-23 两次实机），因此弹窗都由本动作处理。被面板（例如误开的履历）盖住时不问决策者，点面板底部正中的「×」。
    弹窗的右侧按钮只在本动作按过「終了」之后、且弹窗不是 P 饮料详情（右侧为「使う」）时提供，其余弹窗只能关闭。
    没有有效答复时按 fallback 处理：能确认的弹窗确认、其余关闭；「終了」可见则结束，被提示遮住则点掉提示。
    面板关不掉时交还主循环；主循环会立刻再进来，累计三轮仍关不掉就让任务失败，等人处理。
    决策步数用完或三次没有有效答复（超时、无效选项或网格外坐标）后不再询问，按同样的 fallback 离开特别指导，
    不把未处理的弹窗或提示交还主循环。
    """

    GRID = [40, 625, 640, 365]
    MENU_ROIS = ([30, 470, 660, 130], [30, 775, 660, 140])
    BUTTONS = {"customize": [235, 1050, 250, 70], "execute": [372, 1050, 252, 70], "back": [90, 1050, 252, 70]}
    # 「…をカスタマイズしました」提示条的上部（提示条约在 y 945–1115，遮住「終了」）；列表画面此处为空白
    DISMISS = [330, 970, 60, 30]
    # 弹窗左下的「キャンセル」；弹窗居中，右侧按钮与之左右对称
    DIALOG_CANCEL = {"recognition": "TemplateMatch", "roi": [40, 1000, 400, 270], "template": "cancel.png", "threshold": 0.9}
    # 左上角的特别指导标题（模板与 ProduceGuideScreen 相同）：特别指导画面本身得分 ≥ 0.85；被弹窗模糊或被面板盖住时约 0.57–0.68；
    # 其余画面（含相谈）不超过约 0.43（两次实机的全部请求截图），以 0.5 为界判断是否仍在特别指导
    GUIDE_HEADER = {"recognition": "TemplateMatch", "roi": [0, 0, 260, 170], "template": "produce/guide_header.png", "threshold": 0.5}
    GUIDE_CLEAR = 0.85
    # 盖住特别指导的面板（例如底部菜单栏误开的履历）底部正中的圆形「×」
    OVERLAY_CLOSE = {
        "recognition": "TemplateMatch", "roi": [280, 1080, 160, 160], "template": "produce/round_close_button.png", "threshold": 0.7
    }
    # 关不掉的面板：每次进入试 OVERLAY_TRIES 次后交还主循环，主循环会立刻再进来；累计 OVERLAY_ROUNDS 次后让任务失败，等人处理
    OVERLAY_TRIES, OVERLAY_ROUNDS = 5, 3
    _overlay_rounds = 0
    # P 饮料详情的标题「Pドリンク詳細」：右侧按钮是「使う」，这种弹窗只能关闭
    DRINK_DETAIL = {"recognition": "OCR", "roi": [20, 760, 680, 200], "expected": ["ドリンク"]}
    MAX_STEPS, LEAVE_STEPS = 40, 15
    STEP_DELAY = 1.5
    SETTLE_S, SETTLE_POLL = 6.0, 0.5
    # 各按钮处应读到的文字（点击守卫 guard.py 读到才点击）；选项、网格与提示条只查禁止的文字
    EXPECT = {"finish": "終了", "customize": "カスタマイズ", "execute": "実行", "back": "一覧", "dialog_cancel": "キャンセル", "dialog_confirm": "終了"}
    # 严格模式下离开特别指导之后的确认请求的候选
    LEFT_CANDIDATES = [
        {"id": "done", "label": "已离开特别指导，访问结束", "box": [0, 0, 0, 0]},
        {"id": "wait", "label": "等待画面变化", "box": [0, 0, 0, 0]},
        {"id": "stop", "label": "停止任务、等人处理", "box": [0, 0, 0, 0]},
    ]
    # 守卫用的识别（测试替身）；None 时经 MaaFramework 识别
    ocr = None

    def run(self, context, argv):
        decider = ExternalDecider.load()
        if not decider:
            return True
        session_key = f"customize-{time.strftime('%Y%m%d-%H%M%S')}"
        invalid, exiting, leaving, overlays, asked = 0, False, False, 0, 0
        # 严格模式（规则决策者）从访问一开始就生效：没有有效答复时不执行 fallback，上限时停止任务
        strict = bool(getattr(decider, "strict", False))
        self._refused, self._decider = 0, decider
        # 严格模式下步数由决策者的预算管（120 步），这里放宽
        max_steps = 130 if strict else self.MAX_STEPS
        for step in range(max_steps + self.LEAVE_STEPS):
            if context.tasker.stopping or STOP["latched"]:
                return False
            image = context.tasker.controller.post_screencap().wait().get()
            # 弹窗会模糊左上角的特别指导标题，先认弹窗再看标题
            dialog = self._dialog(context, image)
            state = None if dialog else self.guide_state(context, image)
            if state == "left":
                if not (strict and asked):
                    return True
                # 严格模式：画面离开特别指导之后再问决策者一次（它独立读这一帧），由它答 done 结束访问（--stop-after 在此停止任务），
                # 答 wait 再看下一帧；不交还原有流程（GHL 的 docs/maagakumasu/NO_LLM.md §15）
                chosen = decider.ask(
                    "customize", image, self.LEFT_CANDIDATES, fallback="done",
                    context={"session_key": session_key, "step": asked}, stopping=lambda: context.tasker.stopping,
                )
                asked += 1
                if context.tasker.stopping:
                    return False
                if chosen and chosen["id"] == "stop":
                    return stop_task(context, decider, "customize", chosen.get("request_id"), chosen.get("reason") or "决策者要求停止")
                if chosen and chosen["id"] == "done":
                    return True
                if chosen is None:
                    invalid += 1
                    if invalid >= 3:
                        return stop_task(context, decider, "customize", None, "严格模式：离开特别指导之后三次没有有效答复")
                elif hasattr(decider, "record_receipt"):
                    decider.record_receipt(chosen.get("request_id"), chosen["id"], False, None, "no input")
                time.sleep(self.STEP_DELAY)
                continue
            if state == "screen":
                ProduceCustomizeExternal._overlay_rounds = 0
            if state == "overlay":
                # 盖住特别指导的面板不问决策者，点它底部正中的「×」；关不掉时交还主循环，累计多次后让任务失败
                close = self._overlay_close(context, image)
                if close:
                    logger.warning(f"自定义：关闭盖住特别指导的面板 {close}")
                    if self._tap(context, image, None, close) == "refused" and self._refused >= GUARD_REFUSALS:
                        return stop_task(context, decider, "customize", None, f"守卫拒绝了 {self._refused} 次点击")
                    self._settle(context, lambda frame: self._dialog(context, frame) or self.guide_state(context, frame) != "overlay")
                    after = context.tasker.controller.post_screencap().wait().get()
                    if self._dialog(context, after) or self.guide_state(context, after) != "overlay":
                        # 面板已关：下一步按新画面处理（回到特别指导画面时清零），这次不算失败
                        continue
                else:
                    logger.warning("自定义：特别指导被盖住，找不到关闭按钮")
                    time.sleep(self.STEP_DELAY)
                overlays += 1
                if overlays >= self.OVERLAY_TRIES:
                    if strict:
                        # 严格模式不交还原有流程，也不只返回 False（不停止任务）：落下停止闩、写 stopped.json（NO_LLM.md §6）
                        return stop_task(context, decider, "customize", None, "严格模式：特别指导被盖住且关不掉")
                    ProduceCustomizeExternal._overlay_rounds += 1
                    if ProduceCustomizeExternal._overlay_rounds >= self.OVERLAY_ROUNDS:
                        logger.error("自定义：特别指导被盖住且关不掉，停止任务，请手动处理")
                        return False
                    return True
                continue
            exit_box = None if dialog else self._exit_button(context, image)
            if dialog:
                # 只有本动作按过「終了」之后出现、且不是 P 饮料详情的弹窗才能确认（P 饮料详情右侧是「使う」）
                confirmable = exiting and not self._drink_detail(context, image)
                candidates, fallback = self._dialog_candidates(dialog, confirmable), "dialog_confirm" if confirmable else "dialog_cancel"
            else:
                candidates, fallback = self._screen_candidates(context, image, exit_box), "finish" if exit_box else "dismiss"
            chosen = None
            if step < max_steps and invalid < 3:
                # step 数的是本次访问向决策者提出的请求（GHL 在第 0 步为访问作计划），不是循环轮次：关面板等轮次不提问
                chosen = decider.ask(
                    "customize", image, candidates, fallback=fallback,
                    context={"session_key": session_key, "step": asked}, stopping=lambda: context.tasker.stopping,
                )
                asked += 1
                if context.tasker.stopping:
                    return False
                invalid += chosen is None
                if chosen and chosen.get("strict"):
                    strict = True
                if strict and chosen is None:
                    # 严格模式（规则决策者）：没有有效答复时不执行 fallback，等待；三次后停止任务
                    if invalid >= 3:
                        return stop_task(context, decider, "customize", None, "严格模式：三次没有有效答复")
                    time.sleep(self.STEP_DELAY)
                    continue
            elif strict:
                return stop_task(context, decider, "customize", None, "严格模式：决策步数用完")
            elif not leaving:
                leaving = True
                logger.warning("自定义：决策步数用完或三次没有有效答复，不再询问，直接离开特别指导")
            chosen = chosen or next(c for c in candidates if c["id"] == fallback)
            action = chosen["id"]
            if action == "stop":
                return stop_task(context, decider, "customize", chosen.get("request_id"), chosen.get("reason") or "决策者要求停止")
            if action == "finish":
                tapped = self._tap(context, image, chosen.get("request_id"), exit_box, "finish", checks=chosen.get("checks"))
                if tapped != "tapped":
                    if self._refused >= GUARD_REFUSALS:
                        return stop_task(context, decider, "customize", chosen.get("request_id"), f"守卫拒绝了 {self._refused} 次点击")
                    time.sleep(self.SETTLE_POLL)
                    continue
                exiting = True
                # P 点有剩余时弹出确认框，否则画面直接离开特别指导
                self._settle(context, lambda frame: self._dialog(context, frame) or self.guide_state(context, frame) == "left")
                continue
            if action in ("dialog_cancel", "dialog_confirm"):
                # 答复期间弹窗可能已在关闭：只在它仍在原处时点击，以免点到弹窗下方的饮料栏；确认前再看一次不是 P 饮料详情
                fresh = context.tasker.controller.post_screencap().wait().get()
                now = self._dialog(context, fresh)
                moved = not now or max(abs(a - b) for a, b in zip(now, dialog)) > 4
                if moved or (action == "dialog_confirm" and self._drink_detail(context, fresh)):
                    logger.warning(f"自定义：弹窗已变化（{dialog} → {now}），不点击")
                    time.sleep(self.SETTLE_POLL)
                    continue
                tapped = self._tap(context, fresh, chosen.get("request_id"), chosen["box"], action, checks=chosen.get("checks"))
                if tapped != "tapped":
                    if self._refused >= GUARD_REFUSALS:
                        return stop_task(context, decider, "customize", chosen.get("request_id"), f"守卫拒绝了 {self._refused} 次点击")
                    time.sleep(self.SETTLE_POLL)
                    continue
                if action == "dialog_confirm":
                    self._settle(context, lambda frame: not self._dialog(context, frame) and self.guide_state(context, frame) == "left")
                else:
                    exiting = False
                    self._settle(context, lambda frame: not self._dialog(context, frame))
                continue
            if action == "tap_grid":
                x, y = chosen.get("point") or (None, None)
                gx, gy, gw, gh = self.GRID
                if x is None or not (gx <= x <= gx + gw and gy <= y <= gy + gh):
                    invalid += 1
                    logger.warning(f"自定义：网格坐标无效 {chosen.get('point')}")
                    continue
                tapped = self._tap(context, image, chosen.get("request_id"), None, action, point=(x, y), checks=chosen.get("checks"))
            elif action in ("scroll_down", "scroll_up"):
                # 经停止闩与答复的 checks，写回执（与其余输入一样；严格模式下决策者按回执判断滚动是否发出）
                begin, end = (900, 700) if action == "scroll_down" else (700, 900)
                swiped = guarded_swipe(context, decider, "customize", chosen.get("request_id"), (360, begin), (360, end), choice=action,
                                       checks=chosen.get("checks"), ocr=self.ocr)
                if not swiped:
                    self._refused = getattr(self, "_refused", 0) + 1
                tapped = "tapped" if swiped else "refused"
            elif action == "wait":
                time.sleep(1.0)
                tapped = "tapped"
            else:
                tapped = self._tap(context, image, chosen.get("request_id"), chosen["box"], action, checks=chosen.get("checks"))
            if tapped == "refused" and (STOP["latched"] or self._refused >= GUARD_REFUSALS):
                return stop_task(context, decider, "customize", chosen.get("request_id"), f"守卫拒绝了 {self._refused} 次点击")
            time.sleep(self.STEP_DELAY)
        if strict:
            return stop_task(context, decider, "customize", None, "严格模式：未能离开特别指导")
        logger.warning("自定义：未能离开特别指导，交还主循环")
        return True

    def _screen_candidates(self, context, image, exit_box):
        """
        特别指导画面（无弹窗）的候选：网格点选与滚动、自定义选项、底部按钮、等待，
        以及「終了」可见时结束、被提示遮住时点掉提示。
        """
        candidates = [
            {"id": "tap_grid", "label": "点选卡牌网格中的一张卡（答复须给出 x、y，限网格区域内；只选中，不消耗 P 点）", "box": self.GRID},
            {"id": "scroll_down", "label": "向下滚动卡牌网格", "box": self.GRID},
            {"id": "scroll_up", "label": "向上滚动卡牌网格", "box": self.GRID},
        ]
        candidates += self._menu_options(context, image)
        candidates += [
            {"id": "customize", "label": "カスタマイズ（进入确认画面）", "box": self.BUTTONS["customize"]},
            {"id": "execute", "label": "実行する（确认执行，消耗 P 点）", "box": self.BUTTONS["execute"]},
            {"id": "back", "label": "一覧に戻る（取消并返回列表）", "box": self.BUTTONS["back"]},
            {"id": "wait", "label": "等待画面变化", "box": [0, 0, 0, 0]},
            {"id": "stop", "label": "停止任务、等人处理（未知画面等）", "box": [0, 0, 0, 0]},
        ]
        if exit_box:
            return candidates + [{"id": "finish", "label": "结束特别指导（按「終了」；P 点有剩余时游戏会弹出确认框）", "box": list(exit_box)}]
        return candidates + [{"id": "dismiss", "label": "点掉画面下方遮住「終了」的提示（「…をカスタマイズしました」）", "box": self.DISMISS}]

    @staticmethod
    def _dialog_candidates(cancel, confirmable):
        """弹窗打开时只有「キャンセル」与等待；按过「終了」后的确认框另有右侧按钮。"""
        x, y, w, h = cancel
        candidates = [{"id": "dialog_cancel", "label": "弹窗左侧的「キャンセル」（关闭弹窗，例如误开的 P 饮料详情）", "box": list(cancel)}]
        if confirmable:
            candidates.append({"id": "dialog_confirm", "label": "弹窗右侧的按钮（确认结束特别指导）", "box": [720 - x - w, y, w, h]})
        return candidates + [
            {"id": "wait", "label": "等待画面变化", "box": [0, 0, 0, 0]},
            {"id": "stop", "label": "停止任务、等人处理（未知画面等）", "box": [0, 0, 0, 0]},
        ]

    def _drink_detail(self, context, image):
        """弹窗是 P 饮料详情（标题「Pドリンク詳細」）。"""
        detail = context.run_recognition(
            "ProduceCustomizeDrinkDetail", image, pipeline_override={"ProduceCustomizeDrinkDetail": self.DRINK_DETAIL}
        )
        return bool(detail and detail.hit)

    def _dialog(self, context, image):
        """左侧为「キャンセル」的弹窗打开时返回该按钮的框，否则返回 None。"""
        detail = context.run_recognition("ProduceCustomizeDialog", image, pipeline_override={"ProduceCustomizeDialog": self.DIALOG_CANCEL})
        return list(detail.box) if detail and detail.hit else None

    @classmethod
    def guide_state(cls, context, image):
        """"screen"：特别指导画面；"overlay"：仍在特别指导，但被弹窗或面板盖住；"left"：已离开特别指导。"""
        detail = context.run_recognition(
            "ProduceCustomizeGuideHeader", image, pipeline_override={"ProduceCustomizeGuideHeader": cls.GUIDE_HEADER}
        )
        score = max((r.score for r in (detail.all_results if detail else [])), default=0.0)
        return "screen" if score >= cls.GUIDE_CLEAR else "overlay" if score >= cls.GUIDE_HEADER["threshold"] else "left"

    def _overlay_close(self, context, image):
        """盖住特别指导的面板底部正中的「×」，没有时返回 None。"""
        detail = context.run_recognition(
            "ProduceCustomizeOverlayClose", image, pipeline_override={"ProduceCustomizeOverlayClose": self.OVERLAY_CLOSE}
        )
        return list(detail.box) if detail and detail.hit else None

    @staticmethod
    def _exit_button(context, image):
        """「終了」按钮的框（与 ProduceGuideExit 相同的识别），没有时返回 None。"""
        detail = context.run_recognition("ProduceGuideExit", image)
        return list(detail.box) if detail and detail.hit else None

    def _tap(self, context, image, request_id, box, action=None, point=None, checks=None):
        """
        经守卫点击框的中心（或 point）：按钮处须读到 EXPECT 中的文字，其余只查禁止的文字；答复的 checks 须在画面上读到；
        返回 guarded_tap 的结果（并写回执）。守卫按文字拒绝时累计次数（达到 GUARD_REFUSALS 由调用方停止任务）。
        """
        if point is None:
            bx, by, bw, bh = box
            point = (bx + bw // 2, by + bh // 2)
        result = guarded_tap(
            context, getattr(self, "_decider", None), "customize", request_id, image, point, box=box, expect=self.EXPECT.get(action), ocr=self.ocr,
            checks=checks, choice=action or "tap",
        )
        if result == "refused":
            self._refused = getattr(self, "_refused", 0) + 1
        return result

    def _settle(self, context, until):
        """点击后等画面变化：until(截图) 为真或超过 SETTLE_S 秒为止。"""
        deadline = time.time() + self.SETTLE_S
        while time.time() < deadline and not context.tasker.stopping:
            time.sleep(self.SETTLE_POLL)
            if until(context.tasker.controller.post_screencap().wait().get()):
                return

    def _menu_options(self, context, image):
        """OCR 自定义菜单（列表画面与确认画面两处），按文字位置生成选项候选，附带 P 点花费。"""
        options = []
        for roi in self.MENU_ROIS:
            detail = context.run_recognition(
                "ProduceCustomizeMenuText", image, pipeline_override={"ProduceCustomizeMenuText": {"recognition": "OCR", "roi": roi}}
            )
            results = detail.all_results if detail else []
            labels = [r for r in results if not r.text.strip().isdigit()]
            costs = [r for r in results if r.text.strip().isdigit()]
            for label in labels:
                x, y, w, h = label.box
                cost = next((c.text for c in costs if abs((c.box[0] + c.box[2] / 2) - (x + w / 2)) < 120 and c.box[1] > y), "?")
                options.append({"id": f"option_{len(options) + 1}", "label": f"自定义选项：{label.text}（{cost} P）", "box": [x - 15, y - 15, w + 30, h + 60]})
        return options


@AgentServer.custom_recognition("ProduceRewardExternalReady")
class ProduceRewardExternalReady(CustomRecognition):
    """外部决策启用（reward）且能定位到 2–4 个奖励候选时命中，否则交给原有选择节点。"""

    def analyze(self, context, argv):
        decider = ExternalDecider.load()
        if not decider or not decider.handles("reward"):
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "外部决策未启用"})
        layout = reward_layout(argv.image)
        if len(layout["candidates"]) < 2:
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": f"奖励布局未就绪：{layout['status']}"})
        return CustomRecognition.AnalyzeResult(box=layout["candidates"][0]["box"], detail={"detail": layout["status"]})


@AgentServer.custom_action("ProduceChooseRewardExternal")
class ProduceChooseRewardExternal(CustomAction):
    """
    逐个点选奖励候选并截取详情画面，连同可用的「不领取」、技能卡的「再抽選」与「カード除去」交给外部决策者，按答复选择后领取，
    或重抽、除去后交回主循环（主循环重新识别奖励画面，就新的候选再次询问）。

    点选只改变选中项，不会领取；没有有效答复时禁用本节点重新执行原有选择流程。
    """

    PREVIEW_DELAY = 0.8
    SETTLE_TIMEOUT = 3.0
    # 奖励详情面板（白底）区域；领取后的淡出画面与离开后的画面在此明显变暗
    PANEL_ROI = (80, 490, 560, 280)
    # 重抽、除去后等新候选的时限与截图间隔：候选图标连续两次截图都与之前不同（除去为该卡的位置）才算生效
    CHANGE_TIMEOUT = 12.0
    CHANGE_POLL = 0.4
    # 未生效后回到奖励画面：每次截图的间隔，共 6 次
    RECOVER_POLL = 1.0
    # 确认对话框左下的「キャンセル」（模板同特别指导；奖励画面上得分约 0.19）；确认按钮与之左右对称（相谈的「交換確認」同此）
    DIALOG_CANCEL = {"recognition": "TemplateMatch", "roi": [40, 1000, 400, 270], "template": "cancel.png", "threshold": 0.9}
    # カード除去确认后，游戏先回到奖励下面的画面（课程结果等），画面下方显示「…を除去しました」提示条（约 y 945–1115），
    # 点掉后奖励画面才回来、换上补抽的卡。读提示条上部的文字，点其上部（同特别指导的提示条）；点后 NOTICE_RETAP 秒内不再点
    NOTICE_ROI = [40, 940, 640, 120]
    NOTICE_TAP = [330, 970, 60, 30]
    NOTICE_RETAP = 1.5
    # 上一次重抽或除去未确认生效时，下一次询问不提供这两个候选，避免在同一画面上反复重试
    _no_changes_next = False
    # 本动作正在按答复领取（_take）：领取确认时据此区分外部决策与原有选择
    _taking = False

    def run(self, context, argv):
        decider = ExternalDecider.load()
        if not decider:
            return self.fallback(context)
        image, offers = self._settled_offers(context)
        if offers is None:
            if decider.strict and decider.handles("reward"):
                # 严格模式不回退到原有的奖励选择：读不出奖励的布局就停下等人（审查，GHL 的 NO_LLM.md §24）
                decider.stop_without_request("reward", "the reward layout was not read")
            return self.fallback(context)
        image = image.copy()
        if len(offers) < 2:
            # 领取后的淡出画面仍能定位到候选框，画面离开后不再点击，交回主循环重新识别
            logger.info("奖励画面已离开，不再选择")
            return True
        previews = {}
        for index, offer in enumerate(offers):
            x, y, w, h = offer["box"]
            context.tasker.controller.post_click(x + w // 2, y + h // 2).wait()
            time.sleep(self.PREVIEW_DELAY)
            previews[f"offer{index + 1}"] = context.tasker.controller.post_screencap().wait().get().copy()
            if context.tasker.stopping:
                return False
            if not self._panel_bright(previews[f"offer{index + 1}"]):
                logger.warning("奖励画面在预览时离开，不再点击")
                return True
        candidates = [
            {"id": offer["candidate_id"], "label": f"第 {index + 1} 个奖励（详情见 offer{index + 1} 截图）", "box": offer["box"]}
            for index, offer in enumerate(offers)
        ]
        skip = context.run_recognition("ProduceChooseSkip", image)
        if skip and skip.hit:
            candidates.append({"id": "skip", "label": "不领取", "box": [int(v) for v in skip.best_result.box]})
            if self._drinks_full(context, previews[f"offer{len(offers)}"]):
                # 饮料已达持有上限时「受け取る」不可用，只能选择「受け取らない」，无需询问决策者
                logger.info("P 饮料已达持有上限，只能不领取")
                return self._take(context, candidates[-1])
        recommended = context.run_recognition("ProduceChooseRecommend", image)
        fallback = "skip" if skip and skip.hit else candidates[0]["id"]
        if not (skip and skip.hit) and recommended and recommended.hit:
            rx, ry, rw, rh = recommended.best_result.box
            point = (rx + rw // 2, ry + rh // 2 - 80)
            fallback = next((c["id"] for c in candidates if c["box"][0] <= point[0] <= c["box"][0] + c["box"][2]), fallback)
        if not (skip and skip.hit):
            candidates += self._offer_changes(context, previews[f"offer{len(offers)}"], offers)
        chosen = decider.ask(
            "reward", image, candidates, fallback=fallback, extra_images=previews,
            state={"game_recommended": bool(recommended and recommended.hit)}, stopping=lambda: context.tasker.stopping,
        )
        if context.tasker.stopping:
            return False
        if not chosen:
            return self.fallback(context)
        if chosen["id"] == "reroll" or chosen["id"].startswith("remove_"):
            return self._change_offer(context, decider, chosen, offers, image)
        if chosen["id"] != "skip" and skip and skip.hit and self._drinks_full(context, previews[f"offer{len(offers)}"]):
            logger.info("P 饮料已达持有上限，改为不领取")
            chosen = candidates[-1]
        return self._take(context, chosen)

    def _take(self, context, chosen):
        x, y, w, h = chosen["box"]
        context.tasker.controller.post_click(x + w // 2, y + h // 2).wait()
        time.sleep(self.PREVIEW_DELAY)
        ProduceChooseRewardExternal._taking = True
        try:
            context.run_task("ProduceChooseConfirm")
        finally:
            ProduceChooseRewardExternal._taking = False
        return True

    def _offer_changes(self, context, image, offers):
        """
        技能卡奖励的「再抽選」与「カード除去」候选，image 为选中了一张候选的预览画面。读不到剩余次数、次数为 0、
        再抽選按钮不可用，或上一次重抽、除去未确认生效时不给；カード除去要先选中所除的卡，按钮是否可用在点击时核对。
        """
        if ProduceChooseRewardExternal._no_changes_next:
            ProduceChooseRewardExternal._no_changes_next = False
            logger.info("上一次重抽或除去未确认生效，本次不提供再抽選与カード除去")
            return []
        buttons = offer_change_buttons(self._ocr(context, image, OFFER_CHANGE_ROI))
        changes = []
        reroll = buttons.get("reroll")
        if reroll and reroll["left"] > 0 and button_enabled(image, reroll["box"]):
            changes.append({"id": "reroll", "label": f"再抽選：重抽这组候选（剩余 {reroll['left']} 次）", "box": reroll["box"], "left": reroll["left"]})
        remove = buttons.get("remove")
        if remove and remove["left"] > 0:
            changes += [
                {
                    "id": f"remove_{index + 1}", "label": f"カード除去：本次培育中除去第 {index + 1} 个奖励，并补抽它的位置（剩余 {remove['left']} 次）",
                    "box": remove["box"], "card_box": offer["box"], "left": remove["left"],
                }
                for index, offer in enumerate(offers)
            ]
        return changes

    def _change_offer(self, context, decider, chosen, offers, before):
        """
        按答复重抽（再抽選）或除去一张候选（カード除去，先选中该卡），遇到确认对话框点其右侧的确认按钮，等奖励画面换上新的候选后
        交回主循环。生效的条件：候选图标与之前不同（除去为该卡的位置；候选数变了也算），且与上一张截图的图标完全相同（新候选已停稳）。
        剩余次数可能先于新候选变化，只记入经过。经过的各画面存入信箱（decider.record_change）。
        未确认生效时下一次询问不提供这两个候选，并先回到可用的奖励画面（_recover）；回不去则停止任务，等人处理。
        每次点击前核对任务是否已停止。

        Returns:
            bool: 任务停止时返回 False，其余情况返回 True。
        """
        controller = context.tasker.controller
        key = "reroll" if chosen["id"] == "reroll" else "remove"
        index = None if key == "reroll" else int(chosen["id"].removeprefix("remove_")) - 1
        boxes = [offer["box"] for offer in offers]
        started = time.time()
        record = {"choice": chosen["id"], "left_before": chosen["left"], "steps": []}
        # 点掉除去提示的时刻：等待新候选与回到奖励画面共用（至多两次，两次之间隔 NOTICE_RETAP 秒）
        notices = []
        frames = []

        def shot(note):
            image = controller.post_screencap().wait().get().copy()
            frames.append((note, image))
            return image

        def tap(box, note):
            if context.tasker.stopping:
                return False
            x, y, w, h = box
            controller.post_click(x + w // 2, y + h // 2).wait()
            record["steps"].append({"tap": [x + w // 2, y + h // 2], "what": note, "t": round(time.time() - started, 2)})
            return True

        def finish(outcome, success):
            record["outcome"] = outcome
            usable = True if success else self._recover(context, tap, shot, notices)
            record["seconds"] = round(time.time() - started, 2)
            decider.record_change(chosen.get("request_id"), record, frames)
            name = "再抽選" if key == "reroll" else "カード除去"
            if success:
                logger.info(f"奖励{name}已生效：{outcome}")
                return True
            ProduceChooseRewardExternal._no_changes_next = True
            if usable is None:
                return False
            if not usable:
                logger.error(f"奖励{name}未确认生效（{outcome}），画面也回不到奖励画面：停止任务，请人工处理后中断继续")
                context.tasker.post_stop()
                return False
            logger.warning(f"奖励{name}未确认生效：{outcome}；下一次询问不提供这两个候选")
            return True

        if key == "remove":
            if not tap(chosen["card_box"], "select the card to remove"):
                return False
            time.sleep(self.PREVIEW_DELAY)
            if not button_enabled(shot("selected"), chosen["box"]):
                return finish("カード除去 not enabled with the card selected", False)
        if not tap(chosen["box"], key):
            return False
        confirms = 0
        settled = None
        deadline = time.time() + self.CHANGE_TIMEOUT
        while time.time() < deadline:
            if context.tasker.stopping:
                return False
            time.sleep(self.CHANGE_POLL)
            image = shot("after")
            cancel = self._dialog_cancel(context, image)
            if cancel:
                if confirms >= 2:
                    return finish("a dialog still shows after two confirms", False)
                x, y, w, h = cancel
                if not tap([720 - x - w, y, w, h], "confirm the dialog"):
                    return False
                confirms += 1
                settled = None
                continue
            layout = [candidate["box"] for candidate in reward_layout(image)["candidates"]]
            if len(layout) < 2 or not self._panel_bright(image):
                # 除去后的「…を除去しました」提示：点掉才回到奖励画面（至多点两次，两次之间隔 NOTICE_RETAP 秒）
                if self._notice_due(notices) and self._notice(context, image):
                    if not tap(self.NOTICE_TAP, "dismiss the removal notice"):
                        return False
                    notices.append(time.time())
                settled = None
                continue
            # 候选数变了（除去后不补抽）时每个旧位置都算变了
            changed = list(range(len(boxes))) if len(layout) != len(boxes) else offer_icons_changed(before, image, boxes)
            if not (changed if index is None else index in changed):
                settled = None
                continue
            if settled is not None and settled[0] == layout and not offer_icons_changed(settled[1], image, layout):
                button = offer_change_buttons(self._ocr(context, image, OFFER_CHANGE_ROI)).get(key)
                fell = "the count fell" if button is not None and button["left"] < chosen["left"] else "the count not read lower"
                return finish(f"offer slots changed {[i + 1 for i in changed]}, {fell}", True)
            settled = (layout, image)
        return finish(f"the offer did not change within {self.CHANGE_TIMEOUT:.0f} s", False)

    def _recover(self, context, tap, shot, notices):
        """
        重抽、除去未确认生效后回到可用的奖励画面：奖励画面（候选可定位、详情面板亮）在就好；左下为「キャンセル」的对话框点
        「キャンセル」关掉。约 6 秒内回不去返回 False（调用方停止任务）；任务已停止返回 None。
        """
        for _ in range(6):
            if context.tasker.stopping:
                return None
            image = shot("recover")
            if len(reward_layout(image)["candidates"]) >= 2 and self._panel_bright(image):
                return True
            cancel = self._dialog_cancel(context, image)
            if cancel and not tap(cancel, "close the dialog"):
                return None
            if not cancel and self._notice_due(notices) and self._notice(context, image):
                if not tap(self.NOTICE_TAP, "dismiss the removal notice"):
                    return None
                notices.append(time.time())
            time.sleep(self.RECOVER_POLL)
        return False

    def _notice_due(self, notices):
        """还可以点除去提示：至多两次，距上一次至少 NOTICE_RETAP 秒。"""
        return len(notices) < 2 and (not notices or time.time() - notices[-1] >= self.NOTICE_RETAP)

    def _notice(self, context, image):
        """画面下方有「…を除去しました」提示条时返回 True。"""
        return any("除去しました" in item["text"] and item["confidence"] >= 0.6 for item in self._ocr(context, image, self.NOTICE_ROI))

    def _dialog_cancel(self, context, image):
        """左下为「キャンセル」的确认对话框打开时返回该按钮的框，否则返回 None。"""
        detail = context.run_recognition("ProduceRewardChangeDialog", image, pipeline_override={"ProduceRewardChangeDialog": self.DIALOG_CANCEL})
        return [int(v) for v in detail.box] if detail and detail.hit else None

    @staticmethod
    def _ocr(context, image, roi):
        detail = context.run_recognition(
            "ProduceRewardChangeText", image, pipeline_override={"ProduceRewardChangeText": {"recognition": "OCR", "roi": roi}}
        )
        return [
            {"text": unicodedata.normalize("NFKC", item.text).strip(), "box": [int(v) for v in item.box], "confidence": float(item.score)}
            for item in (detail.all_results if detail else [])
        ]

    @classmethod
    def _panel_bright(cls, image) -> bool:
        x, y, w, h = cls.PANEL_ROI
        return float(np.median(image[y:y + h, x:x + w])) >= 250

    def _settled_offers(self, context):
        """
        等待奖励画面完全显示后定位候选。

        Returns:
            tuple: (截图, 候选)。候选为空表示画面已离开；为 None 表示超时后面板仍未正常显示，交给原有选择。
        """
        deadline = time.time() + self.SETTLE_TIMEOUT
        while True:
            image = context.tasker.controller.post_screencap().wait().get()
            offers = reward_layout(image)["candidates"]
            if len(offers) < 2 or context.tasker.stopping:
                return image, []
            if self._panel_bright(image):
                return image, offers
            if time.time() >= deadline:
                return image, None
            time.sleep(0.3)

    @staticmethod
    def _drinks_full(context, image):
        """「受け取る」按钮上出现「所持上限」时，说明 P 饮料已满。"""
        detail = context.run_recognition(
            "ProduceRewardDrinkFull", image,
            pipeline_override={"ProduceRewardDrinkFull": {"recognition": "OCR", "roi": [200, 1095, 320, 60], "expected": "所持上限"}},
        )
        return bool(detail and detail.hit)

    @staticmethod
    def fallback(context):
        logger.info("奖励改用原有选择")
        context.run_task("ProduceChooseGetFlag", pipeline_override={"ProduceChooseRewardExternal": {"enabled": False}})
        return True


@AgentServer.custom_action("ProduceLegendPick")
class ProduceLegendPick(CustomAction):
    """
    中间考试后的 Legend 技能卡选择（左上角「SELECT 獲得」，从网格中的几张 Legend 卡中选一张；2026-11 的游戏更新后出现）。

    外部决策启用（reward）且有两张以上时，逐张点选、截取详情画面并读出顶部详情面板的卡名，作为 reward 请求交给外部决策者
    （state.screen 为 legend_pick，state.names 为各张的卡名，读不到为 None）；外部决策未启用或没有有效答复时选第一张。
    选中后核对选中括号与「獲得」可用再按「獲得」，画面离开（左上角标题消失）即完成。按后未离开时重试，仍未离开则交还主循环
    （主循环会再次进入本节点）。这个画面没有「不领取」，也没有重抽与除去。
    """

    SETTLE_TIMEOUT = 3.0
    PREVIEW_DELAY = 0.8
    LEAVE_TIMEOUT = 5.0
    POLL = 0.4
    TAKE_TRIES = 3

    def run(self, context, argv):
        # 控制器每次现取（context.tasker.controller），不存进变量：AgentServer 里再次取控制器后，先前取到的句柄失效，
        # 用它截图会在 MaaControllerPostScreencap 里段错误（2026-11-18 第十五次实况，agent 进程崩溃，培育停住）。
        image, layout = self._settled_layout(context)
        if image is None:
            return False
        offers = layout["candidates"]
        if not offers:
            logger.warning(f"Legend 技能卡选择：认不出卡牌网格（{layout['status']}），交还主循环")
            return True
        decider = ExternalDecider.load()
        names = [None] * len(offers)
        chosen_index = 0
        if decider and decider.handles("reward") and len(offers) >= 2:
            image = image.copy()
            previews = {}
            for index, offer in enumerate(offers):
                self._tap(context, offer["box"])
                time.sleep(self.PREVIEW_DELAY)
                if context.tasker.stopping:
                    return False
                preview = context.tasker.controller.post_screencap().wait().get().copy()
                if not self._on_screen(context, preview):
                    logger.warning("Legend 技能卡选择画面在预览时离开，不再点击")
                    return True
                previews[f"offer{index + 1}"] = preview
                names[index] = self._title(context, preview)
            candidates = [
                {
                    "id": offer["candidate_id"],
                    "label": f"第 {index + 1} 张 Legend 技能卡：{names[index] or '卡名未读出'}（详情见 offer{index + 1} 截图）",
                    "box": offer["box"],
                }
                for index, offer in enumerate(offers)
            ]
            chosen = decider.ask(
                "reward", image, candidates, fallback=candidates[0]["id"], extra_images=previews,
                state={"screen": "legend_pick", "names": names}, context={"screen": "legend_pick"},
                stopping=lambda: context.tasker.stopping,
            )
            if context.tasker.stopping:
                return False
            if chosen:
                chosen_index = next(index for index, offer in enumerate(offers) if offer["candidate_id"] == chosen["id"])
            else:
                logger.info("Legend 技能卡选择：没有有效答复，选第一张")
        name = names[chosen_index]
        logger.info(f"Legend 技能卡选择：第 {chosen_index + 1} 张{f'「{name}」' if name else ''}，按「獲得」")
        return self._take(context, offers[chosen_index]["box"], chosen_index)

    def _take(self, context, box, index):
        """选中第 index 张，核对选中括号与「獲得」可用后按下，等画面离开；未离开时重试。"""
        for _ in range(self.TAKE_TRIES):
            if context.tasker.stopping:
                return False
            self._tap(context, box)
            time.sleep(self.PREVIEW_DELAY)
            image = context.tasker.controller.post_screencap().wait().get()
            if not self._on_screen(context, image):
                return True
            layout = legend_pick_layout(image)
            if layout["selected_index"] != index or not layout["take_enabled"]:
                logger.warning(f"Legend 技能卡选择：第 {index + 1} 张未确认选中（选中 {layout['selected_index']}，「獲得」可用 {layout['take_enabled']}），重新点选")
                continue
            if context.tasker.stopping:
                return False
            self._tap(context, LEGEND_TAKE_BUTTON)
            deadline = time.time() + self.LEAVE_TIMEOUT
            while time.time() < deadline and not context.tasker.stopping:
                time.sleep(self.POLL)
                if not self._on_screen(context, context.tasker.controller.post_screencap().wait().get()):
                    logger.info("已获得 Legend 技能卡")
                    return True
            logger.warning("Legend 技能卡选择：按「獲得」后画面未离开，重试")
        logger.warning("Legend 技能卡选择：未能获得，交还主循环")
        return True

    def _settled_layout(self, context):
        """等网格显示完整：认出候选或超过 SETTLE_TIMEOUT 秒为止。任务停止时截图为 None。"""
        deadline = time.time() + self.SETTLE_TIMEOUT
        while True:
            if context.tasker.stopping:
                return None, None
            image = context.tasker.controller.post_screencap().wait().get()
            layout = legend_pick_layout(image)
            if layout["candidates"] or time.time() >= deadline:
                return image, layout
            time.sleep(self.POLL)

    @staticmethod
    def _on_screen(context, image):
        """仍在 Legend 技能卡选择画面：左上角的「SELECT 獲得」标题（与 ProduceLegendPickFlag 相同的识别）。"""
        detail = context.run_recognition("ProduceLegendPickFlag", image)
        return bool(detail and detail.hit)

    @staticmethod
    def _title(context, image):
        """顶部详情面板的卡名（NFKC，读不到为 None）。"""
        detail = context.run_recognition(
            "ProduceLegendPickTitle", image, pipeline_override={"ProduceLegendPickTitle": {"recognition": "OCR", "roi": LEGEND_TITLE_ROI}}
        )
        results = [item for item in (detail.all_results if detail else []) if float(item.score) >= 0.6 and item.text.strip()]
        text = "".join(item.text for item in sorted(results, key=lambda item: item.box[0]))
        return unicodedata.normalize("NFKC", text).strip() or None

    @staticmethod
    def _tap(context, box):
        x, y, w, h = box
        context.tasker.controller.post_click(x + w // 2, y + h // 2).wait()


@AgentServer.custom_action("ProduceRewardConfirm")
class ProduceRewardConfirm(CustomAction):
    def run(self, context, argv):
        if context.tasker.stopping:
            return False
        if not ProduceChooseRewardExternal._taking:
            decider = ExternalDecider.load()
            if decider and decider.handles("reward"):
                # 外部决策启用时奖励本应由它决定；走到这里说明奖励布局没认出或没有有效答复，所领的卡不在信箱里
                logger.warning("外部决策没有接管这次奖励（奖励布局未认出或没有有效答复），按原有规则领取当前选中的候选")
        session = SESSIONS.get(context)
        if session:
            session.pop("reward_receive_action", None)
        capture = session["capture"] if session else None
        if not capture or not capture.reward_preview_enabled:
            return self.receive(context, argv.box, session)
        # 跳过无法领取的饮料属于原有策略动作，
        # 不作为候选预览，也不进入奖励选择流程。
        choice = session.get("reward_choice") or {}
        if choice.get("policy_node") == "ProduceChooseSkip":
            return self.receive(context, argv.box, session)

        def receive_visible(image):
            detail = context.run_recognition("ProduceRewardReceive", image)
            return bool(detail and detail.hit)

        def screenshot():
            image = context.tasker.controller.post_screencap().wait().get()
            return image.copy()

        preview = RewardPreview(
            capture, screenshot,
            lambda x, y: context.tasker.controller.post_click(x, y).wait().status.succeeded,
            receive_visible, lambda: context.tasker.stopping,
        )
        try:
            result = preview.collect(choice, session.get("reward_confirmation_id"))
        except Exception:
            logger.exception("奖励详情采集未启动，继续原选择")
            # collect 会处理输入后的异常并尝试恢复原选择。
            # 超出该保护范围的异常不得确认已经变化的选项。
            result = {"safe_to_receive": not preview.changed_selection, "status": "skipped"}
        if context.tasker.stopping:
            return False
        if not result["safe_to_receive"]:
            logger.warning("奖励原选择未恢复或任务已停止，暂停领取；请检查当前选中项后继续任务")
            context.tasker.post_stop()
            return False
        if preview.last_image is not None:
            # 恢复原页面后重新识别领取按钮，
            # 不复用预览候选之前的识别结果。
            detail = context.run_recognition("ProduceRewardReceive", preview.last_image)
            if not detail or not detail.hit:
                logger.warning("奖励领取按钮未确认，暂停任务")
                context.tasker.post_stop()
                return False
            box = detail.box
        else:
            box = argv.box
        success = self.receive(context, box, session, log_result=False)
        action = session.get("reward_receive_action")
        receive_event_id = preview.record(
            "reward_receive_input", confirmation_id=session.get("reward_confirmation_id"),
            selected_candidate_id=(f"reward_{preview.layout['selected_index'] + 1}" if preview.group_id else None),
            actual_box=list(box), framework_action_succeeded=success, game_action_confirmed=None,
            actual_point=list(action.result.point) if action and getattr(action.result, "point", None) else None,
        )
        if receive_event_id and preview.group_id and capture.merged_console_enabled:
            emitted = capture.wait_for_console(receive_event_id, cancelled=lambda: context.tasker.stopping)
            if not emitted and not context.tasker.stopping:
                self.log_receive(success, choice, pending=True)
        else:
            self.log_receive(success, choice)
        return success

    @staticmethod
    def receive(context, box, session=None, log_result=True):
        if context.tasker.stopping:
            return False
        action = context.run_action("ProduceRewardReceive", box=box)
        if session:
            session["reward_receive_action"] = action
        success = bool(action and action.success)
        if log_result:
            ProduceRewardConfirm.log_receive(success, (session or {}).get("reward_choice"))
        return success

    @staticmethod
    def log_receive(success, choice, pending=False):
        message = "已点击领取奖励" if success else "奖励领取按钮点击失败"
        if (choice or {}).get("policy_node") == "ProduceChooseSkip":
            message = "已点击跳过奖励确认" if success else "跳过奖励确认点击失败"
        message += f"｜{policy_name(choice)}"
        if pending:
            message += "｜候选摘要仍在后台处理，完成后补发"
        (logger.info if success else logger.warning)(message)
