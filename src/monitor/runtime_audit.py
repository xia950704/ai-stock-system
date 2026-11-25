#!/usr/bin/env python3
"""运行期模型与速率口径（报告头 + JSON 共用）。

解决的问题：配置里写的是 Clef，实际服务可能是别的模型；报告的「5 RPM」
是配置值，而真实吞吐取决于调用次数与整段耗时。这里把两者分开记：
  - requested_model：代码请求的模型名
  - served_models：供应商响应回显的模型名（可能多个、也可能未回显）
  - effective_rpm：按相邻调用首尾跨度算出的稳态 RPM（无单次时间才退回整段均值）
"""
import time
from typing import Any, Dict, List

__all__ = ["start_run", "elapsed_s", "summarize_runtime", "render_model_facts"]

_RUN_EPOCH = None


def start_run() -> None:
    """标记本轮 JEV 批次起点；仅在当前进程内用于计算每次调用的偏移。"""
    global _RUN_EPOCH
    _RUN_EPOCH = time.monotonic()


def elapsed_s() -> float:
    """距本轮起点的秒数；未调用 start_run 时返回 0。"""
    if _RUN_EPOCH is None:
        return 0.0
    return time.monotonic() - _RUN_EPOCH


def call_offset() -> float:
    """本次调用的偏移（秒）。没有批次起点时返回 0，调用方自行忽略。"""
    return elapsed_s()


def _fmt_rpm(v) -> str:
    """5.0 -> "5"，7.5 -> "7.5"；避免报告里出现 "5.00 RPM"。"""
    if v is None:
        return "N/A"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return ("%g" % f)


def summarize_runtime(stocks, requested_model, configured_rpm, interval_s,
                      wall_s) -> Dict[str, Any]:
    """汇总本次运行的真实调用口径（报告头与 JSON 共用）。

    区分三件事，避免「报告说 Clef、日志说别的模型」：
      - requested：代码请求的模型名
      - served：供应商响应里回显的模型名（可多个）
      - rate：按整段窗口算出的实际 RPM，而不是配置值
    """
    calls = 0
    attempts = 0
    rate_limited = 0
    errors = 0
    modes = set()
    served: Dict[str, int] = {}
    unknown_model = 0
    offsets: List[float] = []
    for row in stocks or []:
        for j in (row.get("jev") or {}).values():
            if not isinstance(j, dict):
                continue
            calls += 1
            at = j.get("at_s")
            if isinstance(at, (int, float)):
                offsets.append(float(at))
            attempts += int(j.get("attempts") or 0)
            rate_limited += int(j.get("rate_limited") or 0)
            modes.add(j.get("mode") or "real")
            if not j.get("ok"):
                errors += 1
            name = j.get("served_model")
            if name:
                served[name] = served.get(name, 0) + 1
            elif j.get("ok"):
                unknown_model += 1
    window = max(float(wall_s or 0), 0.0)
    retries = max(attempts - calls, 0)
    mode = "mock" if modes == {"mock"} else ("mixed" if "mock" in modes else "real")

    # 稳态速率按「相邻调用首次发出」的跨度算：第 1 次不占间隔，
    # 直接用 calls/window 会把短批次算成远高于配置的假象（如 3 次算成 6.5 RPM，
    # 实际每次间隔 12s = 5 RPM）。
    span_s = None
    steady_rpm = None
    if len(offsets) >= 2:
        span_s = max(offsets) - min(offsets)
        if span_s > 0:
            steady_rpm = round((len(offsets) - 1) / (span_s / 60.0), 2)
    gross_rpm = round(calls / (window / 60.0), 2) if window > 0 else None
    if mode == "mock":
        steady_rpm = None
        gross_rpm = None
    return {
        "requested_model": requested_model,
        "served_models": served,
        "served_unknown": unknown_model,
        "calls": calls,
        "attempts": attempts,
        "retries": retries,
        "rate_limited": rate_limited,
        "errors": errors,
        "mode": mode,
        "window_s": round(window, 1),
        "span_s": round(span_s, 1) if span_s is not None else None,
        # mock 不消耗配额，算出来的 RPM 只会误导，显式给 None。
        "effective_rpm": steady_rpm if steady_rpm is not None else gross_rpm,
        "gross_rpm": gross_rpm,
        "configured_rpm": configured_rpm,
        "interval_s": interval_s,
        "serial": True,
    }


def render_model_facts(lines: List[str], result: Dict[str, Any], fmt_num) -> None:
    """报告头的模型与速率口径：一行决策模型，一行真实调用与速率。

    模型名以供应商响应回显为「实际」，未回显时显式写「未回显」，
    不能让配置值冒充实测值。
    """
    requested = result.get("jev_model")
    runtime = result.get("jev_runtime") or {}
    if not requested and not runtime:
        return

    served = runtime.get("served_models") or {}
    served_txt = "、".join(
        "%s×%d" % (name, count) for name, count in sorted(
            served.items(), key=lambda kv: (-kv[1], kv[0]))) or "未回显"
    unknown = runtime.get("served_unknown") or 0
    if unknown:
        served_txt += "（另有 %d 次成功但无模型名）" % unknown
    if runtime.get("mode") == "mock":
        lines.append("> 决策模型：mock（未调用真实模型）；请求名 %s" % (requested or "N/A"))
    elif requested:
        lines.append("> 决策模型：请求 %s；供应商回显 %s" % (requested, served_txt))
    else:
        lines.append("> 决策模型：供应商回显 %s" % served_txt)

    if not runtime:
        if result.get("jev_rpm") is not None:
            lines.append("> 调用速率：串行 %s RPM（配置值，本报告未记录实测）"
                         % _fmt_rpm(result.get("jev_rpm")))
        return

    if runtime.get("mode") == "mock":
        lines.append("> 调用速率：mock 运行，未计入 RPM（配置串行 %s RPM）"
                     % _fmt_rpm(runtime.get("configured_rpm")))
        return

    parts = []
    if runtime.get("configured_rpm") is not None:
        interval = runtime.get("interval_s")
        parts.append("串行 %s RPM%s" % (
            _fmt_rpm(runtime.get("configured_rpm")),
            "（%.1fs/次）" % float(interval) if interval else ""))
    if runtime.get("effective_rpm") is not None:
        if runtime.get("span_s"):
            parts.append("实测首尾间隔 %.2f RPM（%d 次，跨度 %.0fs）" % (
                runtime["effective_rpm"], runtime.get("calls", 0),
                runtime["span_s"]))
        else:
            parts.append("整段 %d 次 / %.1f 分钟 = %.2f RPM（未记录单次时间）" % (
                runtime.get("calls", 0), (runtime.get("window_s") or 0) / 60.0,
                runtime["effective_rpm"]))
    if runtime.get("retries"):
        parts.append("重试 %d 次" % runtime["retries"])
    if runtime.get("rate_limited"):
        parts.append("命中 429 %d 次" % runtime["rate_limited"])
    if runtime.get("errors"):
        parts.append("失败 %d 问" % runtime["errors"])
    if parts:
        lines.append("> 调用速率：%s" % "；".join(parts))
    else:
        lines.append("> 调用速率：未记录")
