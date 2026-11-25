#!/usr/bin/env python3
"""社保基金持仓信号（实时，按股票查东财十大流通股东）。

为什么不用本地快照：
  scratch/social_fund/raw/*_all.json 每只基金只抓了第 1 页 500 行
  （实际 1223-1827 行，丢弃 40-59%），据此得出「未持有」会误判。
  本模块改为逐股票查 RPT_F10_EH_FREEHOLDERS，拿到每期十大流通股东全量。

口径限制：只覆盖「十大流通股东」名单。
  不在名单 != 未持有；局部持仓可能低于第十名而不可见。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC_ROOT = os.path.dirname(_HERE)
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)

from data_provider.base import DataSource, SourceHealth  # noqa: E402

API_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT_NAME = "RPT_F10_EH_FREEHOLDERS"
COLUMNS = ("SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,END_DATE,HOLDER_NAME,"
           "HOLD_NUM,HOLD_NUM_CHANGE,HOLDER_MARKET_CAP,HOLDER_RANK")
PAGE_SIZE = 500
DEFAULT_TIMEOUT_S = float(os.environ.get("SOCIAL_FUND_LIVE_TIMEOUT", "20"))

QUARTER_ENDS = {"03-31", "06-30", "09-30", "12-31"}
COVERAGE_LABEL = "top10_free_float"
SOURCE_LABEL = "eastmoney_free_holders"


def _num_of(code: str) -> str:
    return str(code).strip().lower().lstrip("shzk")


def is_etf(code: str) -> bool:
    """ETF / 场内基金不适用十大流通股东口径。"""
    num = _num_of(code)
    if not num.isdigit() or len(num) != 6:
        return False
    return num.startswith("5") or num.startswith("15") or num.startswith("16")


def _secucode(code: str) -> str:
    """sh600276 -> 600276.SH；sz000963 -> 000963.SZ。"""
    raw = str(code).strip()
    num = _num_of(raw)
    lowered = raw.lower()
    if lowered.startswith("sz") or num.startswith(("0", "1", "2", "3")):
        return "%s.SZ" % num
    return "%s.SH" % num


def _classify(change: Any, hold_num: int) -> str:
    """把 HOLD_NUM_CHANGE 归一化为 new/increase/decrease/unchanged。"""
    text = str(change).strip()
    if text in ("新进", "新增"):
        return "new"
    if text in ("不变", "未变", ""):
        return "unchanged"
    if "增" in text or "加仓" in text:
        return "increase"
    if "减" in text:
        return "decrease"
    try:
        delta = int(float(text))
    except (TypeError, ValueError):
        return "unchanged"
    if delta > 0:
        return "increase"
    if delta < 0:
        return "decrease"
    return "unchanged"


def _delta_shares(change: Any, hold_num: int) -> int:
    """环比变动股数；「新进」按全部新股计算，「不变」为 0。"""
    text = str(change).strip()
    if text in ("新进", "新增"):
        return hold_num
    if text in ("不变", "未变", ""):
        return 0
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def _is_social(name: str) -> bool:
    return "社保" in (name or "")


def _fetch_rows(code: str, timeout: float = DEFAULT_TIMEOUT_S) -> List[Dict[str, Any]]:
    """请求单只股票的十大流通股东全表（按报告期倒序）。"""
    query = urllib.parse.urlencode({
        "reportName": REPORT_NAME,
        "columns": COLUMNS,
        "filter": '(SECUCODE="%s")' % _secucode(code),
        "pageNumber": 1,
        "pageSize": PAGE_SIZE,
        "sortColumns": "END_DATE",
        "sortTypes": -1,
        "source": "WEB",
        "client": "WEB",
    })
    req = urllib.request.Request(
        "%s?%s" % (API_URL, query),
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("success"):
        raise RuntimeError("eastmoney: %s" % (payload.get("message") or "unknown"))
    return ((payload.get("result") or {}).get("data") or [])


def _group_periods(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按报告期分组，只保留季末口径（剔除 IPO 等非季末披露日）。"""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        end_date = str(row.get("END_DATE") or "")[:10]
        if len(end_date) != 10 or end_date[5:] not in QUARTER_ENDS:
            continue
        buckets.setdefault(end_date, []).append(row)
    return [{"period": p, "rows": buckets[p]} for p in sorted(buckets, reverse=True)]


def _period_summary(period: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    holders = []
    for row in rows:
        if not _is_social(row.get("HOLDER_NAME", "")):
            continue
        hold_num = int(float(row.get("HOLD_NUM") or 0))
        change = row.get("HOLD_NUM_CHANGE")
        holders.append({
            "fund_name": row.get("HOLDER_NAME", ""),
            "shares": hold_num,
            "change_shares": _delta_shares(change, hold_num),
            "change_type": _classify(change, hold_num),
            "rank": row.get("HOLDER_RANK"),
            "market_value_yi": round(float(row.get("HOLDER_MARKET_CAP") or 0) / 1e8, 2),
        })
    holders.sort(key=lambda h: -h["shares"])
    return {
        "period": period,
        "funds_count": len(holders),
        "total_shares": sum(h["shares"] for h in holders),
        "change_shares": sum(h["change_shares"] for h in holders),
        "market_value_yi": round(sum(h["market_value_yi"] for h in holders), 2),
        "holders": holders,
    }


def _overall_change(periods: List[Dict[str, Any]]) -> str:
    """当前期多组合合成一个方向：new > increase > decrease > unchanged。"""
    if not periods or not periods[0]["funds_count"]:
        return "none"
    kinds = {h["change_type"] for h in periods[0]["holders"]}
    for kind in ("new", "increase", "decrease"):
        if kind in kinds:
            return kind
    return "unchanged"


def extract_social_signals(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从十大流通股东原始行提取社保信号（纯函数，便于离线测试）。"""
    periods = [_period_summary(g["period"], g["rows"]) for g in _group_periods(rows)]
    held_periods = [p for p in periods if p["funds_count"]]
    # 「最新报告期」与「最近一次持有期」要分开看：若最新季已跌出前十，
    # held 必须为 False，另用 exit_period 记录上一持有期。
    latest_period = periods[0]["period"] if periods else ""
    latest = held_periods[0] if held_periods and held_periods[0]["period"] == latest_period else None
    exit_period: Optional[str] = None
    change = "none"
    if latest is not None:
        change = _overall_change([latest])
    elif len(periods) > 1 and periods[1]["funds_count"]:
        # 只有「紧邻上一期」还持有才算本期跌出前十；更早的持仓不作为退出信号
        exit_period = periods[1]["period"]
        change = "exit"
    return {
        "status": "ok",
        "coverage": COVERAGE_LABEL,
        "source": SOURCE_LABEL,
        "held": latest is not None,
        "funds_count": latest["funds_count"] if latest else 0,
        "total_shares": latest["total_shares"] if latest else 0,
        "total_mv_yi": latest["market_value_yi"] if latest else 0.0,
        "change_shares": latest["change_shares"] if latest else 0,
        "latest_change": change,
        "quarter": latest["period"] if latest else latest_period,
        "as_of": latest_period,
        "exit_period": exit_period,
        "holders": latest["holders"] if latest else [],
        "history": [
            {"period": p["period"], "funds_count": p["funds_count"],
             "total_shares": p["total_shares"], "change_shares": p["change_shares"]}
            for p in periods[:8]
        ],
    }


def _blank_signal(status: str, coverage: str) -> Dict[str, Any]:
    return {
        "status": status, "coverage": coverage, "source": SOURCE_LABEL,
        "held": False, "funds_count": 0, "total_shares": 0, "total_mv_yi": 0.0,
        "change_shares": 0, "latest_change": "none", "quarter": "", "as_of": "",
        "exit_period": None, "holders": [], "history": [],
    }


def _unavailable(reason: str) -> Dict[str, Any]:
    sig = _blank_signal("unavailable", "unavailable")
    sig["error"] = reason[:160]
    return sig


def _not_applicable(code: str) -> Dict[str, Any]:
    sig = _blank_signal("not_applicable", "not_applicable")
    sig["latest_change"] = "not_applicable"
    sig["note"] = "ETF 不适用十大流通股东口径（%s）" % code
    return sig


def get_live_signal(code: str, timeout: float = DEFAULT_TIMEOUT_S) -> Dict[str, Any]:
    """单只股票的实时社保信号；失败时显式返回 unavailable，不伪装成未持有。"""
    if is_etf(code):
        return _not_applicable(code)
    try:
        rows = _fetch_rows(code, timeout=timeout)
    except Exception as exc:  # 网络/接口/解析失败统一归类
        return _unavailable("%s: %s" % (type(exc).__name__, exc))
    if not rows:
        return _unavailable("接口返回空数据")
    signal = extract_social_signals(rows)
    if not signal["history"]:
        return _unavailable("无季末十大流通股东记录")
    return signal


class SocialFundLiveDataSource(DataSource):
    """按股票实时查询社保基金持仓（东财十大流通股东）。"""

    @property
    def name(self) -> str:
        return "social_security_fund_live"

    @property
    def is_available(self) -> bool:
        # 标准库 urllib 恒可用；真正的可达性由 health_check / get_stock_signal 兜底
        return True

    def provider_config(self) -> Dict[str, Any]:
        return {
            "api_url": API_URL,
            "report_name": REPORT_NAME,
            "page_size": PAGE_SIZE,
            "timeout_s": DEFAULT_TIMEOUT_S,
            "coverage": COVERAGE_LABEL,
        }

    def health_check(self) -> SourceHealth:
        probe = get_live_signal("sh600276")
        cfg = self.provider_config()
        if probe.get("status") == "unavailable":
            return SourceHealth(name=self.name, available=False,
                                detail="实时接口不可用: %s" % probe.get("error", ""),
                                config=cfg, error_code="api_unreachable")
        return SourceHealth(name=self.name, available=True,
                            detail="实时接口可用，最新报告期 %s（覆盖：十大流通股东）"
                                   % probe.get("as_of", "N/A"),
                            config=cfg)

    def fetch_stock_holders(self, stock_code: str) -> List[Dict[str, Any]]:
        if is_etf(stock_code):
            return []
        return _fetch_rows(stock_code)

    def get_stock_signal(self, stock_code: str) -> Dict[str, Any]:
        return get_live_signal(stock_code)
