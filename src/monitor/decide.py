#!/usr/bin/env python3
"""监测决策编排：state 构造 -> JEV 三问 -> 动作映射。

对外只暴露 judge_stock()，其余实现在 jev_questions.py 与 action_map.py。
"""
import os
import sys
from typing import Any, Dict

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from monitor.action_map import (  # noqa: F401  (re-export)
    ACTION_ADD, ACTION_ENTRY, ACTION_EXIT, ACTION_HOLD, ACTION_INSUFFICIENT,
    ACTION_REDUCE, ACTION_WAIT, HIGHLIGHT_ACTIONS, MIN_MARGIN, map_action,
)
from monitor.jev_questions import build_state, run_jev

_SOCIAL_SOURCE = None


def _social_source():
    """数据源单例：实时源故障时只需探测一次，避免每只票重复超时。"""
    global _SOCIAL_SOURCE
    if _SOCIAL_SOURCE is None:
        from data_provider import get_source
        _SOCIAL_SOURCE = get_source("social_security_fund")
    return _SOCIAL_SOURCE


def _get_social_fund_state(stock_code: str) -> Dict[str, Any]:
    """读该票社保信号（实时十大流通股东优先，失败回退本地快照）。

    返回结构保留 status / coverage，供 JEV 问句与报告区分
    「不在十大流通股东」「ETF 不适用」「数据不可用」「快照降级」。
    """
    try:
        src = _social_source()
        if src is None:
            return {"held": False, "status": "unavailable", "coverage": "unavailable",
                    "latest_change": "none", "error": "数据源未注册"}
        return src.get_stock_signal(stock_code)
    except Exception as exc:
        return {"held": False, "status": "unavailable", "coverage": "unavailable",
                "latest_change": "none", "error": str(exc)[:120]}


def judge_stock(quote: Dict[str, Any], news: Dict[str, Any],
                market: Dict[str, Any], use_mock: bool = False,
                social_fund: Dict[str, Any] = None) -> Dict[str, Any]:
    """对单只股票做完整决策（state + 三问 + 动作映射）。"""
    if social_fund is None:
        social_fund = _get_social_fund_state(quote.get("code", ""))
    state = build_state(quote, news, market, social_fund=social_fund)
    jev = {
        "entry": run_jev(state, "entry", quote, news, market, use_mock, social_fund=social_fund),
        "add": run_jev(state, "add", quote, news, market, use_mock, social_fund=social_fund),
        "reduce": run_jev(state, "reduce", quote, news, market, use_mock, social_fund=social_fund),
    }
    action = map_action(jev, quote)
    return {
        "code": quote.get("code"),
        "name": quote.get("name"),
        "quote": quote,
        "news": news,
        "state": state,
        "jev": jev,
        "action": action["action"],
        "action_reason": action["reason"],
        "action_basis": action["basis"],
        "social_fund": social_fund,
        "highlight": action["action"] in HIGHLIGHT_ACTIONS,
    }
