"""饮料保留窗口（Pドリンク所持上限）的几何与逐步操作：Agent 的固定候选与规则决策者的读取共用（GHL 的 docs/maagakumasu/NO_LLM.md §5.6）。

窗口的高度随内容而变，底部的「残す」与「あと N個選択」位置固定；每行右侧有勾选框（x 605–655）：橙色为保留，灰色为不保留。
行多（收到两瓶）时列表可滚动。
"""

import time

from utils import logger

from .decider import STOP, guarded_swipe, guarded_tap, stop_task

# 勾选框所在的列与行区域
CHECK_COLUMN = (605, 655)
ROWS_TOP, ROWS_BOTTOM = 280, 1100
# 「残す」所在的底部带（按钮文字约 y 1143，按钮约 y 1125–1195）
KEEP_BAND = [0, 1100, 720, 100]
# 滚动列表：从列表中部起手
SCROLL_DOWN, SCROLL_UP = ((360, 900), (360, 600)), ((360, 600), (360, 900))
# 窗口标题（窗口高度随内容而变：标题约 y 93–170）
TITLE_ROI = [0, 70, 720, 330]


def check_boxes(array):
    """勾选框列中的勾选框：按色比找方块，返回 [(中心 y, 是否勾选)]（从上到下）。"""
    x0, x1 = CHECK_COLUMN
    region = array[ROWS_TOP:ROWS_BOTTOM, x0:x1].astype(int)
    blue, green, red = region[..., 0], region[..., 1], region[..., 2]
    orange = (red > 200) & (green > 90) & (green < 190) & (blue < 90)
    grey = (abs(red - green) < 14) & (abs(green - blue) < 14) & (red > 150) & (red < 215)
    boxes = []
    for mask, ticked in ((orange, True), (grey, False)):
        rows = mask.sum(axis=1) >= 12
        start = None
        for offset, value in enumerate(list(rows) + [False]):
            if value and start is None:
                start = offset
            elif not value and start is not None:
                # 列表下缘切掉一半的勾选框（滚动可见部分）：贴着下缘、至少 8 像素高也算
                cut = offset >= len(rows) - 1 and offset - start >= 8
                if 18 <= offset - start <= 48 or cut:
                    boxes.append((ROWS_TOP + (start + offset) // 2, ticked))
                start = None
    return sorted(boxes)


def box_of(y):
    return [CHECK_COLUMN[0], int(y) - 20, CHECK_COLUMN[1] - CHECK_COLUMN[0], 40]


def find_keep_button(ocr, image):
    """「残す」按钮的文字框（底部带中读到「残す」），没有为 None。"""
    for item in ocr(image, KEEP_BAND):
        if "残す" in item["text"] and item["confidence"] >= 0.6:
            return list(item["box"])
    return None


def drink_keep_candidates(image, ocr):
    """饮料保留请求的固定候选：每个勾选框一个 toggle_<k>，「残す」，滚动、等待、完成与停止。"""
    candidates = [{"id": f"toggle_{index}", "label": f"切换第 {index + 1} 个勾选框（{'已勾选' if ticked else '未勾选'}）", "box": box_of(y)} for index, (y, ticked) in enumerate(check_boxes(image))]
    keep = find_keep_button(ocr, image)
    if keep:
        candidates.append({"id": "keep", "label": "残す（保留勾选的饮料）", "box": keep})
    list_box = [0, ROWS_TOP, 720, ROWS_BOTTOM - ROWS_TOP]
    candidates += [
        {"id": "scroll_down", "label": "向下滚动列表", "box": list_box},
        {"id": "scroll_up", "label": "向上滚动列表", "box": list_box},
        {"id": "wait", "label": "等待画面变化", "box": [0, 0, 0, 0]},
        {"id": "done", "label": "已离开饮料保留窗口", "box": [0, 0, 0, 0]},
        {"id": "stop", "label": "停止任务、等人处理", "box": [0, 0, 0, 0]},
    ]
    return candidates


def run_drink_keep(context, decider, *, is_closed, ocr, session_key, max_steps=30, step_delay=1.2):
    """
    饮料保留的固定候选循环：每步把画面与固定候选交给决策者，按答复切换勾选框、点「残す」或滚动；每次输入经守卫并写回执。
    答复带 strict（规则决策者）时只在决策者答 done 时结束，上限或多次无效时停止任务；否则窗口关闭即结束，上限时交还原有逻辑。

    Returns:
        bool | None: 完成为 True，任务停止为 False；非严格模式下未完成为 None（由调用方改用原有逻辑）。
    """
    invalid, refused = 0, 0
    # 严格模式（规则决策者）从一开始就生效：只在决策者答 done 时结束，不交还原有逻辑
    strict = bool(getattr(decider, "strict", False))
    # 严格模式下步数由决策者的预算管（40 步），这里放宽到 45
    for step in range(max(max_steps, 45) if strict else max_steps):
        if context.tasker.stopping or STOP["latched"]:
            return False
        image = context.tasker.controller.post_screencap().wait().get()
        if not strict and is_closed(image):
            return True
        candidates = drink_keep_candidates(image, ocr)
        chosen = decider.ask(
            "drink_keep", image, candidates, fallback="wait",
            state={"screen": {"type": "drink_keep", "boxes": [c["box"] for c in candidates if c["id"].startswith("toggle_")]}},
            context={"session_key": session_key, "step": step}, stopping=lambda: context.tasker.stopping,
        )
        if context.tasker.stopping:
            return False
        if not chosen:
            invalid += 1
            if invalid >= 3:
                return stop_task(context, decider, "drink_keep", None, "严格模式：三次没有有效答复") if strict else None
            time.sleep(step_delay)
            continue
        strict = strict or bool(chosen.get("strict"))
        action, request_id = chosen["id"], chosen.get("request_id")
        if action == "done":
            return True
        if action == "stop":
            return stop_task(context, decider, "drink_keep", request_id, chosen.get("reason") or "决策者要求停止")
        result = "tapped"
        if action.startswith("toggle_") or action == "keep":
            box = chosen["box"]
            point = (box[0] + box[2] // 2, box[1] + box[3] // 2)
            state = None
            if action.startswith("toggle_") and isinstance(chosen.get("ticked"), bool):
                # 答复给出该勾选框此刻应有的状态：新截图上已不是这个状态（例如上一次切换已生效）就不再切换
                want_y, want = box[1] + box[3] // 2, chosen["ticked"]
                state = lambda frame: any(abs(y - want_y) <= 12 and ticked == want for y, ticked in check_boxes(frame))
            result = guarded_tap(
                context, decider, "drink_keep", request_id, image, point, box=box, expect="残す" if action == "keep" else None,
                ocr=ocr, checks=chosen.get("checks"), choice=action, state=state,
            )
        elif action in ("scroll_down", "scroll_up"):
            begin, end = SCROLL_DOWN if action == "scroll_down" else SCROLL_UP
            result = "tapped" if guarded_swipe(context, decider, "drink_keep", request_id, begin, end, choice=action, checks=chosen.get("checks"), ocr=ocr) else "refused"
        else:
            if hasattr(decider, "record_receipt"):
                decider.record_receipt(request_id, action, False, None, "no input")
            time.sleep(1.0)
        if result == "refused":
            refused += 1
            if STOP["latched"] or refused >= 3:
                return stop_task(context, decider, "drink_keep", request_id, f"守卫拒绝了 {refused} 次输入")
        time.sleep(step_delay)
    if strict:
        return stop_task(context, decider, "drink_keep", None, "严格模式：步数达到上限")
    logger.warning("drink_keep：步数达到上限，交还原有逻辑")
    return None
