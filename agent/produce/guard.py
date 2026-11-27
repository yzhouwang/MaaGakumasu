"""点击守卫：相谈、特别指导、饮料保留、卡牌编辑画面上每次点击前的检查（GHL 的 docs/maagakumasu/NO_LLM.md §6）。

点击在以下情况被拒绝，不论由谁决定：
1. 落在画面顶部状态栏（y < 150）或底部菜单栏（y ≥ 1200）；不在默认安全区域内的点击须给出目标文字（expect）并在目标处读到；
2. 目标处的文字含 FORBIDDEN 中的任一词（付费货币、购买、丢弃、放弃培育）；
3. 画面是危险弹窗（画面中任意位置读到 FORBIDDEN 中的词），目标文字又不是「キャンセル」或「閉じる」。

识别只用传入的 ocr(image, roi) -> [{"text", "confidence", "box"}]：Agent 中由 live_ocr 经 MaaFramework 识别，测试与离线检查可传入替身。
守卫只读画面，不点击；拒绝时由调用方记录并重新询问。
"""

import unicodedata
from collections import namedtuple

FORBIDDEN = ("ジュエル", "購入", "課金", "有償", "破棄", "捨てる", "リタイア")
# 目标文字须在包含点击点的文字框中（框向外放宽的像素：按钮比其文字宽、高）
EXPECT_MARGIN = (60, 30)
SAFE_BUTTONS = ("キャンセル", "閉じる")
# 画面带：顶部状态栏以下、底部菜单栏以上（危险弹窗的文字都在其中）
SCREEN_BAND = [0, 90, 720, 1110]
# 购买（L5）之前，交換確認对话框同样只允许「キャンセル」「閉じる」
DANGEROUS_DIALOGS = ("交換確認",)
# 绝不点击的区域：顶部状态栏（可打开审查基准等面板）与底部菜单栏（可进入放弃培育等菜单）
NO_TAP_ABOVE, NO_TAP_BELOW = 150, 1200
# 自由点击的目标窗口（以点为中心的宽、高）
WINDOW = (200, 80)
CONFIDENCE = 0.6


# ok：是否允许；why：拒绝的原因；texts：读到的文字；area：因位置拒绝（不在安全区域或在状态栏、菜单栏，未读文字）
Verdict = namedtuple("Verdict", "ok why texts area")


def normalize(text):
    return unicodedata.normalize("NFKC", text or "").strip()


def live_ocr(context):
    """Agent 内的 OCR：经 MaaFramework 识别给定区域，返回与离线识别相同格式的文字列表。"""

    def ocr(image, roi):
        detail = context.run_recognition(
            "ProduceGuardOcr", image, pipeline_override={"ProduceGuardOcr": {"recognition": "OCR", "roi": [int(v) for v in roi]}}
        )
        results = detail.all_results if detail else []
        return [{"text": normalize(item.text), "confidence": float(item.score), "box": [int(v) for v in item.box]} for item in results]

    return ocr


def clip_roi(roi, width=720, height=1280):
    x, y, w, h = roi
    x0, y0 = max(0, int(x)), max(0, int(y))
    x1, y1 = min(width, int(x + w)), min(height, int(y + h))
    return [x0, y0, max(1, x1 - x0), max(1, y1 - y0)]


def target_roi(point, box=None):
    """点击目标的识别区域：候选的框（与点击点所在的窗口取并集，框过小时也能读到按钮文字），否则以点为中心的窗口。"""
    x, y = point
    w, h = WINDOW
    window = [x - w // 2, y - h // 2, w, h]
    if box and box[2] > 0 and box[3] > 0:
        bx, by, bw, bh = box
        x0, y0 = min(bx, window[0]), min(by, window[1])
        x1, y1 = max(bx + bw, window[0] + w), max(by + bh, window[1] + h)
        # 框很大时（例如网格区域）只取窗口
        if bw * bh <= 4 * w * h:
            return clip_roi([x0, y0, x1 - x0, y1 - y0])
    return clip_roi(window)


def in_areas(point, areas):
    x, y = point
    return any(ax <= x <= ax + aw and ay <= y <= ay + ah for ax, ay, aw, ah in areas)


def check(ocr, image, point, *, box=None, expect=None, safe_areas=None, checks=None):
    """
    点击前的检查，返回 Verdict(ok, why, texts, area)：texts 为读到的文字 {"target": [...], "screen": [...]}，
    area 为真表示因位置拒绝（未读文字）。

    Args:
        point: 点击坐标 (x, y)。
        box: 候选的框 [x, y, w, h]；目标文字在框（与点击窗口）内读取。
        expect: 目标处应有的文字（例如「終了」）；给出时须读到，否则拒绝。
        safe_areas: 默认安全区域；点击在其外时须给出 expect。
        checks: 画面上另须读到的文字 [{"roi": [x, y, w, h], "text": ...}]（画面标签、确认框标题、卡牌名等），逐个核对。
    """
    x, y = point
    texts = {"target": [], "screen": []}
    if y < NO_TAP_ABOVE or y >= NO_TAP_BELOW:
        return Verdict(False, f"({x}, {y}) 在顶部状态栏或底部菜单栏", texts, True)
    if safe_areas is not None and not in_areas(point, safe_areas) and not expect:
        return Verdict(False, f"({x}, {y}) 不在安全区域，且没有给出目标文字", texts, True)
    items = [item for item in ocr(image, target_roi(point, box)) if item["confidence"] >= CONFIDENCE]
    target = [item["text"] for item in items]
    texts["target"] = target
    joined = "".join(target)
    hit = next((word for word in FORBIDDEN if word in joined), None)
    if hit:
        return Verdict(False, f"目标处有「{hit}」", texts, False)
    if expect:
        want = normalize(expect)
        holders = [item for item in items if want in normalize(item["text"])]
        if not holders:
            return Verdict(False, f"目标处读不到「{expect}」（读到 {target}）", texts, False)
        mx, my = EXPECT_MARGIN
        if not any(b[0] - mx <= x <= b[0] + b[2] + mx and b[1] - my <= y <= b[1] + b[3] + my for b in (item["box"] for item in holders)):
            return Verdict(False, f"「{expect}」不在点击点处（{[item['box'] for item in holders]}）", texts, False)
    for item in checks or []:
        roi = item.get("roi")
        wants = [normalize(text) for text in (item.get("any") or [item.get("text")]) if text]
        found = "".join(entry["text"] for entry in ocr(image, clip_roi(roi)) if entry["confidence"] >= CONFIDENCE) if roi else ""
        texts.setdefault("checks", []).append(found)
        seen = normalize(found).replace(" ", "").upper()
        if not wants or not any(want.upper() in seen for want in wants):
            return Verdict(False, f"画面上读不到「{'／'.join(wants)}」（{roi} 读到「{found}」）", texts, False)
    screen = [item["text"] for item in ocr(image, SCREEN_BAND) if item["confidence"] >= CONFIDENCE]
    texts["screen"] = screen
    danger = next((word for word in FORBIDDEN + DANGEROUS_DIALOGS if word in "".join(screen)), None)
    if danger and not any(word in joined for word in SAFE_BUTTONS):
        return Verdict(False, f"画面有「{danger}」，只允许「キャンセル」或「閉じる」", texts, False)
    return Verdict(True, "", texts, False)
