#!/usr/bin/env python3
"""JEV 问题构造与调用层（监测用）。

每个股票做三个二值判断（jev_adapter.jev_yes_no, mode=choice）：
  1. entry   -> 是否建仓/买入
  2. add     -> 是否加仓
  3. reduce  -> 是否卖出/减仓

AMD choice 模式的标定（实测确认）：
  - `probabilities.yes/no` 是两侧概率，之和为 1
  - `confidence` **不是**概率，而是两侧概率的差值（margin）
    例：yes=0.535 / no=0.465 -> confidence=0.070（实质是抛硬币）
  - 因此「yes」只有在 margin 足够大时才算方向性结论
"""
import os
import sys
import time
from typing import Any, Dict, Optional

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from engine import jev_adapter

# ---- JEV 调用重试与限速配置（与 src/decision/adapter.py 同口径）----
JEV_MAX_RETRIES = int(os.environ.get("JEV_MAX_RETRIES", "5"))
JEV_BACKOFF_BASE_S = float(os.environ.get("JEV_BACKOFF_BASE_S", "4.0"))
JEV_INTER_CALL_DELAY_S = float(os.environ.get("JEV_INTER_CALL_DELAY_S", "3.0"))

_JEV_RETRYABLE_ERROR_CODES = {"timeout", "transport", "bridge_error",
                              "rate_limit", "server_error"}

_JEV_BUCKET_CAPACITY = int(os.environ.get("JEV_BUCKET_CAPACITY", "3"))
_JEV_BUCKET_RATE = float(os.environ.get("JEV_BUCKET_RATE", 1.0 / 3.0))
_JEV_BUCKET_LOCK = __import__("threading").Lock()
_JEV_BUCKET_NEXT_ALLOWED = 0.0


def _jev_acquire_token(timeout_s: float = 30.0) -> bool:
    """线程安全 token bucket 限速（stdlib threading + time.monotonic）。

    依据：AMD global_concurrency_rate_limit 与现有 JEV_INTER_CALL_DELAY_S=3.0
    （≈ 1/3 req/s）。默认容量 3、速率 1/3 req/s。

    与现有 time.sleep(JEV_INTER_CALL_DELAY_S) 的关系：
    - 原实现：每次真实调用后无条件 sleep 3s，多线程下会互相阻塞且不感知 429；
    - 新实现：acquire() 在桶空时阻塞等待 refill，桶满时立即放行；
      多线程并发下仍保持速率上限。
    - 保留 JEV_INTER_CALL_DELAY_S 作为 acquire 的最小间隔下限，
      两者叠加使用：acquire() 保证全局速率，sleep 保证单次调用间隔。
    """
    global _JEV_BUCKET_NEXT_ALLOWED
    deadline = time.monotonic() + timeout_s
    while True:
        with _JEV_BUCKET_LOCK:
            now = time.monotonic()
            if now >= _JEV_BUCKET_NEXT_ALLOWED:
                # 桶内有 token：放行，并预留下一个 token 的可用时刻
                interval = max(1.0 / max(_JEV_BUCKET_RATE, 1e-6), JEV_INTER_CALL_DELAY_S)
                _JEV_BUCKET_NEXT_ALLOWED = now + interval
                return True
            wait = _JEV_BUCKET_NEXT_ALLOWED - now
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(wait, 0.5))


def _classify_result_error(result: Dict[str, Any]) -> str:
    """把 jev_adapter 原始返回归一化为 error_code。

    MCP bridge 透传的 429 响应只有 http_status 字段、没有 error_code，
    不在此处归一化会被 _parse_choice 误判为 unknown。
    """
    if result.get("ok"):
        return "ok"
    ec = result.get("error_code")
    if ec:
        return ec
    hs = result.get("http_status")
    if hs == 429:
        return "rate_limit"
    if hs is not None:
        if 500 <= hs < 600:
            return "server_error"
        if hs == 401:
            return "auth"
        if hs == 402:
            return "insufficient"
        if hs == 403:
            return "forbidden"
        if hs == 404:
            return "not_found"
    return "unknown"


def _is_retryable(result: Dict[str, Any]) -> bool:
    """判断 JEV 调用失败是否可重试（429 / transport / bridge 瞬时错误）。"""
    if result.get("ok"):
        return False
    if result.get("http_status") == 429:
        return True
    if result.get("error_code") in _JEV_RETRYABLE_ERROR_CODES:
        return True
    detail = (result.get("error_message") or result.get("detail") or "")
    d = detail.lower()
    if "rate limit" in d or "429" in d:
        return True
    return False


def build_state(quote: Dict[str, Any], news: Dict[str, Any],
                market: Dict[str, Any],
                social_fund: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造送入 JEV 的标准化 state（不含持仓与成本价）。"""
    news_titles = [it.get("title", "") for it in news.get("items", []) if it.get("title")]
    sf = social_fund or {}
    return {
        "code": quote.get("code"),
        "name": quote.get("name"),
        "price": quote.get("price"),
        "prev_close": quote.get("prev_close"),
        "change_pct": quote.get("change_pct"),
        "anchor_price": quote.get("anchor"),
        "anchor_deviation_pct": quote.get("deviation"),
        "anchor_status": quote.get("status"),
        "pe": quote.get("pe"),
        "news_titles": news_titles,
        "market_verdict": market.get("verdict"),
        "market_context": market.get("summary"),
        "data_asof": quote.get("timestamp"),
        "social_fund": {
            "held": sf.get("held", False),
            "status": sf.get("status", "ok"),
            "coverage": sf.get("coverage", "top10_free_float"),
            "funds_count": sf.get("funds_count", 0),
            "total_shares": sf.get("total_shares", 0),
            "change_shares": sf.get("change_shares", 0),
            "latest_change": sf.get("latest_change", "none"),
            "quarter": sf.get("quarter", ""),
            "as_of": sf.get("as_of", ""),
            "exit_period": sf.get("exit_period"),
            "holders": [
                {"fund_name": h.get("fund_name", ""), "shares": h.get("shares", 0),
                 "change_type": h.get("change_type", "unchanged")}
                for h in (sf.get("holders") or [])[:5]
            ],
        },
    }


_CHANGE_CN = {"new": "新进", "increase": "增持", "decrease": "减持",
              "unchanged": "持有不变", "exit": "跌出前十", "none": "无"}


def social_fund_text(social_fund: Optional[Dict[str, Any]]) -> str:
    """把社保信号转成一句事实描述（区分四种口径，避免误导模型）。"""
    sf = social_fund or {}
    status = sf.get("status") or ("ok" if sf.get("held") else "none")
    coverage = sf.get("coverage", "")
    if status == "not_applicable":
        return "社保基金观察：该标的为 ETF，不适用十大流通股东口径。"
    if status == "unavailable":
        return "社保基金观察：实时数据不可用（%s），不能据此推断未持有。" % (
            (sf.get("error") or "unknown")[:80])
    if sf.get("held"):
        holders = "、".join(
            "%s %s 股（%s）" % (h.get("fund_name", ""), "{:,}".format(int(h.get("shares", 0))),
                               _CHANGE_CN.get(h.get("change_type", "unchanged"),
                                              h.get("change_type", "")))
            for h in (sf.get("holders") or [])[:5])
        text = "社保基金观察：%s 共 %s 家组合进入十大流通股东，合计 %s 股（%s），最新变动：%s，报告期 %s。" % (
            sf.get("quarter", ""), sf.get("funds_count", 0),
            "{:,}".format(int(sf.get("total_shares", 0))),
            "{:+,}".format(int(sf.get("change_shares", 0))),
            _CHANGE_CN.get(sf.get("latest_change", "none"),
                           sf.get("latest_change", "none")),
            sf.get("as_of") or sf.get("quarter", ""))
        if holders:
            text += "组合明细：%s。" % holders
        if coverage == "stale_snapshot" or status == "degraded":
            text += "（注意：此为本地快照口径，数据可能残缺。）"
        return text
    if sf.get("exit_period"):
        return ("社保基金观察：最新报告期 %s 十大流通股东中未见社保组合，"
                "上一持有期为 %s；跌出前十不等于清仓。" % (
                    sf.get("as_of") or sf.get("quarter") or "N/A", sf.get("exit_period")))
    if coverage == "stale_snapshot" or status == "degraded":
        return ("社保基金观察：本地快照中该票无记录（快照已知残缺），"
                "不能据此推断未持有。")
    return ("社保基金观察：最新报告期 %s 十大流通股东中未见社保组合；"
            "该口径仅覆盖前十大，不等于未持有。" % (sf.get("as_of") or "N/A"))



def _question_text(kind: str, quote: Dict[str, Any], news: Dict[str, Any],
                   market: Dict[str, Any],
                   social_fund: Optional[Dict[str, Any]] = None) -> str:
    """生成判断问题（choice 模式 instructions）。"""
    name = quote.get("name", "")
    price = quote.get("price")
    anchor = quote.get("anchor")
    dev = quote.get("deviation")
    chg = quote.get("change_pct")
    status = quote.get("status")
    news_titles = [it.get("title", "") for it in news.get("items", []) if it.get("title")]
    news_text = "；".join(news_titles[:3]) if news_titles else "（未抓到最新新闻）"
    mkt = market.get("summary", "无外部指数数据")

    sf_text = social_fund_text(social_fund)

    facts = (
        "%s（%s）当前价 %s 元，锚价 %s 元，偏离锚价 %s%%（%s），今日涨跌 %s%%。"
        "最新公开消息：%s。大盘环境：%s。%s"
    ) % (
        name, quote.get("code"), price,
        anchor if anchor is not None else "无",
        dev if dev is not None else "N/A",
        status, chg if chg is not None else "N/A",
        news_text, mkt, sf_text,
    )

    if kind == "entry":
        return facts + "基于以上事实，此时是否值得建仓买入该标的？"
    if kind == "add":
        return facts + "基于以上事实，此时是否值得对已有仓位加仓？"
    return facts + "基于以上事实，此时是否应当卖出或减仓该标的？"


def _no_text(kind: str, quote: Dict[str, Any]) -> str:
    """choice 模式的 no 侧说明。"""
    name = quote.get("name", "")
    if kind == "entry":
        return "%s 当前的锚价偏离、消息面、大盘环境与社保基金观察信号不支持此时建仓。" % name
    if kind == "add":
        return "%s 当前的锚价偏离、消息面、大盘环境与社保基金观察信号不支持此时加仓。" % name
    return "%s 当前的锚价偏离、消息面、大盘环境与社保基金观察信号不支持此时卖出或减仓。" % name


def _parse_choice(result: Dict[str, Any]) -> Dict[str, Any]:
    """解析 jev_yes_no 返回的 choice 结果。"""
    if not result.get("ok"):
        return {
            "ok": False,
            "error_code": _classify_result_error(result),
            "error_message": (
                result.get("error_message") or result.get("detail") or ""
            )[:150],
        }
    answers = result.get("answers") or {}
    ans = answers.get("answer") or {}
    choice = ans.get("choice")
    if choice is None:
        noul = ans.get("noul")
        if noul is None:
            return {"ok": False, "error_code": "parse_error",
                    "error_message": "answers.answer 无 choice/noul 字段"}
        choice = "yes" if noul >= 0.5 else "no"
    probs = ans.get("probabilities") or {}
    yes_p = probs.get("yes")
    no_p = probs.get("no")
    margin = ans.get("confidence")
    if margin is None and yes_p is not None and no_p is not None:
        margin = abs(yes_p - no_p)
    return {
        "ok": True,
        "answer": choice,
        "confidence": ans.get("confidence"),
        "margin": margin,
        "probabilities": probs,
        "yes_prob": yes_p,
        "no_prob": no_p,
    }


def run_jev(state: Dict[str, Any], kind: str, quote: Dict[str, Any],
             news: Dict[str, Any], market: Dict[str, Any],
             use_mock: bool = False,
             social_fund: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """执行一次 JEV 二值判断。

    内置重试/退避：对 429 / transport / bridge_error 等瞬时错误按
    4s / 8s / 12s / 16s / 20s 退避重试（与 src/decision/adapter.py 同口径）。
    真实调用之间额外加 JEV_INTER_CALL_DELAY_S 间隔，避免触发 AMD
    global_concurrency_rate_limit。
    """
    q = _question_text(kind, quote, news, market, social_fund=social_fund)
    nt = _no_text(kind, quote)
    mock_response = None
    if use_mock:
        mock_response = {
            "ok": True,
            "model": "mock",
            "answers": {
                "answer": {
                    "type": "choice",
                    "choice": "no",
                    "confidence": 0.5,
                    "probabilities": {"yes": 0.5, "no": 0.5},
                }
            },
        }
    last_result = None
    for attempt in range(JEV_MAX_RETRIES):
        r = jev_adapter.jev_yes_no(state=state, question=q, no_text=nt,
                                   mode="choice", use_mock=use_mock,
                                   mock_response=mock_response)
        last_result = r
        if r.get("ok"):
            break
        if _is_retryable(r) and attempt < JEV_MAX_RETRIES - 1:
            wait = JEV_BACKOFF_BASE_S * (attempt + 1)
            print("  JEV retry %d/%d for %s [%s] in %.0fs: %s" % (
                attempt + 1, JEV_MAX_RETRIES, quote.get("code"), kind,
                wait, (r.get("error_message") or r.get("detail") or "")[:80]))
            time.sleep(wait)
            continue
        break

    # 限速：真实调用前 acquire token bucket（阻塞等待 refill，而非无条件 sleep）。
    # mock 模式不消耗真实配额，因此跳过。
    if not use_mock:
        acquired = _jev_acquire_token(timeout_s=max(60.0, JEV_BACKOFF_BASE_S * JEV_MAX_RETRIES))
        if not acquired:
            print("  JEV token bucket acquire timed out for %s [%s]" % (
                quote.get("code"), kind))

    parsed = _parse_choice(last_result)
    parsed["question"] = q
    return parsed
