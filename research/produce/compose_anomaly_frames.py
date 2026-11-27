"""用 Buff 模板登记表里的非凡（アノマリー）姿态模板，在一张真实的『初』课程帧上合成非凡 HUD 测试帧。

模板截自 2026-10-11 的 N.I.A 画面（上游作者的采集），原帧不在本机；『初』LEGEND 还没有非凡的实况帧。所以测试帧
这样合成：底图为一张 Buff 列为空的『初』课程帧（--base），姿态图标、下一姿态预告与热意图标按登记表的 box 与格位
贴上（绿色 RGB(0,255,0) 遮罩像素不贴），数字与「Nターン後」「保留 N/M」用 Hiragino Sans GB 粗体描边写在读取区域。
写入 --out：各帧 PNG 与 expected.json（每帧应读出的字段）。合成的数字不是游戏字体，这里只检验读取链路，
不检验实况 OCR 的准确率（见 research/produce/test_anomaly_frames.py）。

用法（系统 python3，需要 Pillow）：
    python3 research/produce/compose_anomaly_frames.py --base <课程帧.png> --out <目录>
"""

import argparse
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
IMAGES = ROOT / "assets" / "resource" / "base" / "image"
FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
STANCE_ICON = {
    "strength": "produce/buffs/stance_strength.png",
    "preservation": "produce/buffs/stance_preservation.png",
    "fullPower": "produce/buffs/stance_full_power.png",
    "none": "produce/buffs/stance_neutral.png",
}
NEXT_ICON = {"strength": "produce/buffs/next_strength.png", "preservation": "produce/buffs/next_preservation.png"}
# 课程布局的 Buff 格位：第一格中心 255，每格 61.4（agent/produce/state.py BUFF_SLOT_CENTER）；热意贴在第 4 格（第 1、2 格
# 在底图上有别的文字）。
ENTHUSIASM_Y = int(255 + 3 * 61.4 - 28)

# 每帧的内容；None 的字段不画（读不到时应为未知，不是 0）。
FRAMES = {
    "f1-strength2": {"stance": "strength", "stage": 2, "charge": 7, "next": "preservation", "turns": 2, "enthusiasm": 5, "held": 1, "cap": 2},
    "f2-preservation-unread-charge": {"stance": "preservation", "stage": 1, "charge": None, "next": "strength", "turns": 1, "enthusiasm": None, "held": 0, "cap": 2},
    "f3-fullpower-held2": {"stance": "fullPower", "stage": None, "charge": 4, "next": None, "turns": None, "enthusiasm": 12, "held": 2, "cap": 2},
    "f4-neutral-preview": {"stance": "none", "stage": None, "charge": 0, "next": "strength", "turns": 3, "enthusiasm": None, "held": 1, "cap": 2},
    "f5-preservation2-zero": {"stance": "preservation", "stage": 2, "charge": 0, "next": None, "turns": None, "enthusiasm": 8, "held": 2, "cap": 2},
}


def paste(canvas, template, x, y):
    icon = Image.open(IMAGES / template).convert("RGB")
    source, target = icon.load(), canvas.load()
    for i in range(icon.width):
        for j in range(icon.height):
            if source[i, j] != (0, 255, 0):
                target[x + i, y + j] = source[i, j]


def write(canvas, text, x, y, size):
    font = ImageFont.truetype(FONT, size, index=1)
    ImageDraw.Draw(canvas).text((x, y), text, font=font, fill=(255, 255, 255), stroke_width=3, stroke_fill=(40, 40, 60))


def compose(base, spec):
    canvas = Image.open(base).convert("RGB")
    paste(canvas, STANCE_ICON[spec["stance"]], 16, 235)
    if spec.get("stage") is not None:
        write(canvas, str(spec["stage"]), 58, 262, 26)
    if spec.get("charge") is not None:
        write(canvas, str(spec["charge"]), 112, 243, 30)
    if spec.get("next"):
        paste(canvas, NEXT_ICON[spec["next"]], 26, 151)
        write(canvas, f"{spec['turns']}ターン後", 104, 160, 26)
    if spec.get("enthusiasm") is not None:
        paste(canvas, "produce/buffs/enthusiasm.png", 16, ENTHUSIASM_Y)
        write(canvas, str(spec["enthusiasm"]), 56, ENTHUSIASM_Y + 31, 30)
    if spec.get("held") is not None:
        write(canvas, f"保留 {spec['held']}/{spec['cap']}", 509, 1142, 24)
    return canvas


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name, spec in FRAMES.items():
        compose(args.base, spec).save(args.out / f"{name}.png")
    (args.out / "expected.json").write_text(json.dumps({"base": str(args.base), "frames": FRAMES}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"合成 {len(FRAMES)} 帧 → {args.out}")


if __name__ == "__main__":
    main()
