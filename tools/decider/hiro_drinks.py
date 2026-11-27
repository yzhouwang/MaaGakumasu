"""
饮料保留画面的第二个读取：hiro-gakumas-hero 的 read_pdrink_max（GHL 的 docs/maagakumasu/NO_LLM.md §17、§18）。

Hiro 的代码不在本仓库：从仓库之外的克隆（d167396，AGPL-3.0-or-later，其中 vision/items.py 等为 GPL-3.0）导入，在自己的
进程里运行（sidecar），本仓库只有这一段调用它的代码。OCR 用本仓库的 MaaFramework（与 Hiro 的 ocr_boxes 约定相同的接口），
不需要 Apple Vision；opencv 从另一个目录追加到 sys.path（不装进内置 Python）。

目录（环境变量 HIRO_READERS 给出的根目录）：
- hiro-gakumas-hero/：Hiro 的克隆，固定在 d167396；
- hiro-deps/：opencv-python-headless（pip --target，--no-deps）；
- hiro-data/game.db：Hiro 的主数据表，由 GHL 的 upstream/gakumasu-diff 建（GHL 的 scripts/hiro-readers/build_hiro_master.py）。

用法：
- 客户端（规则决策者、GHL 读取的跟随进程）：HiroDrinks.from_env() 在 HIRO_READERS 未设时为 None；read(frame_path) 返回
  {"rows": [{section, y, name, drink_id, method, score, partial, candidates}], "select_left", "complete", "ms"} 或 None（出错、超时）。
- sidecar：python -B hiro_drinks.py --serve <root>：每行读一个 {"frame": 路径}，答一行 JSON。
"""

import os
import sys
import json
import time
import queue
import threading
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HIRO_COMMIT = "d167396840a716b8e097879be3e1c44cba31cd5c"
TIMEOUT_S = 20.0


def paths(root):
    root = Path(root)
    return {"clone": root / "hiro-gakumas-hero", "deps": root / "hiro-deps", "db": root / "hiro-data" / "game.db", "data": root / "hiro-data"}


def environment(root):
    """sidecar 的环境变量：Hiro 的主数据表与资源目录（空目录：饮料保留的读取不用卡面，饮料图标用 Hiro 克隆内的）。"""
    p = paths(root)
    (p["data"] / "kaa-empty").mkdir(parents=True, exist_ok=True)
    (p["data"] / "user-assets").mkdir(parents=True, exist_ok=True)
    return dict(os.environ, HIRO_MASTER_DB=str(p["db"]), HIRO_KAA_GAME_DATA=str(p["data"] / "kaa-empty"),
                HIRO_USER_ASSETS=str(p["data"] / "user-assets"), HIRO_OCR="maafw")


def rows_of(result):
    """read_pdrink_max 的结果 → 按画面从上到下的行：区段（received 为「受け取った」、held 为「手持ち」）、高度、名字与 id。"""
    if not result:
        return None
    rows = []
    for section, items in (("received", result.get("incomings") or []), ("held", result.get("held") or [])):
        for item in items:
            rows.append({
                "section": section,
                "y": int(item.get("y") or (item.get("center") or [0, 0])[1]),
                "name": item.get("name"),
                "drink_id": item.get("drink_id"),
                "method": item.get("method"),
                "score": item.get("score"),
                "partial": bool(item.get("partial")),
                "candidates": item.get("candidates"),
            })
    rows.sort(key=lambda row: row["y"])
    return {"rows": rows, "select_left": result.get("select_left"), "complete": bool(result.get("complete"))}


class HiroDrinks:
    """sidecar 的客户端：按需启动，一次一帧，超时或出错返回 None（调用方只用自己的读取）。"""

    def __init__(self, root, python=None):
        self.root = Path(root)
        self.python = python or sys.executable
        self.process = None
        self.lines = None
        self.lock = threading.Lock()
        self.failed = None

    @classmethod
    def from_env(cls):
        root = os.environ.get("HIRO_READERS")
        if not root:
            return None
        p = paths(root)
        missing = [name for name, path in p.items() if name != "data" and not path.exists()]
        if missing:
            print(f"HIRO_READERS={root}: 缺少 {', '.join(missing)}，不用 Hiro 的读取", file=sys.stderr, flush=True)
            return None
        return cls(root)

    def start(self):
        self.process = subprocess.Popen(
            [self.python, "-B", str(HERE / "hiro_drinks.py"), "--serve", str(self.root)], cwd=str(ROOT), env=environment(self.root),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        )
        self.lines = queue.Queue()

        def pump(stream, out):
            for line in stream:
                out.put(line)
            out.put(None)

        threading.Thread(target=pump, args=(self.process.stdout, self.lines), daemon=True).start()
        ready = self.lines.get(timeout=120)
        if not ready or json.loads(ready).get("ready") is not True:
            raise RuntimeError(f"Hiro 的 sidecar 没有就绪：{ready!r}")

    def warm(self):
        """
        在后台先启动 sidecar（加载 Hiro 的模型与主数据要时间），第一次饮料保留不必等它（审查 P1，GHL 的 NO_LLM.md §21）。
        启动失败只记一行，之后的 read 照常按需重启。
        """

        def run():
            with self.lock:
                if self.process is not None and self.process.poll() is None:
                    return
                try:
                    self.start()
                    print("Hiro 的 sidecar 已预先启动", file=sys.stderr, flush=True)
                except Exception as exc:  # noqa: BLE001
                    self.failed = f"{type(exc).__name__}: {exc}"
                    print(f"Hiro 的 sidecar 预先启动失败（第一次读取时再试）：{self.failed}", file=sys.stderr, flush=True)
                    self.close()

        threading.Thread(target=run, daemon=True).start()

    def read(self, frame):
        with self.lock:
            try:
                if self.process is None or self.process.poll() is not None:
                    self.start()
                self.process.stdin.write(json.dumps({"frame": str(frame)}) + "\n")
                self.process.stdin.flush()
                line = self.lines.get(timeout=TIMEOUT_S)
                if line is None:
                    raise RuntimeError("sidecar 退出")
                answer = json.loads(line)
                if answer.get("error"):
                    self.failed = answer["error"]
                    print(f"Hiro 的读取出错，这一帧只用本读取：{self.failed}", file=sys.stderr, flush=True)
                    return None
                return answer
            except Exception as exc:  # noqa: BLE001
                self.failed = f"{type(exc).__name__}: {exc}"
                # 记进调用方的日志（决策者、读取的跟随进程）；下一帧重新启动 sidecar，这一帧只用本读取
                print(f"Hiro 的 sidecar 失败，这一帧只用本读取：{self.failed}", file=sys.stderr, flush=True)
                self.close()
                return None

    def close(self):
        if self.process is not None:
            try:
                self.process.kill()
            except OSError:
                pass
            self.process = None


def serve(root):
    """sidecar：Hiro 的 read_pdrink_max，OCR 换成本仓库的 MaaFramework。"""
    p = paths(root)
    sys.path[:0] = [str(ROOT), str(ROOT / "agent"), str(HERE), str(p["clone"] / "src")]
    sys.path.append(str(p["deps"]))
    import cv2
    import numpy as np
    from produce.analysis import OfflineVision
    from ghl_readings import texts

    log = p["data"] / "vision_log"
    log.mkdir(parents=True, exist_ok=True)
    vision = OfflineVision(ROOT / "assets" / "resource" / "base", log)

    def maafw_boxes(img, *, scale=3.0, languages=None):
        """Hiro 的 ocr_boxes 约定：裁出的图按 scale 放大（不超过 720x1280 画布），返回 (文字, 置信度, (x0, y0, x1, y1))。"""
        if img is None or getattr(img, "size", 0) == 0 or min(img.shape[:2]) < 1:
            return []
        h, w = img.shape[:2]
        s = min(float(scale), 720 / w, 1280 / h)
        big = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC) if abs(s - 1) > 1e-6 else img
        canvas = np.zeros((1280, 720, 3), np.uint8)
        canvas[: big.shape[0], : big.shape[1]] = big[:, :, :3]
        out = []
        for item in texts(vision, canvas, (0, 0, big.shape[1], big.shape[0])):
            x, y, bw, bh = item["box"]
            out.append((item["text"], float(item["confidence"]), (int(x / s), int(y / s), int((x + bw) / s), int((y + bh) / s))))
        return out

    import hiro.vision.ocr as hocr

    hocr._engine = "maafw"
    hocr.ocr_boxes = maafw_boxes
    from hiro.vision import items

    def plain(value):
        if isinstance(value, dict):
            return {str(k): plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        if isinstance(value, np.generic):
            return value.item()
        return value

    print(json.dumps({"ready": True, "commit": HIRO_COMMIT}), flush=True)
    for line in sys.stdin:
        try:
            frame = json.loads(line)["frame"]
            image = cv2.imread(frame, cv2.IMREAD_COLOR)
            started = time.perf_counter()
            result = items.read_pdrink_max(image)
            answer = rows_of(plain(result)) or {"rows": None, "select_left": None, "complete": None}
            answer["ms"] = round((time.perf_counter() - started) * 1000, 1)
        except Exception as exc:  # noqa: BLE001
            answer = {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(answer, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
    else:
        raise SystemExit("usage: hiro_drinks.py --serve <HIRO_READERS root>")
