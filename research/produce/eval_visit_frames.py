"""相谈、特别指导、饮料保留、卡牌编辑画面读取的离线评估（GHL 的 docs/maagakumasu/NO_LLM.md §8 a-R、§11 #12）。

人工标注来自 GHL 的 fixtures/no-llm/manifest.jsonl（每个有截图的请求的画面类别，及按每 5 个取 1 的字段样本），标注时不看
本读取（tools/decider/visit_screens.py）的结果。本脚本逐帧读取并与标注比较：画面类别在全部帧上（读不出算错），字段只在
标注为可见的样本帧上；输出 report.json（按种类与类别的计数、混淆表、各字段的正确率）与 mismatches.jsonl（逐项不一致）。

用法（仓库根目录，python 需安装 maafw，例如 beta 的内置 Python）：
    python research/produce/eval_visit_frames.py --manifest <ghl>/fixtures/no-llm/manifest.jsonl \\
        --capture-root <采集仓库>/debug/decider --output debug/research/produce/visit_frames
"""

import sys
import json
import argparse
import unicodedata
from pathlib import Path
from collections import Counter, defaultdict

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(ROOT / "tools" / "decider")]


def norm(text):
    return unicodedata.normalize("NFKC", str(text)).replace(" ", "").strip() if text is not None else None


def same(a, b):
    if isinstance(a, str) or isinstance(b, str):
        return norm(a) == norm(b)
    return a == b


def visible(fields, key):
    """标注中该字段可见：值不为 null，或标注没有说明不可见。"""
    value = fields.get(key)
    if isinstance(value, dict) and value.get("visible") is False:
        return False
    return value is not None


def unwrap(value):
    return value.get("value") if isinstance(value, dict) and "value" in value and set(value) <= {"value", "visible"} else value


def compare_fields(kind, label_class, fields, reading):
    """标注字段与读数逐项比较：返回 [(字段, 标注, 读数, 是否一致)]（只含标注可见的字段）。"""
    from visit_screens import toast_fields

    out = []

    def add(key, expected, got, ok=None):
        out.append((key, expected, got, same(expected, got) if ok is None else ok))

    if kind == "consult" and label_class == "main":
        for key in ("p", "refreshes"):
            if visible(fields, key):
                add(key, unwrap(fields[key]), reading.get(key))
        for key in ("upgrade", "remove"):
            if visible(fields, key):
                want = unwrap(fields[key]) or {}
                got = reading.get(key) or {}
                add(f"{key}.used", want.get("used"), got.get("used"))
                add(f"{key}.price", want.get("price"), got.get("price"))
        if visible(fields, "exit"):
            add("exit", bool(unwrap(fields["exit"])), reading.get("exit") is not None)
    elif kind == "consult" and label_class == "list":
        if visible(fields, "service"):
            add("service", unwrap(fields["service"]), {"upgrade": "強化", "remove": "削除"}.get(reading.get("service")))
        if "selected" in fields:
            add("selected", unwrap(fields["selected"]), reading.get("selected"))
        if visible(fields, "price"):
            add("price", unwrap(fields["price"]), reading.get("action_price"))
    elif kind == "consult" and label_class == "service_dialog":
        dialog = reading.get("dialog") or {}
        if visible(fields, "service"):
            add("service", unwrap(fields["service"]), {"upgrade": "強化", "remove": "削除"}.get(reading.get("service")))
        for key in ("name", "before", "after"):
            if visible(fields, key):
                add(key, unwrap(fields[key]), dialog.get(key))
    elif kind == "consult" and label_class == "toast":
        verb, name = toast_fields(reading.get("toast"))
        if visible(fields, "verb"):
            add("verb", unwrap(fields["verb"]), verb)
        if visible(fields, "name"):
            add("name", unwrap(fields["name"]), name)
    elif kind == "customize" and label_class in ("preview", "list_selected"):
        if visible(fields, "card"):
            add("card", unwrap(fields["card"]), reading.get("card"))
        options = unwrap(fields.get("options") if label_class == "preview" else fields.get("menu")) or []
        got = (reading.get("options") if label_class == "preview" else reading.get("menu")) or []
        if options:
            add("options.count", len(options), len(got))
            for index, want in enumerate(options):
                have = got[index] if index < len(got) else {}
                for key in ("label", "price") + (("left", "capped") if label_class == "preview" else ()):
                    if want.get(key) is not None:
                        add(f"options.{key}", want.get(key), have.get(key))
        if label_class == "preview":
            for key in ("selected", "cost", "total_left", "cards_left"):
                if key in fields and (visible(fields, key) or fields.get(key) is None):
                    add(key, unwrap(fields.get(key)), reading.get(key))
    elif kind == "drink_keep" and label_class == "keep":
        rows = unwrap(fields.get("rows")) or []
        got = reading.get("rows") or []
        if rows:
            add("rows.count", len(rows), len(got))
            for index, want in enumerate(rows):
                have = got[index] if index < len(got) else {}
                add("rows.section", want.get("section"), have.get("section"))
                add("rows.ticked", want.get("ticked"), have.get("ticked"))
        if visible(fields, "left"):
            add("left", unwrap(fields["left"]), reading.get("left"))
        if "cut" in fields:
            add("cut", bool(unwrap(fields["cut"])), bool(reading.get("cut")))
    elif kind == "deck_edit" and label_class in ("list_free", "list_paid"):
        if "selected" in fields:
            add("selected", unwrap(fields["selected"]), reading.get("selected"))
        if visible(fields, "price"):
            add("price", unwrap(fields["price"]), reading.get("price"))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--capture-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "debug" / "research" / "produce" / "visit_frames")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--kinds", default=None, help="只评这些种类（逗号分隔），例如 drink_keep")
    parser.add_argument("--hiro", action="store_true", help="饮料保留并入 Hiro 的读取（环境变量 HIRO_READERS，NO_LLM.md §18）")
    args = parser.parse_args()

    from produce.analysis import OfflineVision, normalized_image
    from utils.image_io import read_image
    import visit_screens
    from ghl_readings import texts

    args.output.mkdir(parents=True, exist_ok=True)
    vision = OfflineVision(ROOT / "assets" / "resource" / "base", args.output / "vision_log")
    ocr = lambda array, roi: texts(vision, array, roi)
    rows = [json.loads(line) for line in args.manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.kinds:
        rows = [row for row in rows if row["kind"] in args.kinds.split(",")]
    if args.hiro:
        from hiro_drinks import HiroDrinks

        visit_screens.HIRO_DRINKS = HiroDrinks.from_env()
        if visit_screens.HIRO_DRINKS is None:
            raise SystemExit("--hiro needs HIRO_READERS")
    if args.limit:
        rows = rows[: args.limit]
    classes = defaultdict(Counter)
    confusion = defaultdict(Counter)
    fields_seen = defaultdict(Counter)
    mismatches = []
    for row in rows:
        label = row.get("label") or {}
        kind, truth = row["kind"], label.get("class")
        if truth is None:
            continue
        try:
            reading = visit_screens.read_visit(kind, normalized_image(read_image(args.capture_root / row["frame"])), ocr, args.capture_root / row["frame"])
        except Exception as exc:
            reading = {"screen": "error", "error": repr(exc)}
        got = reading.get("screen")
        classes[kind]["frames"] += 1
        classes[kind]["right" if got == truth else "wrong"] += 1
        confusion[f"{kind}:{truth}"][got] += 1
        if got != truth:
            mismatches.append({"id": row["id"], "kind": kind, "what": "class", "label": truth, "read": got})
        if label.get("fields") and got == truth:
            for key, expected, value, ok in compare_fields(kind, truth, label["fields"], reading):
                fields_seen[f"{kind}:{truth}:{key}"]["right" if ok else "wrong"] += 1
                if not ok:
                    mismatches.append({"id": row["id"], "kind": kind, "what": key, "label": expected, "read": value})
        elif label.get("fields"):
            # 类别读错的样本帧：其字段全部算错（读不出不算对）
            for key, expected, value, ok in compare_fields(kind, truth, label["fields"], {}):
                fields_seen[f"{kind}:{truth}:{key}"]["wrong"] += 1
    report = {
        "frames": len(rows),
        "classes": {kind: dict(counter, rate=round(counter["right"] / max(1, counter["frames"]), 4)) for kind, counter in classes.items()},
        "confusion": {key: dict(counter) for key, counter in sorted(confusion.items())},
        "fields": {key: dict(counter, rate=round(counter["right"] / max(1, counter["right"] + counter["wrong"]), 4)) for key, counter in sorted(fields_seen.items())},
    }
    (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(args.output / "mismatches.jsonl", "w", encoding="utf-8") as handle:
        for item in mismatches:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    for kind, counter in report["classes"].items():
        print(f"{kind}: class right {counter['right']} of {counter['frames']} ({100 * counter['rate']:.1f} %)")
    for key, counter in report["fields"].items():
        print(f"  {key}: {counter.get('right', 0)} of {counter.get('right', 0) + counter.get('wrong', 0)} ({100 * counter['rate']:.1f} %)")


if __name__ == "__main__":
    main()
