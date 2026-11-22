"""使用 Maa 原生 OCR 和配置中的绿幕模板读取对局状态。"""

import re
import json
import math
import hashlib
import unicodedata
from pathlib import Path

import numpy as np

STATE_FIELDS = (
    "turns_remaining",
    "turns_added",
    "score",
    "stamina",
    "genki",
    "attribute",
    "attribute_multiplier_percent",
    "lesson_to_clear",
    "lesson_to_perfect",
    "lesson_bonus",
)
# 考试 HUD：剩余回合环、追加回合的「+N」胶囊、体力与元气。体力区域放宽并按数字中心筛选，
# 过窄的区域会把体力心形图标的一半与数字连读（如 7 读成 27）。
# 元气数字压在体力条的圆形末端上：三位数以上时首位数字盖住末端，genki 的两个窄框只见后两位（508 读作 8，
# 2026-10-30 篠澤広【光景】的实况）。元气取整数框 genki_whole 只识别不检测的整个数，窄框用来核对末几位
# （exam_genki_field）。整数框不做文字检测：检测会在末端边缘把数字拆开或截断（194 读作「9」「4」，207 读作「20」），
# 框再往左还会把末端读成首位数字（475 读作 2475）；一两位数时露出的末端读成数字前的「D」或「0」（D45、045）。
EXAM_HUD = {
    "turns": ([20, 55, 80, 70], [32, 69, 60, 46]),
    "added": [95, 115, 85, 45],
    "stamina": [530, 195, 130, 64],
    "genki": ([643, 170, 72, 43], [648, 172, 67, 40]),
    "genki_whole": [622, 172, 76, 40],
}
# 课程 HUD：左上「残りターン数」框（追加回合显示为「5+1」，日程结束后为「0+2」）、中央圆环
# 「CLEARまで」或 CLEAR 后的「PERFECTまで」、CLEAR 后右上角的「レジェンドボーナス」计数；
# 体力与元气比考试 HUD 高约 40 像素。
LESSON_HUD = {
    "label": [20, 28, 170, 44],
    "turns": [70, 58, 110, 58],
    "goal_label": [270, 88, 180, 34],
    "goal": [280, 108, 160, 72],
    "bonus": [500, 30, 210, 60],
    "stamina": [530, 150, 130, 70],
    "genki": [636, 126, 64, 46],
}
# 体力数字位于心形图标右侧，按识别框中心横坐标筛选，排除图标与右侧 P 道具计数。
STAMINA_CENTER_X = (560, 640)
# 课程的 Buff 列比考试高约 13 像素，第一个图标会越出模板登记的区域上沿；考试 Buff 列上方是 P 道具
# 触发预告的大图标，不放宽。
BUFF_COLUMN = {"lesson": ([0, 210, 84, 560], 250), "exam": (None, 263)}
# Buff 图标排在固定的格位上：第一个图标的中心（课程 255、考试 263）起每格 61.4 像素。褪色模板的低对比度图标也会在两个
# 图标之间取得高分，并读到邻格的数值（2026-11 的 Sense 实况：绝好调 1 被读成 3、8 被另一处的 1 盖掉），离格位超过
# BUFF_SLOT_TOLERANCE 像素的命中不算。九局 Sense 实况的常规模板命中都在 2 像素以内。
BUFF_SLOT_CENTER = {"lesson": 255, "exam": 263}
BUFF_SLOT_PITCH = 61.4
BUFF_SLOT_TOLERANCE = 5
# Buff 列显示不下时末尾出现竖排三点「⋮」，OCR 读作「000」「doo」等窄而高的文字。
BUFF_OVERFLOW_ROI = [20, 690, 60, 110]
# Buff 数值文字所在的列；P 道具触发预告（「好印象が15以上の場合…」）、技能卡说明框与 Buff 名提示会盖住这一列。
# 不含右侧的出牌提示（「もう一枚使用」）、列下方的「スキルカード使用数追加」与课程圆环下的「CLEAR」。
BUFF_TEXT_ROI = [56, 200, 180, 560]
# 考试剩余回合环：中心与色段所在半径。每回合一段（中间考试 10 段、最终考试 12 段），自正上方标记处起逆时针，
# 橙为 Vi、粉为 Vo、蓝为 Da；已过的回合原位变暗，不旋转。
TURN_RING = {"center": (62, 90), "radius": 41, "segments": (10, 12)}
ANOMALY_FIELDS = (
    "stance",
    "stance_stage",
    "full_power_charge",
    "next_stance",
    "transition_after_turns",
    "held_cards_count",
    "held_cards_capacity",
)
STANCE_NAMES = {"strength": "强气", "preservation": "温存", "fullPower": "全力", "none": "通常"}


def unknown_field(reason="not_observed", roi=None, raw=None):
    return {"value": None, "status": "unknown", "reason": reason, "roi": roi, "raw_ocr": raw or [], "confidence": None}


def number_field(raw, roi, *, maximum, percent=False, minimum_confidence=0.70):
    values = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        pattern = r"\d[\d,]*\s*%" if percent else r"[(), .]*\d[\d,]*[(), .]*"
        if not re.fullmatch(pattern, text) or item["confidence"] < minimum_confidence:
            continue
        value = int(re.sub(r"\D", "", text))
        if value <= maximum:
            values.append((value, item["confidence"]))
    if len({value for value, _ in values}) != 1:
        return unknown_field("missing_or_ambiguous_number", roi, raw)
    value, confidence = max(values, key=lambda item: item[1])
    return {"value": value, "status": "observed", "confidence": confidence, "roi": roi, "raw_ocr": raw}


def centered(raw, x_range):
    """只保留识别框中心横坐标落在 x_range 内的文字。"""
    return [item for item in raw if x_range[0] <= item["box"][0] + item["box"][2] / 2 <= x_range[1]]


def turn_fields(raw, roi):
    """解析剩余回合与追加回合：「8」「5+1」「0+2」或分开识别的「5」「+1」。"""
    tokens = [item for item in sorted(raw, key=lambda item: item["box"][0]) if item["confidence"] >= 0.70]
    text = " ".join(unicodedata.normalize("NFKC", item["text"]).strip() for item in tokens)
    match = re.fullmatch(r"(\d{1,2})\s*(?:\+\s*(\d{1,2}))?", text)
    if not match:
        return unknown_field("missing_or_ambiguous_turns", roi, raw), unknown_field("missing_or_ambiguous_turns", roi, raw)
    confidence = min(item["confidence"] for item in tokens)
    turns = {"value": int(match.group(1)), "status": "observed", "confidence": confidence, "roi": roi, "raw_ocr": raw}
    added = {"value": int(match.group(2) or 0), "status": "observed" if match.group(2) else "not_shown", "confidence": confidence, "roi": roi, "raw_ocr": raw}
    return turns, added


def added_turns_field(raw, roi):
    """考试剩余回合环下方的「+N」胶囊；未显示时为 0（not_shown）。"""
    values = []
    for item in raw:
        match = re.fullmatch(r"\+\s*(\d{1,2})", unicodedata.normalize("NFKC", item["text"]).strip())
        if match and item["confidence"] >= 0.70:
            values.append((int(match.group(1)), item["confidence"]))
    if len({value for value, _ in values}) > 1:
        return unknown_field("ambiguous_added_turns", roi, raw)
    if not values:
        return {"value": 0, "status": "not_shown", "confidence": None, "roi": roi, "raw_ocr": raw}
    value, confidence = max(values, key=lambda item: item[1])
    return {"value": value, "status": "observed", "confidence": confidence, "roi": roi, "raw_ocr": raw}

def buff_column_occluded(raw):
    """Buff 列中出现长句（提示框）时，被盖住的 Buff 读不到，不能当作 0。数值文字都很短，次数类（「ターン内1回」「レッスン中1回」）除外。"""
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        if item["confidence"] >= 0.70 and len(re.sub(r"[\d%+.\s]", "", text)) >= 5 and not re.fullmatch(r"(?:[タ夕][ー一-]ン内|レッスン中|試験中)\d*回", text):
            return True
    return False


def on_buff_slot(box, layout):
    """图标框的中心是否在 Buff 列的格位上（BUFF_SLOT_CENTER）。"""
    first = BUFF_SLOT_CENTER.get(layout, BUFF_SLOT_CENTER["exam"])
    center = box[1] + box[3] / 2
    slot = round((center - first) / BUFF_SLOT_PITCH)
    return slot >= 0 and abs(center - (first + slot * BUFF_SLOT_PITCH)) <= BUFF_SLOT_TOLERANCE


def buff_overflow(raw):
    """Buff 列末尾是否有「⋮」：有则未显示的 Buff 不能当作 0。"""
    return any(
        re.fullmatch(r"[0oOdD]{2,3}", unicodedata.normalize("NFKC", item["text"]).strip()) and item["box"][2] <= 16 and item["box"][3] >= 18
        for item in raw
    )


def buff_overflow_dots(array, roi=None):
    """
    按像素找 Buff 列末尾的「⋮」：三个深色描边的白点（各约 4×3 像素）竖排，间距约 7 像素。背景花哨时 OCR 常读不出它
    （2026-11-19 的篠澤広决赛，列中第八个图标之后的得分提升被藏起，OCR 只在一半的帧上读到「⋮」）。

    Args:
        array: 720×1280 画面（三通道）。
        roi: [x, y, w, h]，默认 BUFF_OVERFLOW_ROI。

    Returns:
        bool: 是否找到。
    """
    x0, y0, width, height = roi or BUFF_OVERFLOW_ROI
    region = np.asarray(array[y0 : y0 + height, x0 : x0 + width], dtype=np.int32)
    bright = region.min(axis=2) > 200
    dark = region.max(axis=2) < 90
    seen = np.zeros_like(bright)
    dots = []
    for y in range(height):
        for x in range(width):
            if not bright[y, x] or seen[y, x]:
                continue
            stack, cells = [(y, x)], []
            seen[y, x] = True
            while stack:
                cy, cx = stack.pop()
                cells.append((cy, cx))
                for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                    if 0 <= ny < height and 0 <= nx < width and bright[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            ys, xs = [c[0] for c in cells], [c[1] for c in cells]
            top, bottom, left, right = min(ys), max(ys), min(xs), max(xs)
            if not (3 <= len(cells) <= 20 and right - left <= 5 and bottom - top <= 5):
                continue
            # 描边：外接框外一圈中深色像素的比例。
            ring = [
                (ry, rx)
                for ry in range(top - 1, bottom + 2)
                for rx in range(left - 1, right + 2)
                if (ry in (top - 1, bottom + 1) or rx in (left - 1, right + 1)) and 0 <= ry < height and 0 <= rx < width
            ]
            if ring and sum(dark[ry, rx] for ry, rx in ring) / len(ring) >= 0.25:
                dots.append(((left + right) / 2, (top + bottom) / 2))
    for ax, ay in dots:
        below = [(bx, by) for bx, by in dots if abs(bx - ax) <= 2 and 5 <= by - ay <= 10]
        if any(any(abs(cx - bx) <= 2 and 5 <= cy - by <= 10 for cx, cy in dots) for bx, by in below):
            return True
    return False


def ring_color(bgr):
    """回合环色段的属性；暗色（已过回合或段间缝隙）为 None，无法判断为「?」。"""
    blue, green, red = (float(value) for value in bgr)
    if max(red, green, blue) < 110:
        return None
    if blue > red + 40 and blue > green:
        return "Da"
    if red > 180 and green > 120 and blue < 120:
        return "Vi"
    if red > 160 and blue > 70 and green < 120:
        return "Vo"
    return "?"


def majority_color(votes):
    """
    取票数最多的颜色。属性色与无法判断（「?」）或暗色同票时取属性色（标记常盖住当前回合段的一部分），
    两种属性色同票为「?」，「?」与暗色同票为暗色。决胜不依赖集合的遍历顺序，结果与 Python 的哈希种子无关。
    """
    best = max(votes.count(color) for color in votes)
    top = {color for color in votes if votes.count(color) == best}
    colors = top & {"Vi", "Vo", "Da"}
    if colors:
        return colors.pop() if len(colors) == 1 else "?"
    return None if None in top else "?"


def ring_samples(array, segments, offset):
    """按角度依次取环上各段（或段间缝隙，offset 为 0 时）的多数颜色。"""
    (cx, cy), radius = TURN_RING["center"], TURN_RING["radius"]
    colors = []
    for index in range(segments):
        votes = []
        for dr in (-2, 0, 2):
            for degrees in (-3, 0, 3):
                angle = math.radians(offset + index * 360 / segments + degrees)
                x, y = round(cx - (radius + dr) * math.sin(angle)), round(cy - (radius + dr) * math.cos(angle))
                votes.append(ring_color(array[y, x]))
        colors.append(majority_color(votes))
    return colors


def colored_count(colors):
    return sum(color in ("Vi", "Vo", "Da") for color in colors)


def turn_ring(array, turns):
    """
    考试剩余回合各回合的属性。段数取色段中心有色、段间缝隙无色最符合的一种；
    读到的有色段数等于剩余回合时为 observed，否则为 partial（当前回合段被标记遮挡或只剩一回合时段数难辨）。
    """
    fit = {
        count: colored_count(ring_samples(array, count, 180 / count)) - colored_count(ring_samples(array, count, 0)) for count in TURN_RING["segments"]
    }
    if len(set(fit.values())) == 1:
        return {"segments": None, "remaining": [], "status": "unknown"}
    count = max(fit, key=fit.get)
    remaining = [color for color in ring_samples(array, count, 180 / count) if color in ("Vi", "Vo", "Da")]
    return {"segments": count, "remaining": remaining, "status": "observed" if turns is not None and len(remaining) == turns else "partial"}


def masked_correlation(crop, template):
    """只在模板非遮罩像素（遮罩为纯绿 0,255,0）上计算的相关系数。"""
    keep = ~((template[..., 1] > 250) & (template[..., 0] < 5) & (template[..., 2] < 5))
    if crop.shape != template.shape or keep.sum() < 8:
        return 0.0
    left, right = crop[keep].astype(float), template[keep].astype(float)
    left -= left.mean()
    right -= right.mean()
    denominator = float(np.sqrt((left * left).sum() * (right * right).sum()))
    return float((left * right).sum()) / denominator if denominator else 0.0


def buff_number(raw, roi, format_name):
    if format_name in ("integer", "percent"):
        return number_field(raw, roi, maximum=9999, percent=format_name == "percent")
    # Maa 偶尔将开头的片假名「タ」误识为形近的「夕」。
    suffix = {"turns": r"(?:ターン|夕ーン|回合)", "times": r"(?:回|次)", "turns_after": r"(?:ターン|夕ーン)後|回合后|回合後"}[format_name]
    accepted = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        match = re.fullmatch(r"(\d{1,4})\s*(?:" + suffix + ")", text)
        if match:
            accepted.append({**item, "text": match.group(1)})
    result = number_field(accepted, roi, maximum=9999)
    result["raw_ocr"] = raw
    return result


def number_views(views):
    """合并可读数值视图，存在分歧时保留未知。"""
    values = {view["value"] for view in views if view["value"] is not None}
    if len(values) == 1:
        reading = max((view for view in views if view["value"] is not None), key=lambda view: view["confidence"])
        return {**reading, "value_views": views}
    reason = "conflicting_number_views" if values else "missing_or_ambiguous_number"
    reading = unknown_field(reason, views[0]["roi"], [item for view in views for item in view["raw_ocr"]])
    return {**reading, "value_views": views}


def exam_genki_field(raw, roi, narrow):
    """
    考试 HUD 的元气：整数框读出的整个数，去掉前后各一个非数字（露出的体力条末端读成的「D」、盾形右缘读成的「-」）。
    窄框读得出时须是它的末几位；置信度不足 0.70 的读数须与窄框相同。读不出时为未知，不退回窄框：窄框可能截掉了百位。

    Args:
        raw: 整数框 genki_whole 只识别不检测的 OCR 结果。
        roi: 整数框。
        narrow: 窄框 genki 的读数（number_views 的结果），只见后两位。
    """
    text = unicodedata.normalize("NFKC", raw[0]["text"]).strip() if len(raw) == 1 else ""
    match = re.fullmatch(r"[^\d\s]?(\d{1,5})[^\d\s]?", text)
    if not match:
        return {**unknown_field("missing_or_ambiguous_number", roi, raw), "value_views": [narrow]}
    value, confidence, seen = int(match[1]), raw[0]["confidence"], narrow["value"]
    if seen is not None and value % 10 ** len(str(seen)) != seen:
        return {**unknown_field("conflicting_number_views", roi, raw), "value_views": [narrow]}
    if confidence < 0.70 and value != seen:
        return {**unknown_field("missing_or_ambiguous_number", roi, raw), "value_views": [narrow]}
    return {"value": value, "status": "observed", "confidence": confidence, "roi": roi, "raw_ocr": raw, "value_views": [narrow]}


def overlap_ratio(left, right):
    x0, y0 = max(left[0], right[0]), max(left[1], right[1])
    x1, y1 = min(left[0] + left[2], right[0] + right[2]), min(left[1] + left[3], right[1] + right[3])
    intersection = max(0, x1 - x0) * max(0, y1 - y0)
    union = left[2] * left[3] + right[2] * right[3] - intersection
    return intersection / union if union else 0


def player_score_roi(rgb):
    """通过宽白色排名框定位 NIA 玩家，不依赖颜色。

    对手也可能使用彩色或相似头像；仅接受唯一的一对边框，
    不通过颜色和角色头像判断玩家位置。
    """
    frame = rgb[10:156, 216:720].astype(int)
    white = (frame.min(axis=2) > 225) & (frame.max(axis=2) - frame.min(axis=2) < 30)
    columns = np.flatnonzero(white.sum(axis=0) >= 120) + 216
    groups = np.split(columns, np.flatnonzero(np.diff(columns) > 2) + 1) if len(columns) else []
    pairs = [
        (int(left[0]), int(right[0])) for index, left in enumerate(groups) for right in groups[index + 1 :] if 116 <= right[0] - left[0] <= 126
    ]
    if len(pairs) == 1:
        left, right = pairs[0]
        left, right = max(216, left - 4), min(720, right + 8)
        return [left, 124, right - left, 49]
    return None


def held_card_fields(raw, roi):
    """只解析明确显示的保留卡计数，未显示时不推断为零。"""
    pairs = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        match = re.fullmatch(r"保留\s*(\d{1,2})\s*/\s*(\d{1,2})", text)
        if match and item["confidence"] >= 0.70:
            count, capacity = map(int, match.groups())
            if 0 <= count <= capacity <= 99:
                pairs.append((count, capacity, item["confidence"]))
    if len({(count, capacity) for count, capacity, _ in pairs}) != 1:
        return [unknown_field("missing_or_ambiguous_held_counter", roi, raw) for _ in range(2)]
    count, capacity, confidence = max(pairs, key=lambda pair: pair[2])
    return [{"value": value, "status": "observed", "roi": roi, "raw_ocr": raw, "confidence": confidence} for value in (count, capacity)]


class BattleStateReader:
    def __init__(self, registry: Path, read_ocr, match_templates=None, image_root=None):
        self.read_ocr = read_ocr
        self.match_templates = match_templates
        self.template_sha256 = None
        self.template_error = None
        self.templates = []
        self.ambiguity_margin = 0.025
        self.image_root = Path(image_root).resolve() if image_root else None
        self._template_pixels = {}
        try:
            content = registry.read_bytes()
            data = json.loads(content)
            self.ambiguity_margin = float(data.get("ambiguity_margin", 0.025))
            digest = hashlib.sha256(content)
            problems = []
            entries = [
                (kind, entry)
                for group, kind in (("buffs", "buff"), ("stances", "stance"), ("stance_previews", "stance_preview"), ("drinks", "drink"), ("items", "item"))
                for entry in data.get(group, [])
            ]
            for kind, definition in entries:
                entry = {**definition, "kind": kind}
                if entry.get("enabled") is False:
                    continue
                if entry.get("reading", {}).get("format", "integer") not in ("integer", "percent", "turns", "times", "turns_after"):
                    raise ValueError("Unsupported Buff value format")
                if image_root:
                    root = Path(image_root).resolve()
                    template = (root / entry["template"]).resolve()
                    if not template.is_relative_to(root):
                        raise ValueError("Template escaped image directory")
                    if not template.is_file():
                        problems.append("Missing template: " + entry["template"])
                        continue
                    raw = template.read_bytes()
                    if hashlib.sha256(raw).hexdigest() != entry["template_sha256"]:
                        problems.append("Template checksum mismatch: " + entry["template"])
                        continue
                    digest.update(raw)
                self.templates.append(entry)
            self.template_sha256 = digest.hexdigest()
            if problems:
                self.template_error = "; ".join(problems)
            if not match_templates:
                self.template_error = "Native TemplateMatch callback unavailable"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.templates = []
            self.template_error = str(exc)

    def _ocr(self, array, roi, errors, only_rec=False):
        try:
            # only_rec：只识别不检测，整个区域按一行文字识别；用到它的区域，read_ocr 须接受该参数。
            return self.read_ocr(array, roi, only_rec=True) if only_rec else self.read_ocr(array, roi)
        except Exception as exc:
            errors.append({"roi": roi, "error": str(exc)})
            return []

    def _reading(self, array, box, spec, errors):
        dx, dy, width, height = spec["roi_offset"]
        left, top = max(0, box[0] + dx), max(0, box[1] + dy)
        roi = [left, top, min(width, 720 - left), min(height, 1280 - top)]
        raw = self._ocr(array, roi, errors)
        return buff_number(raw, roi, spec["format"])

    def _matches(self, array, kind, errors, roi=None):
        hits = []
        if self.match_templates:
            for entry in self.templates:
                if entry["kind"] != kind:
                    continue
                try:
                    for hit in self.match_templates(array, {**entry, "roi": roi} if roi else entry):
                        if hit["score"] >= entry["threshold"] - self.ambiguity_margin:
                            hits.append({**hit, "definition": entry})
                except Exception as exc:
                    errors.append({"template": entry["template"], "error": str(exc)})
        groups = []
        for hit in sorted(hits, key=lambda item: -item["score"]):
            group = next((g for g in groups if overlap_ratio(g[0]["box"], hit["box"]) >= 0.45), None)
            if group is None:
                groups.append([hit])
            else:
                group.append(hit)
        return sorted(groups, key=lambda g: g[0]["box"][1])

    def _discriminated(self, array, group):
        """
        同形图标按标记区域区分：组内登记了同一 discriminator 组的模板整体得分几乎相同（如好印象效果与
        好印象增加量只差右上角的标记），改比标记区域内与各模板像素的相关系数。差距不足 0.05 时原样返回，
        由后续歧义判断记为未知。

        Returns:
            tuple: (排序后的命中组, 区分证据或 None)
        """
        rule = group[0]["definition"].get("discriminator")
        if not rule or not self.image_root:
            return group, None
        kin = [hit for hit in group if (hit["definition"].get("discriminator") or {}).get("group") == rule["group"]]
        if len(kin) < 2:
            return group, None
        from utils.image_io import read_image

        x, y, width, height = rule["region"]
        scores = []
        for hit in kin:
            entry = hit["definition"]
            if entry["id"] not in self._template_pixels:
                self._template_pixels[entry["id"]] = read_image(self.image_root / entry["template"])
            left, top = hit["box"][0] + x, hit["box"][1] + y
            crop = array[top : top + height, left : left + width]
            template = self._template_pixels[entry["id"]][y : y + height, x : x + width]
            scores.append((masked_correlation(crop, template), hit))
        scores.sort(key=lambda item: -item[0])
        evidence = {"region": rule["region"], "correlations": [{"id": hit["definition"]["id"], "value": round(score, 4)} for score, hit in scores]}
        if scores[0][0] - scores[1][0] < 0.05:
            return group, evidence
        winner = scores[0][1]
        return [winner, *[hit for hit in group if hit is not winner and hit not in kin]], evidence

    @staticmethod
    def _icon_evidence(best, group):
        entry = best["definition"]
        return {
            "backend": "MaaFramework.TemplateMatch",
            "template_id": entry["id"],
            "template": entry["template"],
            "score": best["score"],
            "threshold": entry["threshold"],
            "method": entry["method"],
            "green_mask": True,
            "candidates": [{"id": hit["definition"]["id"], "score": hit["score"]} for hit in group[:3]],
        }

    def _buffs(self, array, rgb, errors, layout="exam"):
        buffs, unknown = [], []
        roi, first_center = BUFF_COLUMN[layout]
        for group in self._matches(array, "buff", errors, roi):
            group = [hit for hit in group if on_buff_slot(hit["box"], layout)]
            if not group:
                continue
            original_group = group
            # 褪色图标（fallback 模板）对比度低，也会在背景上取得高分：同一位置已有常规模板达到阈值时，
            # 只保留与最佳常规模板同一 Buff 的褪色模板，其余不参与竞争。
            regular = [hit for hit in group if not hit["definition"].get("fallback") and hit["score"] >= hit["definition"]["threshold"]]
            if regular:
                group = [hit for hit in group if not hit["definition"].get("fallback") or hit["definition"]["key"] == regular[0]["definition"]["key"]]
            unit_evidence = None
            family = group[0]["definition"].get("value_family")
            relatives = [hit for hit in group if family and hit["definition"].get("value_family") == family]
            # 只有明确登记为同源的图标才能通过数值单位区分，
            # 其他不同图标仍按匹配分数竞争。
            if len({hit["definition"]["reading"]["format"] for hit in relatives}) > 1:
                readings = []
                for hit in relatives:
                    spec = hit["definition"]["reading"]
                    views = [self._reading(array, hit["box"], spec, errors)]
                    if spec.get("second_roi_offset"):
                        views.append(self._reading(array, hit["box"], {**spec, "roi_offset": spec["second_roi_offset"]}, errors))
                    readings.extend({"format": spec["format"], "reading": view} for view in views)
                observed_formats = {view["format"] for view in readings if view["reading"]["value"] is not None}
                if len(observed_formats) == 1:
                    value_format = observed_formats.pop()
                    group = [
                        hit
                        for hit in group
                        if hit["definition"].get("value_family") != family or hit["definition"]["reading"]["format"] == value_format
                    ]
                    unit_evidence = {"family": family, "format": value_format, "value_views": readings}
            group, discrimination = self._discriminated(array, group)
            best = group[0]
            entry, box = best["definition"], best["box"]
            if best["score"] < entry["threshold"]:
                continue
            rival = next((hit for hit in group if hit["definition"]["key"] != entry["key"]), None)
            evidence = self._icon_evidence(best, original_group)
            if discrimination:
                evidence["discrimination"] = discrimination
            if unit_evidence:
                evidence["value_format_disambiguation"] = unit_evidence
            margin = (
                max(entry.get("ambiguity_margin", self.ambiguity_margin), rival["definition"].get("ambiguity_margin", self.ambiguity_margin))
                if rival
                else self.ambiguity_margin
            )
            if rival and best["score"] - rival["score"] < margin:
                unknown.append({"box": box, "icon_evidence": evidence, "value": None, "status": "unknown", "reason": "ambiguous_templates"})
                continue
            reading = self._reading(array, box, entry["reading"], errors)
            views = [reading]
            second_offset = entry["reading"].get("second_roi_offset")
            if second_offset:
                views.append(self._reading(array, box, {**entry["reading"], "roi_offset": second_offset}, errors))
            observed_values = {view["value"] for view in views if view["value"] is not None}
            incompatible_unit = {
                "integer": r"\d\s*(?:%|ターン|夕ーン|回合|回|次)",
                "turns": r"\d\s*%",
            }.get(entry["reading"]["format"])
            if incompatible_unit and any(
                re.search(incompatible_unit, unicodedata.normalize("NFKC", item["text"])) for view in views for item in view["raw_ocr"]
            ):
                # 效果修正可能复用基础图标；出现明确的修正单位时，
                # 不能将其解释为基础层数或持续回合。
                unknown.append(
                    {
                        "box": box,
                        "icon_evidence": evidence,
                        "candidate_key": entry["key"],
                        "value": None,
                        "status": "unknown",
                        "reason": "value_unit_conflict",
                        "value_views": views,
                    }
                )
                continue
            conflict = len(observed_values) > 1
            if not conflict:
                reading = next((view for view in views if view["value"] is not None), reading)
            value = reading["value"] if not conflict else None
            if entry.get("fallback") and value is None:
                # 褪色模板只在读到数值时采信，避免把背景当作 Buff。
                unknown.append({"box": box, "icon_evidence": evidence, "value": None, "status": "unknown", "reason": "fallback_without_value"})
                continue
            duration = value if entry["unit"] == "turns" else None
            duration_evidence = None
            if entry.get("duration_reading"):
                duration_evidence = self._reading(array, box, entry["duration_reading"], errors)
                duration = duration_evidence["value"]
            buffs.append(
                {
                    "box": box,
                    "key": entry["key"],
                    "name": entry["name"],
                    "unit": entry["unit"],
                    "value": value,
                    "duration": duration,
                    "duration_evidence": duration_evidence,
                    "status": "observed" if value is not None else "icon_only",
                    "unknown_reason": "conflicting_value_views" if conflict else ("value_not_observed" if value is None else None),
                    "icon_evidence": evidence,
                    "value_views": views,
                    "raw_ocr": reading["raw_ocr"],
                    "ocr_confidence": reading["confidence"],
                }
            )
        # 保留未分类区域以便补充新机制素材，
        # 不认定每个采样区域都包含 Buff。
        for slot in range(8):
            cy = round(first_center + slot * 61.4)
            box = [14, cy - 30, 60, 60]
            if not any(overlap_ratio(box, b["box"]) >= 0.45 for b in [*buffs, *unknown]):
                unknown.append({"box": box, "status": "candidate_region", "reason": "no_registered_template", "value": None})
        return buffs, unknown

    def _drinks(self, array, errors):
        """左下角饮料槽中已登记图标的饮料，按从左到右；两个饮料得分接近时记为未知。没有登记模板的饮料不在结果中。"""
        drinks = []
        for group in sorted(self._matches(array, "drink", errors), key=lambda group: group[0]["box"][0]):
            best = group[0]
            entry = best["definition"]
            if best["score"] < entry["threshold"]:
                continue
            evidence = self._icon_evidence(best, group)
            rival = next((hit for hit in group if hit["definition"]["drink_id"] != entry["drink_id"]), None)
            if rival and best["score"] - rival["score"] < self.ambiguity_margin:
                drinks.append({"box": best["box"], "drink_id": None, "name": None, "status": "unknown", "reason": "ambiguous_templates", "icon_evidence": evidence})
                continue
            drinks.append({"box": best["box"], "drink_id": entry["drink_id"], "name": entry["name"], "status": "observed", "icon_evidence": evidence})
        return drinks

    def held_drinks(self, array):
        """左下角饮料槽中已登记图标、且没有歧义的饮料名，从左到右。行动选择画面也可用；烏龍茶在该画面常低于阈值，所以结果只说明持有，不说明没有。"""
        return [drink["name"] for drink in self._drinks(array, []) if drink["name"]]

    def held_items(self, array):
        """行动选择画面右侧 P 道具栏中已登记图标的 P 道具名，从上到下。栏内只显示前四个，其余折叠；没有登记模板的不在结果中。"""
        errors = []
        groups = self._matches(array, "item", errors)
        return [group[0]["definition"]["name"] for group in groups if group[0]["score"] >= group[0]["definition"]["threshold"]]

    def _single_icon(self, array, kind, errors):
        groups = self._matches(array, kind, errors)
        qualified = [group for group in groups if group[0]["score"] >= group[0]["definition"]["threshold"]]
        if len(qualified) != 1:
            return None, unknown_field("no_unique_" + kind + "_icon")
        group = qualified[0]
        best = group[0]
        evidence = self._icon_evidence(best, group)
        rival = next((hit for hit in group if hit["definition"]["id"] != best["definition"]["id"]), None)
        if rival and best["score"] - rival["score"] < self.ambiguity_margin:
            return None, {**unknown_field("ambiguous_templates"), "icon_evidence": evidence}
        return best, {"value": best["definition"]["key"], "status": "observed", "box": best["box"], "icon_evidence": evidence}

    def _numeric_views(self, array, box, spec, errors):
        views = [self._reading(array, box, spec, errors)]
        if spec.get("second_roi_offset"):
            views.append(self._reading(array, box, {**spec, "roi_offset": spec["second_roi_offset"]}, errors))
        return number_views(views)

    def _anomaly(self, array, errors, buffs=()):
        result = {key: unknown_field() for key in ANOMALY_FIELDS}
        held_views = [held_card_fields(self._ocr(array, roi, errors), roi) for roi in ([503, 1140, 124, 35], [514, 1146, 112, 29])]
        result["held_cards_count"] = number_views([view[0] for view in held_views])
        result["held_cards_capacity"] = number_views([view[1] for view in held_views])
        result["pointer_condition"] = {"value": None, "status": "unknown", "raw_ocr": []}
        current, result["stance"] = self._single_icon(array, "stance", errors)
        result["hud_present"] = current is not None
        if current is None:
            return result
        entry, box = current["definition"], current["box"]
        competing = next(
            (
                buff
                for buff in buffs
                if overlap_ratio(box, buff["box"]) >= 0.45 and buff["icon_evidence"]["score"] >= current["score"] - self.ambiguity_margin
            ),
            None,
        )
        if competing:
            result["stance"] = {
                **unknown_field("conflicts_with_buff_icon"),
                "icon_evidence": result["stance"]["icon_evidence"],
                "competing_buff": competing["icon_evidence"],
            }
            result["hud_present"] = False
            return result
        upcoming, result["next_stance"] = self._single_icon(array, "stance_preview", errors)
        if entry["key"] == "none" and upcoming is None:
            # 单独的灰色通常姿态图标可能与变暗的普通 Buff 相似。
            # 先核验非凡流派独立的姿态预告，再确认该布局。
            result["stance"] = {**unknown_field("neutral_icon_without_anomaly_context"), "icon_evidence": result["stance"]["icon_evidence"]}
            result["hud_present"] = False
            return result
        if entry.get("reading"):
            stage = self._numeric_views(array, box, entry["reading"], errors)
            result["stance_stage"] = stage if stage["value"] in (1, 2) else {**stage, "value": None, "status": "unknown"}
        result["full_power_charge"] = self._numeric_views(array, box, entry["charge_reading"], errors)
        if upcoming:
            result["transition_after_turns"] = self._numeric_views(array, upcoming["box"], upcoming["definition"]["reading"], errors)
        # 该行只描述指针触发条件或阈值，
        # 不表示实际累计全力值或姿态切换次数。
        roi = [104, 201, 210, 42]
        raw = self._ocr(array, roi, errors)
        texts = [item["text"] for item in raw if item["confidence"] >= 0.70 and re.search(r"変更|变更|變更|累計|累计|累計", item["text"])]
        result["pointer_condition"] = {
            "value": " ".join(texts) or None,
            "status": "observed" if texts else "unknown",
            "roi": roi,
            "raw_ocr": raw,
            "interpretation": "visible_condition_text_only",
        }
        return result

    def _lesson_fields(self, array, errors):
        """读取课程 HUD；画面上既没有「残りターン数」框也没有圆环标签时返回 None。"""
        label = "".join(item["text"] for item in self._ocr(array, LESSON_HUD["label"], errors) if item["confidence"] >= 0.70)
        goal_label = "".join(item["text"] for item in self._ocr(array, LESSON_HUD["goal_label"], errors) if item["confidence"] >= 0.70)
        goal_label = unicodedata.normalize("NFKC", goal_label).upper()
        stage = "perfect" if "PERFECT" in goal_label else "clear" if "CLEAR" in goal_label else None
        if "残りターン数" not in unicodedata.normalize("NFKC", label) and stage is None:
            return None
        fields = {key: unknown_field() for key in STATE_FIELDS}
        roi = LESSON_HUD["turns"]
        fields["turns_remaining"], fields["turns_added"] = turn_fields(self._ocr(array, roi, errors), roi)
        roi = LESSON_HUD["goal"]
        goal = number_field(self._ocr(array, roi, errors), roi, maximum=999999)
        if stage:
            fields["lesson_to_perfect" if stage == "perfect" else "lesson_to_clear"] = goal
        roi = LESSON_HUD["bonus"]
        raw = self._ocr(array, roi, errors)
        # CLEAR 前右上角显示本课属性的当前参数，CLEAR 后才换成「レジェンドボーナス」计数。
        if any(re.search("レジェンド|ボーナス", unicodedata.normalize("NFKC", item["text"])) for item in raw):
            fields["lesson_bonus"] = number_field(centered(raw, (600, 720)), roi, maximum=999999)
        else:
            fields["lesson_bonus"] = unknown_field("not_shown", roi, raw)
        roi = LESSON_HUD["stamina"]
        fields["stamina"] = number_field(centered(self._ocr(array, roi, errors), STAMINA_CENTER_X), roi, maximum=999)
        roi = LESSON_HUD["genki"]
        fields["genki"] = number_field(self._ocr(array, roi, errors), roi, maximum=99999)
        return fields

    def read(self, array):
        errors = []
        rgb = array[..., ::-1]
        lesson = self._lesson_fields(array, errors)
        if lesson:
            fields = lesson
            present = sum(fields[key]["value"] is not None for key in ("turns_remaining", "stamina", "genki")) >= 2
            return self._finish(array, rgb, fields, present, "lesson", errors)
        fields = {key: unknown_field() for key in STATE_FIELDS}
        fields["turns_remaining"] = number_views([number_field(self._ocr(array, roi, errors), roi, maximum=99) for roi in EXAM_HUD["turns"]])
        roi = EXAM_HUD["added"]
        fields["turns_added"] = added_turns_field(self._ocr(array, roi, errors), roi)
        roi = EXAM_HUD["stamina"]
        fields["stamina"] = number_field(centered(self._ocr(array, roi, errors), STAMINA_CENTER_X), roi, maximum=999)
        narrow = number_views([number_field(self._ocr(array, roi, errors), roi, maximum=99999) for roi in EXAM_HUD["genki"]])
        roi = EXAM_HUD["genki_whole"]
        fields["genki"] = exam_genki_field(self._ocr(array, roi, errors, only_rec=True), roi, narrow)
        roi = [106, 44, 115, 81]
        raw = self._ocr(array, roi, errors)
        fields["attribute_multiplier_percent"] = number_field(raw, roi, maximum=99999, percent=True)
        attributes = []
        for item in raw:
            text = unicodedata.normalize("NFKC", item["text"]).casefold()
            for value, tokens in {
                "Vo": ("ボーカル", "声乐", "聲樂", "vocal"),
                "Da": ("ダンス", "舞蹈", "dance"),
                "Vi": ("ビジュアル", "形象", "visual"),
            }.items():
                if item["confidence"] >= 0.70 and any(token in text for token in tokens):
                    attributes.append((value, item["confidence"]))
        if len({value for value, _ in attributes}) == 1:
            value, confidence = max(attributes, key=lambda item: item[1])
            fields["attribute"] = {"value": value, "status": "observed", "roi": roi, "raw_ocr": raw, "confidence": confidence}
        present = sum(fields[key]["value"] is not None for key in ("turns_remaining", "stamina", "genki", "attribute_multiplier_percent")) >= 3
        return self._finish(array, rgb, fields, present, "exam", errors)

    def _finish(self, array, rgb, fields, present, layout, errors):
        state = {
            "schema_version": 1,
            "hud_present": present,
            "layout": layout if present else None,
            "fields": fields,
            "buffs": [],
            "unknown_buffs": [],
            "drinks": [],
            "buffs_complete": False,
            "turn_number": None,
            "card_uses_remaining": None,
            "stance": None,
            "errors": errors,
            "icon_templates_sha256": self.template_sha256,
        }
        if self.template_error:
            state["template_error"] = self.template_error
        if not present:
            state["fields"] = {key: unknown_field("battle_hud_not_confirmed", field["roi"], field["raw_ocr"]) for key, field in fields.items()}
            return state
        score_roi = player_score_roi(rgb) if layout == "exam" else None
        if layout == "lesson":
            state["fields"]["score"] = unknown_field("lesson_shows_goal_counters")
        elif score_roi:
            state["fields"]["score"] = number_field(self._ocr(array, score_roi, errors), score_roi, maximum=999999999)
            state["score_locator"] = "unique_wide_white_player_rank_frame"
        else:
            state["fields"]["score"] = unknown_field("unsupported_or_ambiguous_score_layout")
        if layout == "exam":
            state["turn_ring"] = turn_ring(array, state["fields"]["turns_remaining"]["value"])
        state["buffs"], state["unknown_buffs"] = self._buffs(array, rgb, errors, layout)
        state["buffs_overflow"] = buff_overflow(self._ocr(array, BUFF_OVERFLOW_ROI, errors)) or buff_overflow_dots(array)
        state["buffs_occluded"] = buff_column_occluded(self._ocr(array, BUFF_TEXT_ROI, errors))
        state["drinks"] = self._drinks(array, errors)
        state["anomaly"] = self._anomaly(array, errors, state["buffs"])
        state["stance"] = state["anomaly"]["stance"]["value"]
        # 侧边列表可能滚动或省略，未出现的状态不自动补零。
        state["buffs_incomplete_reason"] = "registered_visible_templates_only; hidden, faded and unregistered icons may be unparsed"
        return state


def state_changes(before, after):
    changes = {}
    if not before or not after or not before.get("hud_present") or not after.get("hud_present"):
        return changes
    for key in STATE_FIELDS:
        old, new = before["fields"][key]["value"], after["fields"][key]["value"]
        if old is not None and new is not None and old != new:
            changes[key] = {"before": old, "after": new}
    for key in ANOMALY_FIELDS:
        old = before.get("anomaly", {}).get(key, {}).get("value")
        new = after.get("anomaly", {}).get(key, {}).get("value")
        if old is not None and new is not None and old != new:
            changes["anomaly_" + key] = {"before": old, "after": new}
    old_buffs = {b["key"]: b["value"] for b in before["buffs"] if sum(other["key"] == b["key"] for other in before["buffs"]) == 1}
    for buff in after["buffs"]:
        if sum(other["key"] == buff["key"] for other in after["buffs"]) != 1:
            continue
        old = old_buffs.get(buff["key"])
        if old is not None and buff["value"] is not None and old != buff["value"]:
            changes[buff["key"]] = {"before": old, "after": buff["value"]}
    return changes
