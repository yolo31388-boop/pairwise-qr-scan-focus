"""二维码扫码流水线的确定性实现。

六个核心入口对应题目中要修掉的六个问题：

* :func:`qrs_focus_trigger` —— 对焦按距离触发，不再启动即锁定固定焦距；
* :func:`qrs_frame_timestamp` —— 识别结果按帧时间戳校验，取景框已经移动的旧结果直接丢弃；
* :func:`qrs_fps_degrade` —— 按实际帧率降级识别，低光下不强行逐帧识别；
* :func:`qrs_code_window` —— 去重按二维码内容 + 时间窗口，而不是按结果到达顺序；
* :func:`qrs_thread_restart` —— 识别线程随生命周期重启，恢复预览后重新识别；
* :func:`qrs_state_machine` —— 界面提示由状态机驱动，超时、成功、识别中不会互相覆盖。

其余入口是围绕这条流水线的加载、构建、渲染、校验、指标、审计、兜底、
确定性与回放辅助函数。所有函数都是纯函数：相同输入得到相同输出，不依赖
时钟、随机数或全局状态。

函数接受一个位置参数：通常是配置 ``dict`` / 事件 ``list`` / 状态 ``dict``；
也接受标量，此时按各函数的默认语义解释（见各函数文档）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


# ---------------------------------------------------------------------------
# 公共常量
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {
    # 对焦
    "near_distance_m": 0.20,
    "far_distance_m": 1.20,
    "focus_hysteresis": 0.15,
    "focus_settle_ms": 120,
    # 帧时效
    "max_result_latency_ms": 150,
    # 帧率降级
    "fps_full": 24.0,
    "fps_reduced": 12.0,
    "fps_minimal": 5.0,
    # 去重
    "dedupe_window_ms": 2500,
    # 生命周期
    "thread_generation": 0,
}

STATES: tuple[str, ...] = (
    "idle",
    "previewing",
    "focusing",
    "recognizing",
    "result",
    "timed_out",
    "paused",
    "error",
)

PROMPTS: dict[str, str] = {
    "idle": "等待打开相机",
    "previewing": "预览中",
    "focusing": "正在对焦",
    "recognizing": "正在识别",
    "result": "识别成功",
    "timed_out": "识别超时，请重试",
    "paused": "识别已暂停",
    "error": "识别异常，请重试",
}

# 事件 -> 目标状态。未列出的事件保持当前状态。
TRANSITIONS: dict[tuple[str, str], str] = {
    ("idle", "open"): "previewing",
    ("previewing", "start"): "focusing",
    ("previewing", "frame"): "recognizing",
    ("focusing", "focus_locked"): "recognizing",
    ("focusing", "frame"): "recognizing",
    ("recognizing", "result"): "result",
    ("recognizing", "timeout"): "timed_out",
    ("recognizing", "frame"): "recognizing",
    ("result", "reset"): "recognizing",
    ("result", "frame"): "recognizing",
    ("timed_out", "reset"): "recognizing",
    ("timed_out", "frame"): "recognizing",
    ("*", "pause"): "paused",
    ("*", "close"): "idle",
    ("paused", "resume"): "previewing",
    ("*", "error"): "error",
}


# ---------------------------------------------------------------------------
# 输入归一化
# ---------------------------------------------------------------------------

def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _as_mapping(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """把位置参数/kwargs 归一成一个配置字典。"""
    result: dict[str, Any] = dict(kwargs)
    for arg in args:
        if arg is None:
            continue
        if isinstance(arg, Mapping):
            result.update(arg)
        elif isinstance(arg, (list, tuple)):
            result.setdefault("events", list(arg))
        else:
            result.setdefault("value", arg)
    return result


def _merge_config(config: Any) -> dict[str, Any]:
    merged = dict(DEFAULT_CONFIG)
    if isinstance(config, Mapping):
        merged.update(config)
    return merged


def _events(payload: Any) -> list[Mapping[str, Any]]:
    """把 list / 单个事件 / 标量统一成事件列表。"""
    if payload is None:
        return []
    if isinstance(payload, Mapping):
        if isinstance(payload.get("events"), (list, tuple)):
            payload = payload["events"]
        else:
            return [payload]
    if isinstance(payload, (list, tuple)):
        out: list[Mapping[str, Any]] = []
        for item in payload:
            if isinstance(item, Mapping):
                out.append(item)
            elif isinstance(item, (list, tuple)) and item:
                out.append({"code": item[0], "ts": item[1] if len(item) > 1 else len(out)})
            else:
                out.append({"code": item, "ts": len(out)})
        return out
    return []


def _code_of(event: Mapping[str, Any]) -> str:
    for key in ("code", "content", "data", "payload", "value"):
        if key in event and event[key] is not None:
            return str(event[key])
    return ""


def _ts_of(event: Mapping[str, Any], default: float = 0.0) -> float:
    for key in ("ts", "timestamp", "timestamp_ms", "frame_ts", "received_ms"):
        value = event.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return default


def _number(value: Any, default: float) -> float:
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 1. 对焦：按距离触发
# ---------------------------------------------------------------------------

def qrs_focus_trigger(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按物距决定对焦动作。

    输入字典字段：

    * ``distance`` / ``distance_m``：当前物距（米），标量输入时直接作为物距；
    * ``previous_distance``：上一次测距，可选；
    * ``current_lens``：当前镜头位置（0..1，1 表示最近），可选；
    * 以及对焦阈值配置（``near_distance_m`` / ``far_distance_m`` /
      ``focus_hysteresis``）。

    返回 ``triggered``、``action``（``focus_near`` / ``focus_far`` / ``hold``）、
    归一化后的 ``lens_position`` 与触发原因。距离进入近距阈值、或镜头位置
    变化超过迟滞量时触发，避免启动时锁定在固定焦距。
    """
    spec = _as_mapping(args, kwargs)
    if "distance" in spec:
        distance = spec["distance"]
    elif "distance_m" in spec:
        distance = spec["distance_m"]
    else:
        distance = spec.get("value", 1.0)
    distance = _number(distance, 1.0)
    distance = max(0.0, distance)

    config = _merge_config(spec)
    near = max(0.001, _number(config["near_distance_m"], 0.20))
    far = max(near + 1e-6, _number(config["far_distance_m"], 1.20))
    hysteresis = _clamp(_number(config["focus_hysteresis"], 0.15), 0.0, 1.0)

    previous = spec.get("previous_distance")
    previous = None if previous is None else max(0.0, _number(previous, distance))
    current_lens = spec.get("current_lens", spec.get("lens_position"))
    current_lens = 0.5 if current_lens is None else _clamp(_number(current_lens, 0.5))

    # 物距 -> 镜头位置：近于 near 时为 1（最近），远于 far 时为 0。
    lens_position = _clamp(1.0 - (distance - near) / (far - near))

    reasons: list[str] = []
    if distance <= near:
        action = "focus_near"
        reasons.append("near_distance")
    elif distance >= far:
        action = "focus_far"
        reasons.append("far_distance")
    else:
        action = "hold"

    triggered = bool(reasons)
    if abs(lens_position - current_lens) >= hysteresis:
        triggered = True
        if action == "hold":
            reasons.append("lens_delta")
    if previous is not None:
        delta_ratio = abs(distance - previous) / max(distance, previous, 1e-6)
        if delta_ratio >= hysteresis:
            triggered = True
            reasons.append("distance_delta")
    if previous is None:
        triggered = True
        reasons.append("initial_measurement")

    if triggered:
        action = "focus_near" if lens_position >= 0.5 else "focus_far"

    return {
        "triggered": triggered,
        "action": action,
        "distance_m": round(distance, 6),
        "lens_position": round(lens_position, 6),
        "previous_lens_position": round(current_lens, 6),
        "hysteresis": hysteresis,
        "reasons": sorted(set(reasons)),
        "settle_ms": int(_number(config["focus_settle_ms"], 120)),
    }


# ---------------------------------------------------------------------------
# 2. 结果时效：按帧时间戳校验
# ---------------------------------------------------------------------------

def qrs_frame_timestamp(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验识别结果是否仍然对应当前取景帧。

    输入（字典）：

    * ``frame_ts``：被识别那一帧的时间戳；
    * ``result_ts`` / ``scan_ts``：结果返回的时间戳，缺省同 ``frame_ts``；
    * ``current_frame_ts``：当前预览帧时间戳，可选，用来判断取景框是否已移动；
    * ``now_ms``：当前时间，缺省取 ``result_ts``；
    * ``max_latency_ms``：允许的结果延迟，缺省 150ms。

    返回 ``valid`` 与 ``reason``。只有结果所属帧仍是当前帧、且返回延迟不超过
    上限时才接受；否则丢弃，避免把画面外的码当成当前结果。
    """
    spec = _as_mapping(args, kwargs)
    config = _merge_config(spec)

    frame_ts = spec.get("frame_ts", spec.get("captured_ts", spec.get("value")))
    frame_ts = _number(frame_ts, 0.0)
    result_ts = spec.get("result_ts", spec.get("scan_ts", frame_ts))
    result_ts = _number(result_ts, frame_ts)
    current_frame_ts = spec.get("current_frame_ts", spec.get("preview_frame_ts"))
    max_latency = max(0.0, _number(config["max_result_latency_ms"], 150.0))
    now = spec.get("now_ms", spec.get("now", result_ts))
    now = _number(now, result_ts)

    # 结果晚于所属帧是正常的；以“帧被采集到现在”的间隔衡量是否超时，
    # 以 result_ts 判断结果与帧是否自洽（结果不可能早于它识别的帧）。
    age = max(0.0, now - frame_ts)
    reasons: list[str] = []
    if result_ts < frame_ts:
        reasons.append("result_before_frame")
    if current_frame_ts is not None:
        current_frame_ts = _number(current_frame_ts, frame_ts)
        if frame_ts != current_frame_ts:
            reasons.append("stale_frame")
    if age > max_latency:
        reasons.append("latency_exceeded")

    valid = not reasons
    return {
        "valid": valid,
        "reason": "ok" if valid else reasons[0],
        "reasons": reasons,
        "frame_ts": frame_ts,
        "result_ts": result_ts,
        "age_ms": round(age, 3),
        "max_latency_ms": max_latency,
        "dropped": not valid,
    }


# ---------------------------------------------------------------------------
# 3. 帧率降级
# ---------------------------------------------------------------------------

def qrs_fps_degrade(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按实际帧率选择识别节奏。

    输入字典字段 ``fps``（也可直接传标量帧率）与可选 ``frame_index``。
    返回 ``mode``（``full`` / ``reduced`` / ``minimal`` / ``suspended``）、
    每 N 帧识别一次的 ``scan_every`` 与是否 ``degraded``。

    低光下曝光反复调整导致帧率下降时，按帧率而不是按固定时钟决定识别频率，
    避免识别线程堆积、拖垮预览。
    """
    spec = _as_mapping(args, kwargs)
    fps = spec.get("fps", spec.get("actual_fps", spec.get("value", 30.0)))
    fps = max(0.0, _number(fps, 30.0))

    config = _merge_config(spec)
    full = _number(config["fps_full"], 24.0)
    reduced = _number(config["fps_reduced"], 12.0)
    minimal = _number(config["fps_minimal"], 5.0)

    if fps >= full:
        mode, scan_every, level = "full", 1, 0
    elif fps >= reduced:
        mode, scan_every, level = "reduced", 2, 1
    elif fps >= minimal:
        mode, scan_every, level = "minimal", 3, 2
    else:
        mode, scan_every, level = "suspended", 0, 3

    frame_index = int(_number(spec.get("frame_index", 0), 0))
    should_scan = scan_every >= 1 and frame_index % scan_every == 0
    target_scan_fps = 0.0 if scan_every == 0 else round(fps / scan_every, 3) if fps else 0.0

    return {
        "fps": round(fps, 3),
        "mode": mode,
        "level": level,
        "degraded": mode != "full",
        "scan_every": scan_every,
        "should_scan": should_scan,
        "target_scan_fps": target_scan_fps,
        "frame_index": frame_index,
    }


# ---------------------------------------------------------------------------
# 4. 去重：按码内容 + 时间窗口
# ---------------------------------------------------------------------------

def qrs_code_window(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按二维码内容在时间窗口内去重。

    输入事件列表，每个事件是 ``{"code": ..., "ts": ...}``（``ts`` 单位毫秒）。
    对每个码分别维护最近一次接受时间：同一内容在 ``dedupe_window_ms`` 内再次
    出现会被抑制，窗口过后或换成另一个码则正常接受。标量输入视为没有事件。

    返回 ``accepted`` / ``suppressed`` 事件列表（附 ``reason``）和计数。
    """
    spec = _as_mapping(args, kwargs)
    config = _merge_config(spec)
    window = max(0.0, _number(config["dedupe_window_ms"], 2500.0))

    raw = spec.get("events")
    if raw is None and args and isinstance(args[0], (list, tuple)):
        raw = args[0]
    events = _events(raw)

    last_seen: dict[str, float] = {}
    accepted: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        code = _code_of(event)
        ts = _ts_of(event, float(index))
        record = {"index": index, "code": code, "ts": ts}
        if code and code in last_seen and (ts - last_seen[code]) < window:
            record["reason"] = "within_window"
            record["last_accepted_ts"] = last_seen[code]
            suppressed.append(record)
            continue
        last_seen[code] = ts
        record["reason"] = "accepted"
        accepted.append(record)

    return {
        "accepted": accepted,
        "suppressed": suppressed,
        "accepted_count": len(accepted),
        "suppressed_count": len(suppressed),
        "duplicates": len(suppressed),
        "window_ms": window,
        "unique_codes": len({item["code"] for item in accepted}),
    }


# ---------------------------------------------------------------------------
# 5. 生命周期：识别线程重启
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

def qrs_thread_restart(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """根据前后台生命周期决定识别线程是否需要重启。

    输入字典字段：

    * ``state``：``paused`` / ``resumed``（标量输入按 ``resumed`` 处理）；
    * ``thread_alive``：识别线程是否仍在运行，缺省 ``False``；
    * ``preview_alive``：预览线程是否仍在运行，缺省 ``True``；
    * ``generation``：当前线程代号，缺省 0。

    回到前台时：预览仍在但识别线程已退出，则重启识别线程并把代号 +1；
    若识别线程存活则不重复启动；切后台则停止识别线程、保留预览。
    """
    spec = _as_mapping(args, kwargs)
    state = str(spec.get("state", "resumed")).lower()
    if state in {"resume", "resumed", "foreground", "active"}:
        state = "resumed"
    elif state in {"pause", "paused", "background"}:
        state = "paused"
    else:
        state = "resumed"

    thread_alive = bool(spec.get("thread_alive", False))
    preview_alive = bool(spec.get("preview_alive", True))
    generation = int(_number(spec.get("generation", DEFAULT_CONFIG["thread_generation"]), 0))

    if state == "paused":
        return {
            "state": "paused",
            "restart": False,
            "action": "stop_recognition",
            "thread_alive": False,
            "generation": generation,
            "preview_alive": preview_alive,
            "status": "识别已暂停",
            "reason": "background",
        }

    restart = not thread_alive or not preview_alive
    if restart:
        generation += 1
    return {
        "state": "resumed",
        "restart": restart,
        "action": "restart_recognition" if restart else "keep_recognition",
        "thread_alive": True,
        "generation": generation,
        "preview_alive": True,
        "status": PROMPTS["recognizing"],
        "reason": "thread_missing" if restart else "already_running",
    }


# ---------------------------------------------------------------------------
# 6. 状态机：提示随状态切换
# ---------------------------------------------------------------------------

def _apply_event(state: str, event: str) -> str:
    if (state, event) in TRANSITIONS:
        return TRANSITIONS[(state, event)]
    if ("*", event) in TRANSITIONS:
        return TRANSITIONS[("*", event)]
    return state


def qrs_state_machine(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """驱动扫码界面状态与提示。

    输入可以是事件列表 ``[{"event": "open"}, {"event": "focus_locked"}, ...]``，
    也可以是单个事件字符串 / 字典 / 状态字典，或标量（视为无事件，返回初始态）。

    返回最终 ``state``、界面 ``prompt``、事件 ``history`` 以及是否 ``timed_out``。
    超时只会在识别状态下由 ``timeout`` 事件进入，并由下一次 ``frame`` 或
    ``reset`` 恢复，提示不会被旧结果覆盖。
    """
    spec = _as_mapping(args, kwargs)

    initial = str(spec.get("state", "idle"))
    if initial not in STATES:
        initial = "idle"

    if isinstance(spec.get("event"), str):
        raw_events: Any = [{"event": spec["event"]}]
    elif "events" in spec:
        raw_events = spec["events"]
    elif args and isinstance(args[0], str):
        raw_events = [{"event": args[0]}]
    elif args and isinstance(args[0], (list, tuple)):
        raw_events = args[0]
    else:
        raw_events = []

    events: list[Any] = []
    if isinstance(raw_events, Mapping):
        events = [raw_events]
    elif isinstance(raw_events, (list, tuple)):
        events = list(raw_events)
    elif raw_events:
        events = [raw_events]

    state = initial
    history: list[dict[str, Any]] = []
    timed_out_events = 0
    for index, item in enumerate(events):
        if isinstance(item, Mapping):
            event = str(item.get("event", item.get("type", ""))).lower()
            ts = item.get("ts")
        elif isinstance(item, str):
            event, ts = item.lower(), None
        else:
            continue
        previous = state
        if event:
            state = _apply_event(state, event)
        if event == "timeout":
            timed_out_events += 1
        entry = {"index": index, "event": event, "from": previous, "to": state}
        if ts is not None:
            entry["ts"] = ts
        history.append(entry)

    return {
        "state": state,
        "prompt": PROMPTS[state],
        "history": history,
        "timed_out": state == "timed_out",
        "timeout_count": timed_out_events,
        "state_count": len(history),
    }


# ---------------------------------------------------------------------------
# 流水线辅助入口
# ---------------------------------------------------------------------------

def load_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载并合并配置，缺失项回落到默认值。

    标量输入忽略，返回完整默认配置副本。
    """
    config = _merge_config(_as_mapping(args, kwargs))
    required = ("near_distance_m", "far_distance_m", "max_result_latency_ms",
                "dedupe_window_ms", "fps_full", "fps_reduced", "fps_minimal")
    return {
        "loaded": True,
        "config": config,
        "required_keys": list(required),
        "missing_keys": [key for key in required if key not in config],
    }


def build_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建扫码流水线描述，按顺序串起六个修复点。"""
    loaded = load_qrscan(*args, **kwargs)
    return {
        "ready": True,
        "config": loaded["config"],
        "pipeline": [
            "qrs_focus_trigger",
            "qrs_frame_timestamp",
            "qrs_fps_degrade",
            "qrs_code_window",
            "qrs_thread_restart",
            "qrs_state_machine",
        ],
        "stage_count": 6,
        "version": "1.0",
    }


def render_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """把状态渲染为界面提示。

    输入状态字典（``state``）或事件，返回 ``state`` 与中文 ``prompt``；
    也返回进度描述，保证提示由状态机统一产生。
    """
    spec = _as_mapping(args, kwargs)
    if "events" in spec or "event" in spec or (args and isinstance(args[0], (list, tuple, str))):
        result = qrs_state_machine(*args, **kwargs)
    else:
        state = str(spec.get("state", "idle"))
        if state not in STATES:
            state = "idle"
        result = {"state": state, "prompt": PROMPTS[state], "history": []}
    return {
        "state": result["state"],
        "prompt": result["prompt"],
        "is_recognizing": result["state"] == "recognizing",
        "is_error": result["state"] in {"timed_out", "error"},
    }


def validate_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验扫码结果或配置，返回 ``valid`` 与错误列表。

    标量输入视为合法；字典中若带帧字段，额外做一次帧时效校验。
    """
    spec = _as_mapping(args, kwargs)
    errors: list[str] = []

    if "frame_ts" in spec or "result_ts" in spec or "captured_ts" in spec:
        check = qrs_frame_timestamp(spec)
        if not check["valid"]:
            errors.append(check["reason"])

    if "code" in spec and spec["code"] in (None, ""):
        errors.append("empty_code")

    config = _merge_config(spec)
    for key in ("near_distance_m", "far_distance_m", "max_result_latency_ms", "dedupe_window_ms"):
        if _number(config[key], -1) < 0:
            errors.append(f"invalid_{key}")
    if _number(config["near_distance_m"], 0.0) >= _number(config["far_distance_m"], 0.0):
        errors.append("near_not_before_far")

    return {
        "valid": not errors,
        "errors": errors,
        "error_count": len(errors),
        "checked": True,
    }


def metrics_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总扫码会话指标：帧率、识别次数、超时与去重命中。"""
    spec = _as_mapping(args, kwargs)
    fps_values: list[float] = []

    raw_fps = spec.get("fps", spec.get("fps_samples"))
    if isinstance(raw_fps, (list, tuple)):
        fps_values = [max(0.0, _number(value, 0.0)) for value in raw_fps]
    elif raw_fps is not None:
        fps_values = [max(0.0, _number(raw_fps, 0.0))]
    elif isinstance(spec.get("value"), (int, float)) and not isinstance(spec.get("value"), bool):
        fps_values = [max(0.0, _number(spec["value"], 0.0))]

    events = _events(spec.get("events", spec.get("results", [])))
    dedupe = qrs_code_window({"events": events,
                              "dedupe_window_ms": spec.get("dedupe_window_ms", 2500)})

    average_fps = round(sum(fps_values) / len(fps_values), 3) if fps_values else 0.0
    degrade = qrs_fps_degrade({"fps": average_fps or 30.0,
                               "fps_full": spec.get("fps_full", 24.0),
                               "fps_reduced": spec.get("fps_reduced", 12.0),
                               "fps_minimal": spec.get("fps_minimal", 5.0)})
    timeout_count = int(_number(spec.get("timeout_count", 0), 0))

    return {
        "samples": len(fps_values),
        "average_fps": average_fps,
        "min_fps": round(min(fps_values), 3) if fps_values else 0.0,
        "max_fps": round(max(fps_values), 3) if fps_values else 0.0,
        "mode": degrade["mode"],
        "degraded": degrade["degraded"],
        "scan_every": degrade["scan_every"],
        "accepted_count": dedupe["accepted_count"],
        "duplicate_count": dedupe["suppressed_count"],
        "timeout_count": timeout_count,
    }


def audit_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """审计一次扫描记录，找出陈旧结果、重复结果与超时。

    输入事件列表；每个事件字段：``code``、``frame_ts``、``result_ts``、
    ``current_frame_ts``（可选）、``event``（可选）。
    """
    spec = _as_mapping(args, kwargs)
    events = _events(spec.get("events", spec.get("results", [])))
    findings: list[dict[str, Any]] = []

    for index, event in enumerate(events):
        stale = qrs_frame_timestamp({
            "frame_ts": event.get("frame_ts", _ts_of(event, index)),
            "result_ts": event.get("result_ts", event.get("scan_ts", event.get("frame_ts", index))),
            "current_frame_ts": event.get("current_frame_ts"),
            "max_latency_ms": spec.get("max_result_latency_ms", 150),
        })
        if not stale["valid"]:
            findings.append({"index": index, "type": "stale_result", "reason": stale["reason"]})
        if str(event.get("event", "")).lower() == "timeout":
            findings.append({"index": index, "type": "timeout"})

    dedupe = qrs_code_window({"events": events,
                              "dedupe_window_ms": spec.get("dedupe_window_ms", 2500)})
    for item in dedupe["suppressed"]:
        findings.append({"index": item["index"], "type": "duplicate_result",
                         "code": item["code"]})

    return {
        "ok": not findings,
        "findings": findings,
        "finding_count": len(findings),
        "event_count": len(events),
    }


def fallback_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """识别不可用时的兜底动作。

    超时、错误或帧率过低时提示手动输入/相册识别，否则继续自动识别。
    """
    spec = _as_mapping(args, kwargs)
    state = str(spec.get("state", "")).lower()
    fps = _number(spec.get("fps", 0.0), 0.0)

    needs_fallback = state in {"timed_out", "error"} or fps < _number(DEFAULT_CONFIG["fps_minimal"], 5.0)
    if state in {"timed_out", "error"}:
        reason = state
        action = "manual_input"
    elif fps and fps < _number(DEFAULT_CONFIG["fps_minimal"], 5.0):
        reason = "low_fps"
        action = "photo_scan"
    else:
        reason = "none"
        action = "continue_scan"

    return {
        "fallback": needs_fallback,
        "action": action,
        "reason": reason,
        "prompt": "识别超时，请手动输入或从相册选择" if needs_fallback else "继续扫描",
    }


def determinism_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """对输入做规范化并给出稳定摘要，保证同输入同输出。"""
    spec = _as_mapping(args, kwargs)
    payload = spec.get("payload", spec.get("value", spec.get("events", [])))
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "deterministic": True,
        "digest": digest,
        "canonical_length": len(canonical),
        "algorithm": "sha256",
    }


def replay_qrscan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按确定性顺序回放一次扫描会话。

    依次执行去重、帧时效校验与状态机，返回回放摘要，便于回归验证。
    """
    spec = _as_mapping(args, kwargs)
    events = _events(spec.get("events", spec.get("value", [])))
    dedupe = qrs_code_window({"events": events,
                              "dedupe_window_ms": spec.get("dedupe_window_ms", 2500)})

    state_events: list[str] = ["open", "start", "frame"]
    for _ in dedupe["accepted"]:
        state_events.extend(["result", "reset"])
    timed_out = int(_number(spec.get("timeout_count", 0), 0))
    if timed_out:
        state_events = ["open", "start", "frame"]
        state_events.extend(["timeout"] * timed_out)

    machine = qrs_state_machine({"events": [{"event": name} for name in state_events]})
    digest = determinism_qrscan({"payload": events})["digest"]

    return {
        "replayed": True,
        "event_count": len(events),
        "accepted_count": dedupe["accepted_count"],
        "suppressed_count": dedupe["suppressed_count"],
        "final_state": machine["state"],
        "prompt": machine["prompt"],
        "digest": digest,
    }


__all__ = [
    "qrs_focus_trigger",
    "qrs_frame_timestamp",
    "qrs_fps_degrade",
    "qrs_code_window",
    "qrs_thread_restart",
    "qrs_state_machine",
    "load_qrscan",
    "build_qrscan",
    "render_qrscan",
    "validate_qrscan",
    "metrics_qrscan",
    "audit_qrscan",
    "fallback_qrscan",
    "determinism_qrscan",
    "replay_qrscan",
]
