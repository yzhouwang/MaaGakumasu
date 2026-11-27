"""把一帧战斗画面的离线识别结果整理为 GHL（gakumas-headless-lab）的实况帧 LiveFrame。

GHL 的影子回放与决策模型按 LiveFrame 读取战斗状态（src/bridge/maaShadow.ts）：
- t：剩余回合（大号数字，含当前回合）；tAdd：日程外追加的回合；
- toClear：课程 CLEAR 前还差的分数；bonus：CLEAR 后的传说加成计数（分数 − CLEAR）；score：考试分数；
- st：体力；g：元气；
- b：Buff（goodImpressionTurns、motivation、halfCostTurns、doubleCostTurns、nullifyDebuff），未显示为 0；另有 Sense 的
  好调 goodConditionTurns、绝好调 perfectConditionTurns 与集中 concentration，senseBuffs 为 True 表示读了它们：读到的
  数值 GHL 照用，未显示的沿用回放的值（褪色的绝好调在浅色背景上可能匹配不上模板；此前的读数不含它们）；
- gib：好印象增加量 [百分比, 回合]；gie：好印象效果百分比；sb：得分提升 [百分比, 回合或 None]；
- hand：手牌名（从左到右，「+」为强化，读不出为「?」）。
  四五张手牌叠放时，右邻的牌盖住卡名末尾与卡面右缘的「+」：认出基础名而看不到强化标记的牌记为「基础名+?」，
  是该牌或其强化版，由 GHL 按它所记的牌组判断。
  スキルカードサポート（支援卡头像加红「+」的角标）只在牌留在手牌中时把它提高一级（两张支援卡都成功时两级），
  牌组里的牌不变。带角标的牌按显示的等级加「!」：「X+!」「X++!」「X+++!」，GHL 按牌组中这张牌自己的等级
  算出支援卡加了几级（GHL 规则集 r11 的 SUPPORT-ASSIST）。「++」「+++」只能来自支援卡，没认出角标时也加「!」。

另附 slots：每张手牌对应的请求候选 id（可出的牌为 card_N，不可出的为 unplayable_N），GHL 据此把手牌位置对应到候选；

另附 drinks：饮料槽中的饮料名（从左到右；没有登记图标的饮料为「?」），GHL 用来对应饮料候选；
buffsComplete：Buff 列末尾出现「⋮」（显示不下）或被提示框盖住时为 False，此时 b 中没有的 Buff 不能当作 0；
turnTypes：考试从当前回合起各剩余回合的属性（回合环色段），读到的段数与剩余回合一致时才给出；
lesson：课程的属性与 SP（右上角参数图标颜色、圆环上方的 SP 标记）；exam：考试当前回合的属性与倍率。

读不到的字段为 None，并列入 unknown，不按常见值补齐。仅供本地开发调试的外部决策者与离线评估使用。
"""

from produce.state import overlap_ratio
from produce.console import card_name

# 课程右上角参数框的属性图标（取样区域 [520, 48, 24, 24]）：Vi 橙、Vo 粉、Da 蓝。CLEAR 后该处换成
# 「レジェンドボーナス」计数框，不再有属性图标。
LESSON_ICON = (520, 48, 24, 24)
# 课程圆环上方：SP 课程有「SP」标记（OCR 多读作「LS?」「L+S」）。
LESSON_SP_ROI = [320, 30, 90, 45]

# スキルカードサポート的角标：卡面右侧的支援卡头像，外框是红到橙的渐变（RGB 255, 57~107, 109~91）。按 720 宽画面、以卡牌框左上角为
# 原点，上边在 y 50~53、左边在 x 132~135。只查这两条边的连续色线：花束等卡面的红色连不成直线。九局实况 2,577 张牌里，
# 两条边的连续率只有 0（2,274 张）或 0.81 以上（303 张）。
ASSIST_TOP = (49, 56, 141, 178)
ASSIST_LEFT = (58, 96, 130, 138)
ASSIST_MIN_LINE = 0.7
# 右邻的牌盖住这条线以内时看不到角标（五张手牌），不作判断。
ASSIST_MIN_VISIBLE = 150

# 与 GHL 引擎字段同名的 Buff，数值即层数或回合。
GHL_BUFFS = ("goodImpressionTurns", "motivation", "halfCostTurns", "doubleCostTurns", "nullifyDebuff", "goodConditionTurns", "perfectConditionTurns", "concentration")


def field_value(state, key):
    return ((state.get("fields") or {}).get(key) or {}).get("value")


def assist_badge(array, box, visible_width=None):
    """
    手牌右上方有没有スキルカードサポート的角标（array 为 BGR 画面）。

    Args:
        array: 720 宽的 BGR 画面。
        box: 卡牌框 [x, y, 宽, 高]。
        visible_width: 没被右邻的牌盖住的宽度；不给时按整张牌。

    Returns:
        bool | None: 看不到角标所在的位置时为 None。
    """
    x, y, width, _ = box
    visible = width if visible_width is None else min(width, visible_width)
    if visible < ASSIST_MIN_VISIBLE:
        return None
    blue, green, red = (array[..., k] for k in range(3))
    match = (red >= 245) & (green >= 50) & (green <= 115) & (blue >= 85) & (blue <= 115)
    top0, top1, col0, col1 = ASSIST_TOP
    col1 = min(col1, visible)
    top = match[y + top0 : y + top1, x + col0 : x + col1].any(axis=0)
    row0, row1, left0, left1 = ASSIST_LEFT
    left = match[y + row0 : y + row1, x + left0 : x + left1].any(axis=1)
    return bool(top.size and left.size and top.mean() >= ASSIST_MIN_LINE and left.mean() >= ASSIST_MIN_LINE)


def mark_assists(array, cards):
    """给每张牌记上 assist：スキルカードサポート的角标（True / False；被右邻盖住时为 None）。"""
    ordered = sorted(cards, key=lambda card: card["box"][0])
    for index, card in enumerate(ordered):
        following = ordered[index + 1]["box"][0] - card["box"][0] if index + 1 < len(ordered) else None
        card["assist"] = assist_badge(array, card["box"], following)


def hand_names(cards):
    """
    按卡牌框从左到右给出手牌名；身份未确认的牌记为「?」，认出基础名而看不到强化标记的牌记为「基础名+?」，
    带スキルカードサポート角标的牌按显示的等级记为「X+!」「X++!」「X+++!」。
    """
    names = []
    for card in sorted(cards, key=lambda card: card["box"][0]):
        identity = card.get("identity") or {}
        if identity.get("database_card_id") and identity.get("status") == "matched":
            name = card_name(identity)
            # 角标加一个「+」的牌，牌组里通常是基础版（四张叠放时右邻的牌可能盖住第二个「+」，由 GHL 按牌组判断）；
            # 本来就强化过的牌显示「++」，走下面的 extra_upgrade_markers。
            names.append(name + "!" if card.get("assist") and name.endswith("+") else name)
        elif identity.get("database_card_id") and identity.get("unknown_reason") == "extra_upgrade_markers":
            # 「++」「+++」：库中最高只有「+」，游戏最高到「+++」。战斗中的强化只把基础版强化为「+」，只有支援卡让牌超过「+」，
            # 所以没认出角标（卡牌半透明或变暗）或角标被右邻盖住时也按显示的等级记「!」。读出四个以上「+」是误读，按库名记。
            plus = identity.get("observed_plus_count") or 0
            if plus in (2, 3):
                names.append((identity.get("base_name") or identity["database_name"].rstrip("+")) + "+" * plus + "!")
            else:
                names.append(identity["database_name"])
        elif identity.get("database_card_id") and identity.get("status") == "base_match_variant_unresolved":
            # 叠放的手牌只露出卡名前段（upgrade_not_visible_in_overlap），或两个识别视图的强化标记不一致。
            names.append((identity.get("base_name") or identity["database_name"].rstrip("+")) + "+?")
        else:
            names.append("?")
    return names


def drink_names(state, drink_boxes=None):
    """饮料槽从左到右的饮料名；给出信箱候选的饮料框时逐框对应，框内没有登记图标的饮料记为「?」。"""
    drinks = state.get("drinks") or []
    if not drink_boxes:
        return [drink["name"] or "?" for drink in drinks]
    names = []
    for box in sorted(drink_boxes, key=lambda box: box[0]):
        hit = next((drink for drink in drinks if overlap_ratio(drink["box"], box) >= 0.45), None)
        names.append((hit or {}).get("name") or "?")
    return names


def lesson_attribute(array):
    """课程属性：右上角参数图标的平均颜色（BGR）。"""
    x, y, width, height = LESSON_ICON
    blue, green, red = (float(value) for value in array[y : y + height, x : x + width].reshape(-1, 3).mean(axis=0))
    if blue > red:
        return "Da"
    if red > 200 and green > 180:
        return "Vi"
    if red > 200 and blue > 160:
        return "Vo"
    return None


def read_battle_request(vision, catalog, image, request):
    """
    读一条战斗决策请求：可出与不可出的牌合起来是整手牌，饮料按请求的饮料候选框对应。

    Returns:
        tuple: (OfflineVision.analyze 的结果, GHL 实况帧；课程帧另附 lesson，考试帧另附 exam)
    """
    from produce.analysis import normalized_image

    candidates = [
        {"candidate_id": item["id"], "box": item["box"], "label": item.get("detector_label"), "in_hand_region": True}
        for item in request["candidates"]
        if item["id"].startswith("card_")
    ]
    candidates += [
        {"candidate_id": f"unplayable_{index}", "box": box, "label": "useless", "in_hand_region": True}
        for index, box in enumerate((request.get("state") or {}).get("unplayable_card_boxes") or [])
    ]
    result = vision.analyze(image, catalog, candidates)
    mark_assists(normalized_image(image), result.get("cards") or [])
    frame = ghl_frame(result, [item["box"] for item in request["candidates"] if item["id"].startswith("drink_")])
    if frame["layout"] == "lesson":
        array = normalized_image(image)
        sp = any("S" in item["text"] for item in vision._read_title(array, LESSON_SP_ROI))
        frame["lesson"] = {"attr": lesson_attribute(array) if frame.get("bonus") is None else None, "sp": sp}
    elif frame["layout"] == "exam":
        state = result.get("battle_state") or {}
        frame["exam"] = {"attr": field_value(state, "attribute"), "mult": field_value(state, "attribute_multiplier_percent")}
    return result, frame


def ghl_frame(result, drink_boxes=None):
    """
    Args:
        result: OfflineVision.analyze 的结果（cards 与 battle_state）。
        drink_boxes: 信箱请求中饮料候选的框，可选；给出时没有登记图标的饮料也占位为「?」。

    Returns:
        dict: LiveFrame 字段，外加 layout（lesson / exam / None）与 unknown（读不到的字段名）。
    """
    state = result.get("battle_state") or {}
    layout = state.get("layout") or ("exam" if state.get("hud_present") else None)
    frame = {"layout": layout, "t": field_value(state, "turns_remaining"), "st": field_value(state, "stamina"), "g": field_value(state, "genki")}
    added = field_value(state, "turns_added")
    if added:
        frame["tAdd"] = added
    if layout == "lesson":
        if field_value(state, "lesson_bonus") is not None:
            frame["bonus"] = field_value(state, "lesson_bonus")
        else:
            frame["toClear"] = field_value(state, "lesson_to_clear")
    else:
        frame["score"] = field_value(state, "score")
    buffs, score_buffs = {}, []
    for buff in state.get("buffs") or []:
        if buff["key"] in GHL_BUFFS:
            buffs[buff["key"]] = buff["value"]
        elif buff["key"] == "scoreBuffPercent":
            score_buffs.append([buff["value"], buff.get("duration")])
        elif buff["key"] == "goodImpressionGainPercent":
            frame.setdefault("gib", []).append([buff["value"], buff.get("duration")])
        elif buff["key"] == "goodImpressionEffectPercent":
            frame["gie"] = buff["value"]
    frame["b"] = buffs
    frame["senseBuffs"] = True
    frame["buffsComplete"] = not (state.get("buffs_overflow") or state.get("buffs_occluded"))
    if score_buffs:
        frame["sb"] = score_buffs
    cards = sorted(result.get("cards") or [], key=lambda card: card["box"][0])
    frame["hand"] = hand_names(cards)
    frame["slots"] = [card.get("candidate_id") for card in cards]
    frame["drinks"] = drink_names(state, drink_boxes)
    ring = state.get("turn_ring") or {}
    if ring.get("status") == "observed":
        frame["turnTypes"] = ring["remaining"]
    anomaly = anomaly_block(state)
    if anomaly is not None:
        frame["anomaly"] = anomaly
    frame["unknown"] = sorted(key for key, value in frame.items() if value is None)
    return frame


# 非凡（アノマリー）HUD 的字段（agent/produce/state.py ANOMALY_FIELDS）在 GHL 帧中的键名。
ANOMALY_KEYS = (
    ("stance", "stance"),
    ("stance_stage", "stage"),
    ("full_power_charge", "fullPowerCharge"),
    ("next_stance", "nextStance"),
    ("transition_after_turns", "turnsToNext"),
    ("held_cards_count", "held"),
    ("held_cards_capacity", "heldCap"),
)


def anomaly_block(state):
    """读取器读到非凡 HUD 的任一字段时返回 GHL 的 anomaly 字段，否则返回 None（逻辑与感性的帧不变）。

    姿态图标确认时给出全部字段；未确认时（例如还没有模板的「のんびり」，或没有预告的通常姿态）姿态、阶段、全力值、
    下一姿态与回合为 None，单独读到的保留张数与热意照样给出。读不到的字段为 None，从不当作 0；热意取自 Buff 列，
    未列出时为 None（是否为 0 由 GHL 判断）。GHL 用姿态、阶段、全力值与热意重设回放的状态；保留卡只给张数，
    GHL 只拿它核对自己的保留区，不改写。
    """
    anomaly = state.get("anomaly") or {}
    enthusiasm = next((buff["value"] for buff in state.get("buffs") or [] if buff["key"] == "enthusiasm"), None)
    if anomaly.get("hud_present"):
        block = {target: (anomaly.get(source) or {}).get("value") for source, target in ANOMALY_KEYS}
    else:
        held = {target: (anomaly.get(source) or {}).get("value") for source, target in ANOMALY_KEYS if target in ("held", "heldCap")}
        if held.get("held") is None and enthusiasm is None:
            return None
        block = {target: None for _, target in ANOMALY_KEYS}
        block.update(held)
    block["enthusiasm"] = enthusiasm
    return block
