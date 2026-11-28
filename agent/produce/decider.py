"""外部决策接口：通过文件信箱把培育决策交给仓库之外的决策者，超时、出错或答复无效时回退原有逻辑。

默认关闭。在 Git 忽略的 config/decider.json 中启用：

    {"enabled": true, "kinds": ["battle", "week"], "timeout_s": 600, "mailbox": "debug/decider/mailbox"}

信箱布局（相对仓库根目录）：
- requests/<id>.json：决策请求，含决策种类、候选项（id、说明、点击框）、原有逻辑的选择（fallback）与已读取的状态；
- frames/<id>.png：请求对应的原始截图；
- responses/<id>.json：决策者的答复 {"id": ..., "choice": <候选 id>, "reason": ...}；
- consumed/<id>.json：Agent 实际采用的结果 {"id", "choice": <采用的候选 id，回退原有逻辑时为 null>, "source": decider/invalid/timeout/stopped, "at"}。
  答复可能在超时之后才到，或不在候选中；只读信箱的旁观者（例如 GHL 的实况桥）据此还原实际执行的操作。
- changes/<id>.json：奖励选了重抽（reroll）或除去（remove_<n>）时的经过（点击、画面 frames/<id>-change-<序号>.png、是否生效）；
- guard/<id>.json：点击守卫（guard.py）拒绝的点击：坐标、原因与读到的文字；
- stopped.json：任务因未知画面等原因停止时的记录（原因、请求 id、画面），等人处理。

决策者只返回候选 id，点击仍由 Agent 按候选框执行；答复不在候选中时视为无效并回退。答复可另给 expect：点击目标处应读到的文字，
守卫读到才点击（GHL 的 docs/maagakumasu/NO_LLM.md §6）。
"""

import os
import json
import time
import hashlib
import itertools
from pathlib import Path

from utils import logger
from utils.image_io import encode_png

from . import guard

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "decider.json"
POLL_INTERVAL = 0.2


def _next_session(mailbox: Path) -> str:
    """会话号取当前时间；不晚于信箱中已有请求的会话号时（例如时钟回拨后重新载入）取其后一秒，
    使请求 id 的顺序始终是提出的顺序（只读信箱的旁观者按 id 排序）。"""
    now = time.strftime("%Y%m%d-%H%M%S")
    try:
        last = max((path.name[:15] for path in (mailbox / "requests").glob("*.json")), default="")
        if now > last:
            return now
        return time.strftime("%Y%m%d-%H%M%S", time.localtime(time.mktime(time.strptime(last, "%Y%m%d-%H%M%S")) + 1))
    except (OSError, ValueError):
        return now


def _write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


# 逐步画面（各有回执）：consumed 在行动之后由回执写；其余种类的 consumed 在采用答复时写
RECEIPT_KINDS = ("consult", "customize", "drink_keep", "deck_edit")


class RunStopped(Exception):
    """
    严格模式（--no-llm）下的停止结果（GHL 的 docs/maagakumasu/NO_LLM.md §16、STAGE2_PLAN_V2 §5.2 L0）：答复超时、无效、决策者要求停止、
    请求写不进信箱，或停止闩已落下。不同于 fallback：ask() 不返回 None 让调用方执行原有逻辑，而是写下 stopped.json、落下停止闩并
    抛出本异常；动作因此失败，runner 看到 stopped.json 即停止任务。
    """


class ExternalDecider:
    _counter = itertools.count(1)
    _cached = None
    _cached_mtime = None

    # 严格模式（规则决策者，--no-llm）下等一个答复的上限（秒）：规则决策者一两秒内作答，久等即异常
    STRICT_TIMEOUT = 90.0

    def __init__(self, config: dict):
        self.kinds = set(config.get("kinds", ["battle", "week"]))
        self.timeout = float(config.get("timeout_s", 600))
        self.mailbox = ROOT / config.get("mailbox", "debug/decider/mailbox")
        self.session = _next_session(self.mailbox)

    @property
    def strict(self) -> bool:
        """
        严格模式：外部决策者以 --no-llm 启动时在信箱写下 mode.json（strict 为 true）。严格模式下各交互画面的处理不执行原有的
        fallback、不交还原有流程，consumed 在行动之后才写（GHL 的 docs/maagakumasu/NO_LLM.md §11）。
        """
        try:
            return json.loads((self.mailbox / "mode.json").read_text(encoding="utf-8")).get("strict") is True
        except (OSError, ValueError, AttributeError):
            return False

    def stopped(self) -> bool:
        """信箱中已有 stopped.json：此前已为等人处理而停止，未经人移除之前不再发出任何输入。"""
        return (self.mailbox / "stopped.json").exists()

    @classmethod
    def load(cls):
        """读取配置；文件修改后重新加载，未启用时返回 None。"""
        try:
            mtime = CONFIG_PATH.stat().st_mtime
        except OSError:
            return None
        if mtime != cls._cached_mtime:
            cls._cached_mtime = mtime
            try:
                config = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                cls._cached = cls(config) if config.get("enabled") is True else None
                if cls._cached is not None and cls._cached.stopped():
                    STOP.update(latched=True, reason="stopped.json 已在信箱中（此前为等人处理而停止）")
                    logger.error("外部决策：信箱中已有 stopped.json，未经人移除之前不再发出任何输入")
            except Exception:
                logger.exception("外部决策配置读取失败，使用原有逻辑")
                cls._cached = None
        return cls._cached

    def handles(self, kind: str) -> bool:
        return kind in self.kinds

    def ask(self, kind: str, image, candidates: list, fallback=None, state=None, context=None, stopping=None, extra_images=None):
        """提交请求并等待答复；返回选中的候选（附 reason），无有效答复时返回 None。

        extra_images 为 {名称: 截图}，例如奖励逐个预览后的详情画面，写入 frames/ 并在请求的 extra_frames 中列出。
        """
        strict = self.strict
        if strict and STOP["latched"]:
            # 停止闩已落下（本进程停过，或载入时信箱中已有 stopped.json）：不再提出请求，也不让调用方执行原有逻辑。先于候选为空的
            # 返回（审查，GHL 的 NO_LLM.md §24）
            raise RunStopped(STOP.get("reason") or "停止闩已落下")
        if not candidates:
            return None
        request_id = f"{self.session}-{next(self._counter):05d}"
        frame = f"frames/{request_id}.png"
        try:
            _write_atomic(self.mailbox / frame, encode_png(image))
            extra_frames = {}
            for name, extra in (extra_images or {}).items():
                extra_frames[name] = f"frames/{request_id}-{name}.png"
                _write_atomic(self.mailbox / extra_frames[name], encode_png(extra))
            request = {
                "id": request_id,
                "kind": kind,
                "created_at": time.time(),
                "frame": frame,
                "extra_frames": extra_frames,
                "candidates": candidates,
                "fallback": fallback,
                "state": state or {},
                "context": context or {},
            }
            _write_atomic(self.mailbox / "requests" / f"{request_id}.json", json.dumps(request, ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception:
            if strict:
                logger.exception("外部决策请求写入失败")
                self._stop_run(request_id, kind, "严格模式：请求写不进信箱")
            logger.exception("外部决策请求写入失败，使用原有逻辑")
            return None

        logger.info(f"外部决策：等待 {kind} 答复 {request_id}（{len(candidates)} 个候选）")
        response_path = self.mailbox / "responses" / f"{request_id}.json"
        deadline = time.time() + (min(self.timeout, self.STRICT_TIMEOUT) if strict else self.timeout)
        while time.time() < deadline:
            if stopping and stopping():
                self._consumed(request_id, None, "stopped")
                return None
            if response_path.exists():
                try:
                    response = json.loads(response_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    time.sleep(POLL_INTERVAL)
                    continue
                if strict and response.get("stop"):
                    # 决策者要求停止（读取失败、GHL 不可达等，NO_LLM.md §16）：没有可用的候选也不执行原有逻辑
                    self._stop_run(request_id, kind, f"决策者要求停止：{response.get('reason', '')}")
                chosen = next((item for item in candidates if item["id"] == response.get("choice")), None)
                if chosen is None:
                    if strict:
                        self._stop_run(request_id, kind, f"严格模式：答复无效（{response.get('choice')}）")
                    logger.warning(f"外部决策答复无效（{response.get('choice')}），使用原有逻辑")
                    self._consumed(request_id, None, "invalid")
                    return None
                logger.success(f"外部决策：{kind} 选择 {chosen['id']}（{chosen.get('label', '')}）{response.get('reason', '')[:80]}")
                if not strict or kind not in RECEIPT_KINDS:
                    # 严格模式下逐步画面的 consumed 在行动之后由回执写（record_receipt），只写一次；其余种类此时写下实际采用的选择
                    # 与答复的来源（ghl、harness-rule 等，NO_LLM.md §16：每个实际采用的动作都有记录）
                    self._consumed(request_id, chosen["id"], "decider", via=response.get("source"))
                result = {**chosen, "reason": response.get("reason", ""), "request_id": request_id}
                if isinstance(response.get("x"), int) and isinstance(response.get("y"), int):
                    result["point"] = [response["x"], response["y"]]
                if isinstance(response.get("expect"), str) and response["expect"]:
                    result["expect"] = response["expect"]
                # 规则决策者（--no-llm）的答复：画面上须核对的文字、付款操作的 id 与严格模式（不交还原有流程）
                for key in ("checks", "op", "strict", "ticked"):
                    if response.get(key) is not None:
                        result[key] = response[key]
                return result
            time.sleep(POLL_INTERVAL)
        if strict:
            self._stop_run(request_id, kind, f"严格模式：{min(self.timeout, self.STRICT_TIMEOUT):g} 秒内没有答复")
        logger.warning(f"外部决策超时（{self.timeout:.0f} 秒），使用原有逻辑")
        self._consumed(request_id, None, "timeout")
        return None

    def record_change(self, request_id, record: dict, frames: list):
        """
        奖励的重抽、除去经过的画面：frames 为 [(说明, 截图)]，与前一张相同的不存，存为 frames/<请求 id>-change-<序号>.png；
        经过（点击、各画面、结果）写入 changes/<请求 id>.json。写入失败只记日志。
        """
        if not request_id:
            return
        try:
            saved, last = [], None
            for note, image in frames[:60]:
                digest = hashlib.sha1(image[::8, ::8].tobytes()).hexdigest()
                if digest == last:
                    continue
                last = digest
                name = f"frames/{request_id}-change-{len(saved) + 1:02d}.png"
                _write_atomic(self.mailbox / name, encode_png(image))
                saved.append({"frame": name, "what": note})
            record = {"id": request_id, **record, "frames": saved}
            _write_atomic(self.mailbox / "changes" / f"{request_id}.json", json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception:
            logger.exception("重抽、除去的画面保存失败")

    def record_guard(self, request_id, point, why: str, texts: dict):
        """记下守卫拒绝的点击（guard/<请求 id>.json，同一请求多次拒绝时保留最后一次）；写入失败只记日志。"""
        try:
            record = {"id": request_id, "point": list(point), "why": why, "texts": texts, "at": time.time()}
            _write_atomic(self.mailbox / "guard" / f"{request_id}.json", json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception:
            logger.exception("守卫记录写入失败")

    def record_receipt(self, request_id, choice, dispatched, point=None, why: str = ""):
        """
        Agent 按答复行动的回执（receipts/<请求 id>.json）：dispatched 为 True（已发出输入）、False（未发出）或 "claimed"
        （不可撤回的输入发出之前先记下：之后没有最终回执即为结果未定，GHL 的 docs/maagakumasu/NO_LLM.md §11）。
        最终回执写下 consumed（严格模式下只在这里写一次）：发出为该选择；未发出时（守卫拒绝、画面已变）choice 为 null、
        source 为 guard 或 changed，GHL 据此知道 Agent 什么也没做。
        """
        if not request_id:
            return
        try:
            record = {"id": request_id, "choice": choice, "dispatched": dispatched, "point": list(point) if point else None, "why": why, "at": time.time()}
            _write_atomic(self.mailbox / "receipts" / f"{request_id}.json", json.dumps(record, ensure_ascii=False).encode("utf-8"))
            if dispatched == "claimed":
                return
            if dispatched:
                self._consumed(request_id, choice, "decider")
            elif why in ("guard", "changed"):
                self._consumed(request_id, None, why)
            elif self.strict:
                self._consumed(request_id, choice, "decider")
        except Exception:
            logger.exception("回执写入失败")

    def record_stop(self, request_id, kind: str, reason: str):
        """任务停止、等人处理：写入 stopped.json（原因、请求 id、画面）；写入失败只记日志。"""
        try:
            record = {"id": request_id, "kind": kind, "reason": reason, "frame": f"frames/{request_id}.png" if request_id else None, "at": time.time()}
            _write_atomic(self.mailbox / "stopped.json", json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"))
        except Exception:
            logger.exception("停止记录写入失败")

    def stop_without_request(self, kind: str, reason: str):
        """严格模式下没有请求可提时（画面读不出候选）的停止结果：写 stopped.json，落下停止闩，抛出 RunStopped，不执行原有逻辑。"""
        logger.error(f"{kind}：停止任务，请手动处理：{reason}")
        if not STOP["latched"]:
            self.record_stop(None, kind, reason)
        STOP["latched"], STOP["reason"] = True, STOP.get("reason") or reason
        raise RunStopped(reason)

    def _stop_run(self, request_id, kind: str, reason: str):
        """严格模式的停止结果：consumed 记为 stopped（不是 fallback），写 stopped.json，落下停止闩，抛出 RunStopped。"""
        logger.error(f"{kind}：停止任务，请手动处理：{reason}")
        self._consumed(request_id, None, "stopped")
        if not STOP["latched"]:
            self.record_stop(request_id, kind, reason)
        STOP["latched"], STOP["reason"] = True, STOP.get("reason") or reason
        raise RunStopped(reason)

    def _consumed(self, request_id: str, choice, source: str, via=None):
        """记录实际采用的结果；写入失败只记日志，不影响本次决策。"""
        try:
            record = {"id": request_id, "choice": choice, "source": source, "at": time.time()}
            if via:
                record["via"] = via
            _write_atomic(self.mailbox / "consumed" / f"{request_id}.json", json.dumps(record, ensure_ascii=False).encode("utf-8"))
        except Exception:
            logger.exception("外部决策采用记录写入失败")


INTERACTIVE_SAFE_AREAS = ([0, 150, 720, 880], [0, 1030, 720, 110])
# 点击前重新截图，目标窗口与决策时的画面相差超过此值（平均绝对差，0–255）时视为画面已变化，不点击、重新询问
TARGET_CHANGED = 12.0
# 一次访问中守卫拒绝的点击达到此数时停止任务
GUARD_REFUSALS = 3
# 停止闩：任务因等人处理而停止后，本进程不再发出任何点击或滑动（GHL 的 docs/maagakumasu/NO_LLM.md §6）
STOP = {"latched": False, "reason": None}
# 最近一次交互循环是否为严格模式（答复带 strict：规则决策者），供调用方决定是否还可交给原有固定流程
LAST_LOOP = {"strict": False}


def target_changed(before, after, point, box=None) -> bool:
    """点击目标处的画面是否已变化（决策时的截图与点击前重新截取的截图比较）。"""
    if before is None or after is None or before.shape != after.shape:
        return True
    x, y, w, h = guard.target_roi(point, box)
    a = before[y : y + h, x : x + w].astype(float)
    b = after[y : y + h, x : x + w].astype(float)
    return a.size == 0 or float(abs(a - b).mean()) > TARGET_CHANGED


def guarded_tap(
    context, decider, kind, request_id, image, point, *, box=None, expect=None, safe_areas=None, ocr=None, checks=None, choice="tap", state=None
):
    """
    经守卫点击：位置先查（不在安全区域且没有目标文字、或在状态栏与菜单栏：返回 "area"，不读文字）；再重新截图，目标处与决策时的
    画面相同才读文字（目标文字须在包含点击点的文字框中、checks、禁止的文字与危险弹窗）与 state（目标处应有的视觉状态，例如勾选框
    是否已勾选）检查并点击。停止闩已落下时一律不点击，点击前再查一次。点击前写 "claimed" 回执、点击后写 "dispatched"。
    返回 "tapped"、"changed"（画面已变，未点击）、"area" 或 "refused"（守卫拒绝，或已停止）。
    """
    if STOP["latched"]:
        logger.warning(f"{kind}：任务已停止，不再点击 {tuple(point)}")
        return "refused"
    position = guard.check(lambda *_: [], image, point, box=box, expect=expect or None, safe_areas=safe_areas)
    if position.area:
        logger.warning(f"{kind}：点击位置不允许 {tuple(point)}：{position.why}")
        if decider is not None and hasattr(decider, "record_receipt"):
            decider.record_receipt(request_id, choice, False, point, "area")
        return "area"
    fresh = context.tasker.controller.post_screencap().wait().get()
    if target_changed(image, fresh, point, box):
        logger.info(f"{kind}：点击目标处的画面已变化，不点击 {tuple(point)}")
        if decider is not None and hasattr(decider, "record_receipt"):
            decider.record_receipt(request_id, choice, False, point, "changed")
        return "changed"
    verdict = guard.check(ocr or guard.live_ocr(context), fresh, point, box=box, expect=expect, safe_areas=safe_areas, checks=checks)
    if verdict.ok and state is not None and not state(fresh):
        verdict = guard.Verdict(False, "目标处的视觉状态与答复不符（例如勾选框已变）", verdict.texts, False)
    if not verdict.ok:
        logger.warning(f"{kind}：守卫拒绝点击 {tuple(point)}：{verdict.why}")
        if decider is not None:
            decider.record_guard(request_id, point, verdict.why, verdict.texts)
            if hasattr(decider, "record_receipt"):
                decider.record_receipt(request_id, choice, False, point, "area" if verdict.area else "guard")
        return "area" if verdict.area else "refused"
    if STOP["latched"]:
        return "refused"
    if decider is not None and hasattr(decider, "record_receipt"):
        decider.record_receipt(request_id, choice, "claimed", point)
    context.tasker.controller.post_click(int(point[0]), int(point[1])).wait()
    if decider is not None and hasattr(decider, "record_receipt"):
        decider.record_receipt(request_id, choice, True, point)
    return "tapped"


def guarded_swipe(context, decider, kind, request_id, begin, end, *, choice="scroll", checks=None, image=None, ocr=None, duration=500):
    """经停止闩与 checks（画面上须读到的文字）的滑动；返回是否已滑动，结果写入回执。"""
    if STOP["latched"]:
        return False
    if checks:
        fresh = context.tasker.controller.post_screencap().wait().get()
        verdict = guard.check(ocr or guard.live_ocr(context), fresh, (360, 640), checks=checks)
        if not verdict.ok:
            logger.warning(f"{kind}：守卫拒绝滑动：{verdict.why}")
            if decider is not None and hasattr(decider, "record_receipt"):
                decider.record_receipt(request_id, choice, False, begin, "guard")
            return False
    if STOP["latched"]:
        # 核对期间别处落下了停止闩：不滑动
        return False
    context.tasker.controller.post_swipe(int(begin[0]), int(begin[1]), int(end[0]), int(end[1]), duration).wait()
    if decider is not None and hasattr(decider, "record_receipt"):
        decider.record_receipt(request_id, choice, True, begin)
    return True


def stop_task(context, decider, kind, request_id, reason: str) -> bool:
    """
    停止任务、等人处理：落下停止闩（本进程不再发出输入），写下 stopped.json，并让整个任务停止（post_stop：runner 以非零状态退出，
    启动脚本不再重启各跟随进程）。不由任何模型接手。返回 False。
    """
    STOP["latched"], STOP["reason"] = True, reason
    logger.error(f"{kind}：停止任务，请手动处理：{reason}")
    if decider is not None:
        decider.record_stop(request_id, kind, reason)
    stop = getattr(context.tasker, "post_stop", None)
    if callable(stop):
        try:
            stop()
        except Exception:
            logger.exception("停止任务失败")
    return False


def run_interactive(
    context, decider, kind, *, is_done, session_key, screen_info=None, safe_areas=INTERACTIVE_SAFE_AREAS, max_steps=50, step_delay=1.5, ocr=None
):
    """
    逐步把当前画面交给外部决策者，按答复点击/滚动/等待，直到画面离开（is_done 返回 True）、决策者表示结束或要求停止。

    每次输入都经守卫（guard.py）：点击前重新截图，目标处与决策时的画面相同才检查；默认只允许落在 safe_areas 内
    （不含顶部状态栏与最底部菜单栏，避免进入放弃培育等菜单），答复给出目标文字 expect 并在目标处读到时可落在其外
    （仍不可落在顶部状态栏与底部菜单栏）；答复的 checks 须在画面上读到。守卫按文字拒绝三次即停止任务。每次行动后写回执。
    多次无有效答复或步数达到上限时返回，由调用方或主循环继续处理；决策者答复 stop 时停止任务。答复带 strict（规则决策者）时
    为严格模式：上限与多次无效不交还原有流程，而是停止任务。

    Args:
        is_done: 接收当前截图，返回该画面是否已经结束（严格模式下只在决策者答复 done 时结束）。
        screen_info: 附加给决策者的画面说明（例如强化/删除）。
        ocr: 守卫用的识别（测试替身）；默认经 MaaFramework 识别。

    Returns:
        bool: 任务停止时返回 False，其余情况返回 True。
    """
    invalid, refused = 0, 0
    strict = bool(getattr(decider, "strict", False))
    LAST_LOOP["strict"] = strict

    def give_up(request_id, why):
        if strict:
            return stop_task(context, decider, kind, request_id, f"严格模式：{why}")
        logger.warning(f"{kind}：{why}，交还原有流程")
        return True

    for step in range(max_steps):
        if context.tasker.stopping or STOP["latched"]:
            return False
        image = context.tasker.controller.post_screencap().wait().get()
        if not strict and is_done(image):
            return True
        candidates = [
            {"id": "tap", "label": "点击画面中的一个位置（答复须给出 x、y；只能落在安全区域内，或给出目标文字 expect）", "box": safe_areas[0]},
            {"id": "scroll_down", "label": "向下滚动列表", "box": safe_areas[0]},
            {"id": "scroll_up", "label": "向上滚动列表", "box": safe_areas[0]},
            {"id": "wait", "label": "等待画面变化", "box": [0, 0, 0, 0]},
            {"id": "done", "label": "本画面的操作已完成", "box": [0, 0, 0, 0]},
            {"id": "stop", "label": "停止任务、等人处理（未知画面等）", "box": [0, 0, 0, 0]},
        ]
        chosen = decider.ask(
            kind,
            image,
            candidates,
            fallback="wait",
            state={"safe_areas": [list(area) for area in safe_areas], "screen": screen_info or {}},
            context={"session_key": session_key, "step": step},
            stopping=lambda: context.tasker.stopping,
        )
        if context.tasker.stopping:
            return False
        if not chosen:
            invalid += 1
            if invalid >= 3:
                return give_up(None, "决策者多次无有效答复")
            time.sleep(step_delay)
            continue
        if chosen.get("strict"):
            strict = LAST_LOOP["strict"] = True
        action = chosen["id"]
        request_id = chosen.get("request_id")
        if action == "done":
            return True
        if action == "stop":
            return stop_task(context, decider, kind, request_id, chosen.get("reason") or "决策者要求停止")
        if action == "tap":
            x, y = chosen.get("point") or (None, None)
            if x is None:
                invalid += 1
                logger.warning(f"{kind}：点击答复没有坐标")
                if invalid >= 3:
                    return give_up(request_id, "点击答复多次无效")
                continue
            result = guarded_tap(
                context, decider, kind, request_id, image, (x, y), expect=chosen.get("expect"), safe_areas=safe_areas, ocr=ocr, checks=chosen.get("checks")
            )
            if result == "area":
                # 位置不允许（原有规则）：算作无效答复，三次后交还原有流程（严格模式下停止）
                invalid += 1
                if invalid >= 3:
                    return give_up(request_id, "点击位置多次不允许")
                continue
            if result == "refused":
                refused += 1
                if STOP["latched"] or refused >= GUARD_REFUSALS:
                    return stop_task(context, decider, kind, request_id, f"守卫拒绝了 {refused} 次点击")
                continue
            if result == "changed":
                time.sleep(0.5)
                continue
        elif action in ("scroll_down", "scroll_up"):
            # 两个方向都从 y=800 起手：强化/删除弹窗上半是所选卡的详情，从那里起手的拖动不滚动下方的卡牌网格（约 y 690–1100）
            begin, end = ((360, 800), (360, 500)) if action == "scroll_down" else ((360, 800), (360, 1100))
            if not guarded_swipe(context, decider, kind, request_id, begin, end, choice=action, checks=chosen.get("checks"), ocr=ocr):
                refused += 1
                if STOP["latched"] or refused >= GUARD_REFUSALS:
                    return stop_task(context, decider, kind, request_id, f"守卫拒绝了 {refused} 次输入")
                continue
        else:
            if hasattr(decider, "record_receipt"):
                decider.record_receipt(request_id, action, False, None, "no input")
            time.sleep(1.0)
        time.sleep(step_delay)
    return give_up(None, "步数达到上限")
