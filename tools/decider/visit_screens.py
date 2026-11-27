"""相谈、特别指导、饮料保留、卡牌编辑画面的读取：画面类别与执行器用到的字段（GHL 的 docs/maagakumasu/NO_LLM.md §4）。

每个读取函数只依赖画面数组与 ocr(array, roi) -> [{"text", "confidence", "box"}]（文字已 NFKC 归一化）：规则决策者与离线检查
用 OfflineVision（tools/decider/ghl_readings.py 的 texts），测试用替身。只读画面，不推断牌组；读不到的字段为 None，不取默认值。

画面类别：
- consult：main（相谈主画面）、list（强化、删除的卡牌列表）、service_dialog（スキルカード強化/削除 确认框）、exchange_dialog
  （交換確認，L5 之前一律取消）、toast（「…しました」提示）、notice（P 道具、支援的触发横幅）、story、popup、other_dialog、
  transition、left；
- customize：list、list_selected（选中卡牌，上方为其详情与カスタマイズメニュー）、preview（改造预览）、toast、notice（P 道具
  的触发横幅）、end_dialog（特別指導終了確認）、other_dialog、transition、left；
- drink_keep：keep（Pドリンク所持上限）、transition、left；
- deck_edit：list_free（事件或效果的选卡：只有动作按钮，无价格、无「キャンセル」）、list_paid（相谈的付费列表）、dialog、transition、left；
- 以上皆不是：unknown。
"""

import re
import unicodedata

import numpy as np

from ghl_readings import P_COUNTER_ROI, P_SPENT_ROI, REFRESH_ROI, SERVICE_ROW_ROI, refresh_badge, service_fields, customize_fields
from ghl_readings import OPTION_LEFT, OPTION_WIDTH, option_rois, limit_rois, CUSTOMIZE_COST_ROI, CUSTOMIZE_TITLE_ROI, CUSTOMIZE_MENU_ROI, CUSTOMIZE_FOOTER_ROI
from ghl_readings import EXCHANGE_DIALOG_ROI, EXCHANGE_P_ROI, exchange_fields, selected_option

CONFIDENCE = 0.6
# 左上角的画面标签（相談、強化、削除、特別指導）
LABEL_ROI = [0, 28, 200, 58]
# 底部按钮带：交換する/終了（相谈）、キャンセル/強化（列表与确认框）、一覧に戻る/実行する（改造预览）、カスタマイズ/終了（特别指导列表）、
# 残す（饮料保留）；其下 y ≥ 1180 为菜单栏的图标，读到的文字不用
BOTTOM_ROI = [0, 1040, 720, 140]
# 底部按钮下方的价格（列表的「強化 100」）与饮料保留的「あと N個選択」
BOTTOM_LOW_ROI = [0, 1176, 720, 50]
# 提示条（「…を強化しました」「…をカスタマイズしました」，约 y 970–1000；卡名长时折成两行）
TOAST_ROI = [0, 930, 720, 120]
# 确认框的标题与提示语（スキルカード強化，约 y 260；「…しますか」，约 y 344）。确认框的高度随内容而变（删除只列一张卡，
# 标题约在 y 575），在这一带中找
DIALOG_ROI = [0, 200, 720, 520]
# 特别指导结束确认框（标题约 y 919，提示语约 y 1005–1041）
END_DIALOG_ROI = [0, 900, 720, 160]
# 列表上方详情面板中卡牌名（相谈列表、卡牌编辑约 y 104；特别指导选中卡牌约 y 176），名称在图标右侧 x ≥ 180
DETAIL_NAME_ROIS = {"list": [180, 92, 400, 56], "customize": [180, 160, 400, 50]}
# 强化列表的第二个面板（强化后的卡牌，约 y 406）
DETAIL_AFTER_ROI = [180, 392, 400, 56]
# 详情面板为空时的「スキルカードが選択されていません」
EMPTY_DETAIL_ROI = [100, 210, 520, 50]
# 特别指导列表的提示语（「カスタマイズするスキルカードを1つ選んでください」，约 y 373）与选中卡牌后的菜单（约 y 458–590）
CUSTOMIZE_PROMPT_ROI = [40, 355, 640, 50]
CUSTOMIZE_LIST_MENU_ROI = [30, 445, 660, 150]
# P 道具的触发横幅（「スキルカードカスタマイズ時、ボーカル上昇+11」，约 y 447–517；相谈「メンタルスキルカード強化時、…」约 y 465–500）
NOTICE_ROI = [40, 430, 640, 100]
# 饮料保留：标题（窗口高度随内容而变，底部「残す」固定：标题约 y 93–170）、行文字列（x 150–620）、勾选框列（x 605–655）
DRINK_TITLE_ROI = [0, 70, 720, 330]
DRINK_ITEMS_ROI = [40, 250, 560, 870]
# 一行的文字与其勾选框中心的最大竖直距离（一行至多四行文字，约 150 像素高）
ROW_REACH = 85
DRINK_CHECK_COLUMN = (605, 655)
DRINK_ROWS_TOP, DRINK_ROWS_BOTTOM = 280, 1100

# 卡牌网格（4 列）：相谈列表与卡牌编辑每格约 117×118、行距 147；特别指导每格约 142×140、行距 160。
# 第一行的 y 随画面而异（以识别到的卡框为准），列中心固定。
GRIDS = {
    "list": {"columns": (140, 287, 433, 580), "cell": (117, 118), "pitch": 147, "area": (640, 1110)},
    "customize": {"columns": (119, 279, 439, 599), "cell": (142, 140), "pitch": 160, "area": (620, 1000)},
}


def norm(text):
    return unicodedata.normalize("NFKC", text or "").replace(" ", "").strip()


class Frame:
    """一帧画面与其识别缓存：同一区域只识别一次。"""

    def __init__(self, array, ocr):
        self.array = array
        self._ocr = ocr
        self._cache = {}

    def texts(self, roi, confidence=CONFIDENCE):
        key = tuple(roi)
        if key not in self._cache:
            self._cache[key] = [dict(item, text=norm(item["text"])) for item in self._ocr(self.array, list(roi))]
        return [item for item in self._cache[key] if item["confidence"] >= confidence]

    def raw(self, roi):
        self.texts(roi)
        return self._cache[tuple(roi)]

    def joined(self, roi):
        return "".join(item["text"] for item in sorted(self.texts(roi), key=lambda item: (item["box"][1] // 20, item["box"][0])))

    def find(self, roi, word):
        """区域内含 word 的第一条文字（按从上到下、从左到右），没有为 None。"""
        for item in sorted(self.texts(roi), key=lambda item: (item["box"][1], item["box"][0])):
            if word in item["text"]:
                return item
        return None


def reading_order(items):
    """
    文字框按阅读顺序：竖直方向有重叠（中心相距不到较矮一框高度的六成）的为同一行，行从上到下、行内从左到右。按固定的 y 分桶
    排序会把同一行里略高略低的两段拆到两行，顺序颠倒（「以降、ターン終了時、」与「好印象+1」）。
    """
    lines = []
    for item in sorted(items, key=lambda item: item["box"][1] + item["box"][3] / 2):
        center = item["box"][1] + item["box"][3] / 2
        for line in lines:
            if abs(line["center"] - center) <= 0.6 * min(line["height"], item["box"][3]):
                line["items"].append(item)
                break
        else:
            lines.append({"center": center, "height": item["box"][3], "items": [item]})
    return [item for line in lines for item in sorted(line["items"], key=lambda item: item["box"][0])]


def first_int(text):
    match = re.search(r"\d+", text or "")
    return int(match.group()) if match else None


def p_counter(frame):
    items = frame.texts(P_COUNTER_ROI)
    for item in sorted(items, key=lambda item: item["box"][0]):
        value = first_int(item["text"])
        if value is not None:
            return value
    return None


def p_spent(frame):
    for item in frame.texts(P_SPENT_ROI):
        if item["box"][0] + item["box"][2] / 2 >= 275:
            continue
        match = re.fullmatch(r"[-－ー一](\d+)", item["text"])
        if match:
            return int(match.group(1))
    return None


def button(frame, word, *, left=None, right=None, roi=BOTTOM_ROI):
    """底部按钮带中含 word 的文字框，可限定在左半（left）或右半（right）；没有为 None。"""
    for item in sorted(frame.texts(roi), key=lambda item: item["box"][0]):
        cx = item["box"][0] + item["box"][2] / 2
        if word in item["text"] and (left is None or cx < 360) and (right is None or cx >= 360):
            return list(item["box"])
    return None


def box_center(box):
    return [int(box[0] + box[2] / 2), int(box[1] + box[3] / 2)]


def toast_text(frame):
    """提示条的文字（「…を強化しました」等，折成两行时拼起来），没有为 None。"""
    text = "".join(item["text"] for item in reading_order(frame.texts(TOAST_ROI)))
    return text if "しました" in text else None


def toast_fields(text):
    """提示条 → (动词, 卡牌名)：「魅惑の視線を強化しました」→ ("強化", "魅惑の視線")。"""
    match = re.match(r"(.+?)を(強化|削除|カスタマイズ|交換|獲得)しました", text or "")
    return (match.group(2), match.group(1)) if match else (None, None)


# ------------------------------------------------------------------ 卡牌网格


def card_frames(array, grid, top=None, bottom=None):
    """
    网格中卡框所在的行：按列中心处的竖直亮度剖面找卡框上缘（卡框外缘为深色描边）。返回各行中心的 y（从上到下）；
    找不到时为空。只用于定位行，不读卡牌。
    """
    spec = GRIDS[grid]
    y0, y1 = spec["area"] if top is None else (top, bottom)
    width, height = spec["cell"]
    rows = []
    # 每列取中心两侧各 20 像素的竖条，卡框内部颜色丰富、行间为背景：按行间的低方差段分行
    strips = []
    for cx in spec["columns"]:
        strip = array[y0:y1, max(0, cx - width // 2 + 6) : cx + width // 2 - 6].astype(float)
        strips.append(strip.std(axis=(1, 2)) if strip.size else np.zeros(y1 - y0))
    profile = np.max(np.stack(strips), axis=0) if strips else np.zeros(y1 - y0)
    busy = profile > 18
    start = None
    for offset, value in enumerate(list(busy) + [False]):
        if value and start is None:
            start = offset
        elif not value and start is not None:
            if offset - start >= height * 0.55:
                rows.append(y0 + (start + offset) // 2)
            start = None
    return rows


def grid_cell(grid, row_y, column):
    """网格中一格的中心 (x, y)。"""
    return [GRIDS[grid]["columns"][column], int(row_y)]


def tile_print(array, grid, center):
    """
    一格卡牌图案的指纹：格中心向内 ±40 像素（避开选中时四角的括号）缩成 10×10 的彩色小图。同一张卡（同名同强化）的图案相同，
    滚动前后可据此认出已读过名字的格；返回扁平的整数列表（可写入状态）。
    """
    x, y = int(center[0]), int(center[1])
    tile = array[max(0, y - 40) : y + 40, max(0, x - 40) : x + 40]
    if tile.size == 0:
        return None
    h, w = tile.shape[:2]
    rows = np.linspace(0, h - 1, 10).astype(int)
    cols = np.linspace(0, w - 1, 10).astype(int)
    return [int(v) for v in tile[np.ix_(rows, cols)].reshape(-1)]


def same_tile(a, b, limit=14.0):
    """两个指纹是否同一张卡的图案（平均绝对差不超过 limit）。"""
    if not a or not b or len(a) != len(b):
        return False
    return float(np.abs(np.array(a, dtype=float) - np.array(b, dtype=float)).mean()) <= limit


def grid_cells(array, grid, rows):
    """画面上各格的中心与指纹：[(行序, 列序, [x, y], 指纹)]，按从上到下、从左到右。"""
    spec = GRIDS[grid]
    out = []
    for r, y in enumerate(rows):
        for c, x in enumerate(spec["columns"]):
            out.append((r, c, [x, int(y)], tile_print(array, grid, (x, y))))
    return out


# ------------------------------------------------------------------ 相谈


def story_or_popup(frame):
    """
    相谈与特别指导之外、访问中途或开头常见的画面：剧情对话（底部有 SKIP、AUTO、ログ）为 "story"；获得物品的弹窗
    （「…を獲得」或 P 道具名与效果的面板，无其他按钮）为 "popup"；否则 None。
    """
    bottom = frame.joined([0, 1150, 720, 90])
    if "SKIP" in bottom.upper() or "AUTO" in bottom.upper():
        return "story"
    middle = frame.joined([60, 760, 600, 340])
    if "獲得" in middle or "ターン" in middle and not frame.texts(BOTTOM_ROI):
        return "popup"
    return None


def read_consult(frame):
    """相谈画面：类别与字段。确认框先认（会盖住左上角的标签），再认提示条与按钮，最后按标签。"""
    label = frame.joined(LABEL_ROI)
    out = {"screen": "unknown", "label": label, "p": p_counter(frame), "spent": p_spent(frame)}
    dialog = frame.joined(DIALOG_ROI)
    # 确认框：标题「スキルカード強化/削除」或问句「…を強化/削除しますか」。P 道具的触发横幅（「メンタルスキルカード強化時、…」）
    # 也含「スキルカード強化」，后面紧跟「時」，不是确认框。服务按问句、再按标题定，不按区域内任意的「強化」（列表上方的
    # 「強化確認」按钮也落在这一区域里）。
    asks = re.search(r"(強化|削除)しますか", dialog)
    title = re.search(r"スキルカード(強化|削除)(?!時)", dialog)
    if asks or title:
        service = "upgrade" if (asks or title).group(1) == "強化" else "remove"
        fields = exchange_fields(frame.texts(EXCHANGE_DIALOG_ROI), frame.texts(EXCHANGE_P_ROI))
        out.update(
            screen="service_dialog",
            service=service,
            dialog=fields and {"action": fields["action"], "name": fields["name"]["text"] if fields["name"] else None, "before": fields["before"], "after": fields["after"]},
            confirm=button(frame, "強化" if service == "upgrade" else "削除", right=True),
            cancel=button(frame, "キャンセル", left=True),
        )
        return out
    if "交換しますか" in dialog or "交換確認" in dialog or frame.find(EXCHANGE_DIALOG_ROI, "交換確認"):
        out.update(screen="exchange_dialog", cancel=button(frame, "キャンセル", left=True))
        return out
    toast = toast_text(frame)
    if toast:
        out.update(screen="toast", toast=toast)
        return out
    if "時、" in frame.joined(NOTICE_ROI):
        # P 道具、支援的触发横幅（盖在相谈主画面上，或相谈之后盖在行动选择画面、剧情上）：等它离开
        out["screen"] = "notice"
        return out
    if "強化" in label or "削除" in label:
        service = "upgrade" if "強化" in label else "remove"
        out["service"] = service
        action = button(frame, "強化" if service == "upgrade" else "削除", right=True)
        cancel = button(frame, "キャンセル", left=True)
        if action or cancel:
            price = None
            for item in frame.texts(BOTTOM_LOW_ROI):
                if item["box"][0] + item["box"][2] / 2 >= 360 and price is None:
                    price = first_int(item["text"])
            empty = frame.find(EMPTY_DETAIL_ROI, "選択されていません") is not None
            name = None if empty else (frame.texts(DETAIL_NAME_ROIS["list"]) or [None])[0]
            after = None if empty or service != "upgrade" else (frame.texts(DETAIL_AFTER_ROI) or [None])[0]
            out.update(
                screen="list",
                action=action,
                action_price=price,
                cancel=cancel,
                selected=None if empty else (name["text"] if name else None),
                selected_after=after["text"] if after else None,
                rows=card_frames(frame.array, "list"),
            )
            out["cells"] = grid_cells(frame.array, "list", out["rows"])
            return out
        out["screen"] = "transition"
        return out
    exit_box = button(frame, "終了", right=True)
    exchange = button(frame, "交換する")
    if exit_box or exchange:
        # 相谈主画面（左上角的标签可能被任务横幅盖住：此时 P 点数读不到，执行器等它离开）
        row, refresh, spent = (frame.texts(roi) for roi in (SERVICE_ROW_ROI, REFRESH_ROI, P_SPENT_ROI))
        fields = service_fields(row, refresh, spent, refresh_badge(frame.array))
        if fields["upgrade"] is None and fields["remove"] is None:
            # 强化、删除那一行被挡住（买到的卡、P 道具大图显示在中部）：获得物品的弹窗，等它离开
            out["screen"] = "popup"
            return out
        out.update(screen="main", exit=exit_box, exchange=exchange, banner=("相談" not in label) or None)
        out.update({key: fields[key] for key in ("upgrade", "remove", "refreshes")})
        out["refresh"] = refresh_button(frame)
        # 服务按钮的框：按钮名称的第一个字与位置（「強化」约 x 123、「削除」约 x 439，按钮宽约 300）
        for key, word, left in (("upgrade_box", "強", 120), ("remove_box", "削", 440)):
            item = next((i for i in frame.texts(SERVICE_ROW_ROI) if i["text"].startswith(word) and abs(i["box"][0] - left) <= 40), None)
            out[key] = [item["box"][0] - 80, item["box"][1] - 15, 300, item["box"][3] + 30] if item else None
        return out
    if button(frame, "キャンセル", left=True):
        out.update(screen="other_dialog", cancel=button(frame, "キャンセル", left=True))
        return out
    other = story_or_popup(frame)
    if other:
        out["screen"] = other
        return out
    if "まで" in label or "週" in label:
        out["screen"] = "left"
        return out
    if "次へ" in frame.joined([0, 760, 720, 480]):
        # 结果画面（「タップして次へ」、親愛度ボーナス 等）：不是相谈的画面
        out["screen"] = "unknown"
        return out
    out["screen"] = "transition" if not label or "相談" in label else "unknown"
    return out


def refresh_button(frame):
    """「リフレッシュ」按钮（左下，「あと N回」之下）；没有为 None。"""
    item = frame.find([0, 1020, 260, 100], "リフレッシュ")
    return list(item["box"]) if item else None


# ------------------------------------------------------------------ 特别指导


def read_customize(frame):
    """特别指导画面：类别与字段。"""
    label = frame.joined(LABEL_ROI)
    out = {"screen": "unknown", "label": label, "p": p_counter(frame), "spent": p_spent(frame)}
    end = frame.joined(END_DIALOG_ROI)
    if "終了確認" in end or "よろしいですか" in end:
        out.update(screen="end_dialog", confirm=button(frame, "終了", right=True), cancel=button(frame, "キャンセル", left=True))
        return out
    toast = toast_text(frame)
    if toast and "カスタマイズしました" in toast:
        out.update(screen="toast", toast=toast)
        return out
    if "時、" in frame.joined(NOTICE_ROI):
        # P 道具的触发横幅（「スキルカードカスタマイズ時、…」）盖在画面上：等它离开
        out["screen"] = "notice"
        return out
    notice = False
    if button(frame, "実行") or button(frame, "一覧"):
        slots = [tuple(frame.texts(roi) for roi in option_rois(slot)) for slot in range(len(OPTION_LEFT))]
        limits = [tuple(frame.texts(roi) for roi in limit_rois(slot)) for slot in range(len(OPTION_LEFT))]
        fields = customize_fields(
            frame.texts(P_COUNTER_ROI), frame.texts(CUSTOMIZE_COST_ROI), frame.texts(CUSTOMIZE_TITLE_ROI), frame.texts(CUSTOMIZE_MENU_ROI),
            slots, limits, frame.texts(CUSTOMIZE_FOOTER_ROI),
        )
        title = fields.pop("title", None)
        out.update(
            screen="preview",
            notice=notice or None,
            card=title["text"] if title else None,
            options=fields.get("options"),
            cost=fields.get("cost"),
            total_left=fields.get("total_left"),
            cards_left=fields.get("cards_left"),
            selected=selected_option(frame.array),
            execute=button(frame, "実行", right=True),
            back=button(frame, "一覧", left=True),
        )
        return out
    if button(frame, "カスタマイズ") or button(frame, "終了", right=True):
        cards_left = None
        footer = frame.joined([100, 990, 520, 40])
        match = re.search(r"あと(\d+)枚", footer)
        if match:
            cards_left = int(match.group(1))
        menu = frame.texts(CUSTOMIZE_LIST_MENU_ROI)
        if any("カスタマイズメニュー" in item["text"] for item in menu):
            name = (frame.texts(DETAIL_NAME_ROIS["customize"]) or [None])[0]
            out.update(screen="list_selected", card=name["text"] if name else None, menu=list_menu(menu))
        elif frame.find(CUSTOMIZE_PROMPT_ROI, "選んでください"):
            out["screen"] = "list"
        else:
            out["screen"] = "transition"
            return out
        out.update(notice=notice or None, cards_left=cards_left, exit=button(frame, "終了", right=True), customize=button(frame, "カスタマイズ"))
        out["rows"] = card_frames(frame.array, "customize")
        out["cells"] = grid_cells(frame.array, "customize", out["rows"])
        return out
    if button(frame, "キャンセル", left=True):
        out.update(screen="other_dialog", cancel=button(frame, "キャンセル", left=True))
        return out
    other = story_or_popup(frame)
    if other:
        out["screen"] = other
        return out
    if "まで" in label or "週" in label:
        out["screen"] = "left"
        return out
    out["screen"] = "transition" if "特別指導" in label or not label else "unknown"
    return out


def list_menu(items):
    """特别指导列表画面选中卡牌后的菜单：选项名与价格（价格在名称下方）。"""
    labels = [item for item in items if not item["text"].isdigit() and "カスタマイズメニュー" not in item["text"]]
    prices = [item for item in items if item["text"].isdigit()]
    options = []
    for item in sorted(labels, key=lambda item: item["box"][0]):
        cx = item["box"][0] + item["box"][2] / 2
        price = next((int(p["text"]) for p in prices if abs(p["box"][0] + p["box"][2] / 2 - cx) < 120 and p["box"][1] > item["box"][1]), None)
        options.append({"label": item["text"].replace("夕", "タ"), "price": price, "box": list(item["box"])})
    return options


# ------------------------------------------------------------------ 饮料保留


def check_boxes(array):
    """勾选框（Agent 的固定候选与本读取共用 produce/visits.py 的检测）。"""
    from produce.visits import check_boxes as detect

    return detect(array)


def read_drink_keep(frame):
    """
    饮料保留画面：各行（区段、勾选、效果文字、勾选框坐标）、「残す」按钮与「あと N個選択」。区段按「受け取ったドリンク」与
    「手持ちのドリンク」两个标题的位置分；窗口的说明（「…所持数が上限に達しています」「…選んでください」）与图标处的杂字不计入行。
    """
    title = frame.joined(DRINK_TITLE_ROI)
    if "所持上限" not in title:
        return {"screen": "left" if not title else "unknown", "title": title}
    items = frame.texts(DRINK_ITEMS_ROI)
    headers = {key: next((item["box"][1] for item in items if word in item["text"]), None) for key, word in (("received", "受け取った"), ("held", "手持ち"))}
    top = (headers["received"] + 20) if headers["received"] is not None else DRINK_ROWS_TOP
    texts = [
        item for item in items
        if item["box"][0] >= 150 and item["box"][1] >= top and not any(word in item["text"] for word in ("ドリンク", "所持数", "選んでください", "上限"))
    ]
    boxes = [(y, ticked) for y, ticked in check_boxes(frame.array) if y >= top]
    rows = []
    for index, (y, ticked) in enumerate(boxes):
        upper = (boxes[index - 1][0] + y) / 2 if index else top
        lower = (boxes[index + 1][0] + y) / 2 if index + 1 < len(boxes) else DRINK_ROWS_BOTTOM
        if headers["held"] is not None and y > headers["held"] > upper:
            upper = headers["held"] + 20
        if headers["held"] is not None and y < headers["held"] < lower:
            lower = headers["held"]
        # 勾选框在其行的竖直中部：行的文字不超出框中心上下 ROW_REACH 像素（下一行的勾选框在画面外时，其文字不并入本行）
        lines = [item for item in texts if upper <= item["box"][1] + item["box"][3] / 2 < lower and abs(item["box"][1] + item["box"][3] / 2 - y) <= ROW_REACH]
        section = "held" if headers["held"] is not None and y > headers["held"] else "received" if headers["received"] is not None else None
        rows.append({
            "section": section,
            "ticked": ticked,
            "text": "".join(item["text"] for item in reading_order(lines)),
            "box": [DRINK_CHECK_COLUMN[0], int(y) - 20, DRINK_CHECK_COLUMN[1] - DRINK_CHECK_COLUMN[0], 40],
        })
    left = re.search(r"あと(\d+)個", frame.joined(BOTTOM_LOW_ROI))
    return {
        "screen": "keep",
        "rows": rows,
        "keep": button(frame, "残す"),
        "left": int(left.group(1)) if left else None,
        "headers": headers,
        # 列表还有下文（收到两瓶时）：最下一行贴近列表底部，或最下一个勾选框之下还有文字（其勾选框在画面外），需要滚动读全
        "cut": bool(boxes) and (
            boxes[-1][0] > DRINK_ROWS_BOTTOM - 70 or any(item["box"][1] + item["box"][3] / 2 > boxes[-1][0] + ROW_REACH for item in texts)
        ),
    }


# ------------------------------------------------------------------ 卡牌编辑


def read_deck_edit(frame):
    """卡牌编辑（事件或效果选卡强化、删除等）：画面标签、详情面板的卡牌名与动作按钮。"""
    label = frame.joined(LABEL_ROI)
    out = {"screen": "unknown", "label": label}
    kind = next((key for key, word in (("strengthen", "強化"), ("delete", "削除"), ("copy", "コピー"), ("exchange", "変換")) if word in label), None)
    if kind is None:
        out["screen"] = "transition" if not label else "left"
        return out
    out["type"] = kind
    dialog = frame.joined(DIALOG_ROI)
    if "しますか" in dialog:
        # P 的增减行（「450 → 350」）：相谈的付费服务的确认框，效果的免费选卡没有
        paid = any(first_int(item["text"]) is not None for item in frame.texts(EXCHANGE_P_ROI)) or "Pポイント" in dialog
        out.update(screen="dialog", confirm=button(frame, label[-2:], right=True), cancel=button(frame, "キャンセル", left=True), paid=paid)
        return out
    empty = frame.find(EMPTY_DETAIL_ROI, "選択されていません") is not None
    name = None if empty else (frame.texts(DETAIL_NAME_ROIS["list"]) or [None])[0]
    action = button(frame, {"strengthen": "強化", "delete": "削除", "copy": "コピー", "変換": "変換", "exchange": "変換"}[kind])
    cancel = button(frame, "キャンセル", left=True)
    # 相谈的强化、删除列表（付费：按钮正下方有价格，左侧有「キャンセル」）不是事件或效果的选卡；价格只认按钮正下方的数字
    price = None
    if action:
        ax = action[0] + action[2] / 2
        for item in frame.texts(BOTTOM_LOW_ROI):
            cx = item["box"][0] + item["box"][2] / 2
            # 价格是按钮下方的一小块（宽不过约 220）且为正数；模糊背景上横跨全宽的「000」之类不算
            value = first_int(item["text"])
            if abs(cx - ax) <= 80 and item["box"][2] <= 220 and action[1] + 25 <= item["box"][1] <= action[1] + 95 and value:
                price = value
    paid = cancel is not None or price is not None
    out.update(
        screen="list_paid" if paid else "list_free", selected=None if empty else (name["text"] if name else None), action=action,
        cancel=cancel, price=price, rows=card_frames(frame.array, "list", 640, 1120),
    )
    # 找卡要点格：各格的中心与指纹（与相谈列表同一网格）
    out["cells"] = grid_cells(frame.array, "list", out["rows"])
    return out


READERS = {"consult": read_consult, "customize": read_customize, "drink_keep": read_drink_keep, "deck_edit": read_deck_edit}


# 饮料保留的第二个读取（hiro_drinks.HiroDrinks，GHL 的 docs/maagakumasu/NO_LLM.md §18）：用它的进程设定；None 为只用本读取
HIRO_DRINKS = None
# Hiro 的行高与本读取的勾选框中心之差的上限：贴底的行实测差 34，相邻两行相距至少约 80（另一会话 legend/hiro-drink 的测量，
# GHL 的 HIRO_READERS.md §10）
HIRO_ROW_REACH = 40


def merge_hiro_drinks(reading, hiro):
    """
    饮料保留：行、区段、饮料名与「列表还有下文」取 Hiro 的读取（在存档的标注帧上 243 行全对，含贴底的行），勾选框与勾选状态
    取本读取（Hiro 不读）。两者按高度对齐：Hiro 的行与本读取的勾选框中心相差不过 HIRO_ROW_REACH；贴底的行可能没有可见的勾选框
    （box、ticked 为 None）。Hiro 没有读到、本读取有勾选框的行仍保留（name 为 None）；两者都没有读出的贴底行不作为一行。
    Hiro 的读取缺失或出错时原样返回。
    """
    if reading.get("screen") != "keep" or not hiro or hiro.get("rows") is None:
        return reading
    ours = list(reading.get("rows") or [])
    center = lambda row: row["box"][1] + row["box"][3] / 2
    used, rows = set(), []
    for item in hiro["rows"]:
        near = [k for k in range(len(ours)) if k not in used and abs(center(ours[k]) - item["y"]) <= HIRO_ROW_REACH]
        match = min(near, key=lambda k: abs(center(ours[k]) - item["y"])) if near else None
        own = ours[match] if match is not None else None
        if match is not None:
            used.add(match)
        if own is None and not item.get("name"):
            # 贴底的行，Hiro 认不出、本读取也没有：不作为一行（列表仍算有下文，执行器滚动之后读整行）
            continue
        rows.append({
            "section": item["section"],
            "ticked": own["ticked"] if own else None,
            "text": own["text"] if own else "",
            "box": own["box"] if own else None,
            "name": item.get("name") or None,
            "drink_id": item.get("drink_id"),
            "y": item["y"],
        })
    for k, own in enumerate(ours):
        if k not in used:
            rows.append(dict(own, name=None, drink_id=None, y=int(center(own))))
    rows.sort(key=lambda row: row["y"])
    # 「列表还有下文」取两者任一（多一次滚动，不会少读一行；HIRO_READERS.md §10：只有 Hiro 这么说的 10 帧都对）
    merged = dict(reading, rows=rows, cut=bool(reading.get("cut")) or not hiro.get("complete"), reader="hiro+ours")
    if merged.get("left") is None and hiro.get("select_left") is not None:
        merged["left"] = hiro["select_left"]
    return merged


def read_visit(kind, array, ocr, frame=None):
    """按请求种类读取画面；返回字段字典（含 screen）。frame 为截图的路径：饮料保留在设了 HIRO_DRINKS 时并入 Hiro 的读取。"""
    reading = READERS[kind](Frame(array, ocr))
    if kind == "drink_keep" and HIRO_DRINKS is not None and frame is not None and reading.get("screen") == "keep":
        reading = merge_hiro_drinks(reading, HIRO_DRINKS.read(frame))
    return reading
