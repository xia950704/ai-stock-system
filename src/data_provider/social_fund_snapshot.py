"""社保基金持仓快照数据源（读取 Eastmoney API 归一化后的本地 JSON）。

两代快照并存，覆盖口径不同，必须分别标注：
  - 全量组合口径（source=eastmoney_rpt_f10_allmarket，由
    src/scripts/fetch/fetch_social_allmarket.py 生成）：按组合号枚举、分页拉全，
    coverage=top10_free_float_snapshot，status=snapshot。
  - 旧首页快照（每只基金只抓第 1 页 500 行）：已知残缺，
    coverage=stale_snapshot，status=degraded。

该源在 JEV 链路中仍只作为实时源的降级兜底；两者都只覆盖十大流通股东。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from typing import Any, Dict, List, Optional

from .base import DataSource, SourceHealth
from .env import load_env

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))

load_env(["SOCIAL_FUND_DATA_DIR"], os.path.join(_PROJECT_ROOT, ".env"))

FULL_SOURCE = "eastmoney_rpt_f10_allmarket"
COVERAGE_FULL = "top10_free_float_snapshot"
COVERAGE_STALE = "stale_snapshot"


@dataclass
class SocialFundHolding:
    fund_code: str
    fund_name: str
    stock_code: str
    stock_name: str
    quarter: str
    market_value: float
    pct_of_nav: float
    pct_of_float: float
    shares: int
    change_type: str
    change_shares: int
    prev_shares: int
    change_type_qoq: str
    source: str

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SocialFundHolding":
        valid = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in d.items() if k in valid}
        filtered.setdefault("prev_shares", 0)
        filtered.setdefault("change_type_qoq", filtered.get("change_type", "unchanged"))
        return cls(**filtered)

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


class SocialSecurityFundDataSource(DataSource):
    """社保基金持仓快照适配器（本地 JSON，非实时）。"""

    def __init__(self, data_dir: Optional[str] = None):
        if data_dir:
            self._data_dir = data_dir
        elif os.environ.get("SOCIAL_FUND_DATA_DIR"):
            self._data_dir = os.path.expanduser(os.environ["SOCIAL_FUND_DATA_DIR"])
        else:
            project_scratch = os.path.join(_PROJECT_ROOT, "scratch", "social_fund", "data")
            self._data_dir = (project_scratch if os.path.isdir(project_scratch)
                              else os.path.expanduser("~/harness/social_fund"))

    @property
    def name(self) -> str:
        return "social_security_fund_snapshot"

    @property
    def is_available(self) -> bool:
        return os.path.isfile(os.path.join(self._data_dir, "holdings_latest.json"))

    def provider_config(self) -> Dict[str, Any]:
        return {
            "data_dir": self._data_dir,
            "latest_exists": os.path.isfile(os.path.join(self._data_dir, "holdings_latest.json")),
            "q3_exists": os.path.isfile(os.path.join(self._data_dir, "holdings_2026Q3.json")),
            "q2_exists": os.path.isfile(os.path.join(self._data_dir, "holdings_2026Q2.json")),
        }

    def health_check(self) -> SourceHealth:
        config = self.provider_config()
        missing = [k for k in ("latest_exists", "q3_exists", "q2_exists") if not config.get(k)]
        if missing:
            return SourceHealth(name=self.name, available=False,
                                detail="缺失核心数据文件: %s" % [m.replace("_exists", "") for m in missing],
                                config=config, error_code="missing_files")
        try:
            with open(os.path.join(self._data_dir, "holdings_latest.json"), encoding="utf-8") as f:
                latest = json.load(f)
            total_mv = sum(h["market_value"] for h in latest)
            return SourceHealth(
                name=self.name, available=True,
                detail="%d 只基金，%d 只股票，%d 条持仓，总市值 %.2f 亿（快照口径，可能残缺）" % (
                    len({h["fund_code"] for h in latest}), len({h["stock_code"] for h in latest}),
                    len(latest), total_mv / 1e8),
                config=config)
        except Exception as e:
            return SourceHealth(name=self.name, available=False,
                                detail="读取数据失败: %s" % e, config=config,
                                error_code="read_error")

    def _load_quarter(self, quarter: str) -> List[SocialFundHolding]:
        fname = "holdings_latest.json" if quarter == "latest" else "holdings_%s.json" % quarter
        fpath = os.path.join(self._data_dir, fname)
        if not os.path.isfile(fpath):
            return []
        with open(fpath, encoding="utf-8") as f:
            data = json.load(f)
        return [SocialFundHolding.from_dict(h) for h in data]

    def fetch_holdings(self, quarter: str = "latest", fund_code: Optional[str] = None,
                       stock_code: Optional[str] = None) -> List[Dict[str, Any]]:
        holdings = self._load_quarter(quarter)
        if fund_code:
            holdings = [h for h in holdings if h.fund_code == fund_code]
        if stock_code:
            holdings = [h for h in holdings if h.stock_code == stock_code]
        return [h.to_dict() for h in holdings]

    def fetch_fund_summary(self, quarter: str = "latest") -> List[Dict[str, Any]]:
        by_fund: Dict[str, List[SocialFundHolding]] = {}
        for h in self._load_quarter(quarter):
            by_fund.setdefault(h.fund_code, []).append(h)
        summary = [{
            "fund_code": code, "fund_name": hs[0].fund_name if hs else "",
            "holdings_count": len(hs),
            "total_market_value": sum(h.market_value for h in hs),
            "unique_stocks": len({h.stock_code for h in hs}),
        } for code, hs in by_fund.items()]
        summary.sort(key=lambda x: -x["total_market_value"])
        return summary

    def fetch_stock_holders(self, stock_code: str, quarter: str = "latest") -> List[Dict[str, Any]]:
        hs = [h for h in self._load_quarter(quarter) if h.stock_code == stock_code]
        hs.sort(key=lambda x: -x.market_value)
        return [h.to_dict() for h in hs]

    def get_stock_signal(self, stock_code: str, quarter: str = "latest") -> Dict[str, Any]:
        """快照口径单票信号；缺失时不与「确实未持有」混同。

        全量组合口径的快照仍是离线数据，但覆盖完整度高于旧首页快照，
        因此用 coverage/status 区分，避免把新数据也说成「已知残缺」。
        """
        base = {"held": False, "funds_count": 0, "total_shares": 0,
                "total_mv_yi": 0.0, "latest_change": "none", "quarter": quarter,
                "status": "degraded", "coverage": COVERAGE_STALE,
                "source": "local_snapshot", "exit_period": None, "holders": []}
        try:
            hs = self.fetch_stock_holders(stock_code, quarter)
        except Exception:
            base["error"] = "快照读取失败"
            return base
        if not hs:
            return base
        full = all(h.get("source") == FULL_SOURCE for h in hs)
        coverage = COVERAGE_FULL if full else COVERAGE_STALE
        status = "snapshot" if full else "degraded"
        rank = {"unchanged": 0, "decrease": 1, "increase": 2, "new": 3, "exit": 4}
        kinds = [h.get("change_type_qoq") or h.get("change_type", "unchanged") for h in hs]
        holders = [{
            "fund_name": h.get("fund_name", ""),
            "shares": int(h.get("shares", 0)),
            "change_type": h.get("change_type_qoq") or h.get("change_type", "unchanged"),
            "change_shares": int(h.get("change_shares", 0)),
        } for h in sorted(hs, key=lambda x: -int(x.get("shares", 0)))]
        return {
            "held": True,
            "funds_count": len({h.get("fund_code", "") for h in hs}),
            "total_shares": sum(int(h.get("shares", 0)) for h in hs),
            "total_mv_yi": round(sum(float(h.get("market_value", 0)) for h in hs) / 1e8, 2),
            "latest_change": max(kinds, key=lambda x: rank.get(x, 0)),
            "quarter": hs[0].get("quarter", quarter),
            "status": status, "coverage": coverage,
            "source": "local_snapshot", "exit_period": None, "holders": holders,
        }

    def fetch_changes(self, from_quarter: str = "2026Q2",
                      to_quarter: str = "2026Q3") -> List[Dict[str, Any]]:
        prev = {"%s|%s" % (h.fund_code, h.stock_code): h for h in self._load_quarter(from_quarter)}
        curr = {"%s|%s" % (h.fund_code, h.stock_code): h for h in self._load_quarter(to_quarter)}
        changes = []
        for key in set(prev) | set(curr):
            p, c = prev.get(key), curr.get(key)
            if p and c:
                chg = c.shares - p.shares
                changes.append({"fund_code": c.fund_code, "stock_code": c.stock_code,
                                "stock_name": c.stock_name, "prev_shares": p.shares,
                                "curr_shares": c.shares, "change_shares": chg,
                                "change_type": "increase" if chg > 0 else
                                                ("decrease" if chg < 0 else "unchanged"),
                                "prev_market_value": p.market_value,
                                "curr_market_value": c.market_value})
            elif c:
                changes.append({"fund_code": c.fund_code, "stock_code": c.stock_code,
                                "stock_name": c.stock_name, "prev_shares": 0,
                                "curr_shares": c.shares, "change_shares": c.shares,
                                "change_type": "new", "prev_market_value": 0,
                                "curr_market_value": c.market_value})
            elif p:
                changes.append({"fund_code": p.fund_code, "stock_code": p.stock_code,
                                "stock_name": p.stock_name, "prev_shares": p.shares,
                                "curr_shares": 0, "change_shares": -p.shares,
                                "change_type": "exit",
                                "prev_market_value": p.market_value, "curr_market_value": 0})
        changes.sort(key=lambda x: (-abs(x["change_shares"]), x["fund_code"]))
        return changes
