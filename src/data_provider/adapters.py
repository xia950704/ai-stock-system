"""现有数据源的适配器（P3-2 基础设施）。

不修改 data_loader / jev_adapter / search.client 的内部实现，
仅包装它们以满足 DataSource 契约。

新增：SocialSecurityFundDataSource - 社保基金持仓数据源（Eastmoney API 归一化后数据）
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, fields
from typing import Any, Dict, List, Optional

from .base import DataSource, DataSourceRegistry, SourceHealth

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC_ROOT = os.path.dirname(_HERE)
_PROJECT_ROOT = os.path.dirname(_SRC_ROOT)
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)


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
        valid_fields = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in d.items() if k in valid_fields}
        # 旧数据缺 prev_shares / change_type_qoq 时给默认值
        filtered.setdefault("prev_shares", 0)
        filtered.setdefault("change_type_qoq", filtered.get("change_type", "unchanged"))
        return cls(**filtered)

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


class LocalFileDataSource(DataSource):
    @property
    def name(self) -> str:
        return "local_files"

    @property
    def is_available(self) -> bool:
        data_root = os.path.expanduser(os.environ.get("DATA_ROOT", "~/harness"))
        return os.path.isfile(os.path.join(data_root, "anchor_status.json"))

    def provider_config(self) -> Dict[str, Any]:
        data_root = os.path.expanduser(os.environ.get("DATA_ROOT", "~/harness"))
        stock_daily = os.path.expanduser(os.environ.get("STOCK_DAILY_DIR", "~/harness/stock_daily"))
        return {
            "data_root": data_root,
            "stock_daily_dir": stock_daily,
            "anchor_exists": os.path.isfile(os.path.join(data_root, "anchor_status.json")),
            "ranking_exists": os.path.isfile(os.path.join(stock_daily, "stock_ranking.json")),
            "portfolio_exists": os.path.isfile(os.path.join(stock_daily, "stock_portfolio_enriched.json")),
        }

    def health_check(self) -> SourceHealth:
        config = self.provider_config()
        missing = [k for k, v in config.items() if k.endswith("_exists") and not v]
        if missing:
            return SourceHealth(name=self.name, available=False,
                detail=f"缺失数据文件: {[m.replace('_exists', '') for m in missing]}",
                config=config, error_code="missing_files")
        return SourceHealth(name=self.name, available=True,
            detail="锚价/排名/持仓文件均存在", config=config)


class JevDataSource(DataSource):
    @property
    def name(self) -> str:
        return "jev"

    @property
    def is_available(self) -> bool:
        from engine import jev_adapter
        return jev_adapter._resolve_key() is not None

    def provider_config(self) -> Dict[str, Any]:
        from engine import jev_adapter
        cfg = jev_adapter.provider_config()
        cfg.pop("key_source", None)
        return cfg

    def health_check(self) -> SourceHealth:
        from engine import jev_adapter
        cfg = self.provider_config()
        if jev_adapter._resolve_key() is None:
            return SourceHealth(name=self.name, available=False,
                detail="未解析到 JEV API key", config=cfg, error_code="no_key")
        return SourceHealth(name=self.name, available=True,
            detail=f"transport={cfg.get('transport')}, model={cfg.get('model')}", config=cfg)


class SearchDataSource(DataSource):
    @property
    def name(self) -> str:
        return "search"

    @property
    def is_available(self) -> bool:
        from search import client
        return bool(client.API_KEY) and client.httpx is not None

    def provider_config(self) -> Dict[str, Any]:
        from search import client
        return {"base_url": client.BASE_URL, "timeout_s": client.TIMEOUT_S,
                "max_retries": client.MAX_RETRIES, "httpx_available": client.httpx is not None}

    def health_check(self) -> SourceHealth:
        from search import client
        cfg = self.provider_config()
        if not cfg["httpx_available"]:
            return SourceHealth(name=self.name, available=False,
                detail="httpx 库不可用", config=cfg, error_code="no_httpx")
        if not client.API_KEY:
            return SourceHealth(name=self.name, available=False,
                detail="SEARCH_API_KEY 未配置", config=cfg, error_code="no_key")
        return SourceHealth(name=self.name, available=True,
            detail=f"base_url={cfg['base_url']}", config=cfg)


class SocialSecurityFundDataSource(DataSource):
    """社保基金持仓数据源适配器（Eastmoney API -> 归一化 JSON）。"""

    def __init__(self, data_dir: Optional[str] = None):
        if data_dir:
            self._data_dir = data_dir
        else:
            env_dir = os.environ.get("SOCIAL_FUND_DATA_DIR")
            if env_dir:
                self._data_dir = os.path.expanduser(env_dir)
            else:
                project_scratch = os.path.join(_PROJECT_ROOT, "scratch", "social_fund", "data")
                if os.path.isdir(project_scratch):
                    self._data_dir = project_scratch
                else:
                    self._data_dir = os.path.expanduser("~/harness/social_fund")

    @property
    def name(self) -> str:
        return "social_security_fund"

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
        # manifest 非必需，只检查核心数据文件
        required = ["latest_exists", "q3_exists", "q2_exists"]
        missing = [k for k in required if not config.get(k)]
        if missing:
            return SourceHealth(name=self.name, available=False,
                detail=f"缺失核心数据文件: {[m.replace('_exists', '') for m in missing]}",
                config=config, error_code="missing_files")
        try:
            with open(os.path.join(self._data_dir, "holdings_latest.json"), encoding="utf-8") as f:
                latest = json.load(f)
            funds = set(h["fund_code"] for h in latest)
            stocks = set(h["stock_code"] for h in latest)
            total_mv = sum(h["market_value"] for h in latest)
            return SourceHealth(name=self.name, available=True,
                detail=f"{len(funds)} 只基金，{len(stocks)} 只股票，{len(latest)} 条持仓，总市值 {total_mv/1e8:.2f} 亿",
                config=config)
        except Exception as e:
            return SourceHealth(name=self.name, available=False,
                detail=f"读取数据失败: {e}", config=config, error_code="read_error")

    def _load_quarter(self, quarter: str) -> List[SocialFundHolding]:
        fname = "holdings_latest.json" if quarter == "latest" else f"holdings_{quarter}.json"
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
        holdings = self._load_quarter(quarter)
        by_fund: Dict[str, List[SocialFundHolding]] = {}
        for h in holdings:
            by_fund.setdefault(h.fund_code, []).append(h)
        summary = []
        for fund_code, hs in by_fund.items():
            total_mv = sum(h.market_value for h in hs)
            summary.append({
                "fund_code": fund_code, "fund_name": hs[0].fund_name if hs else "",
                "holdings_count": len(hs), "total_market_value": total_mv,
                "unique_stocks": len(set(h.stock_code for h in hs)),
            })
        summary.sort(key=lambda x: -x["total_market_value"])
        return summary

    def fetch_stock_holders(self, stock_code: str, quarter: str = "latest") -> List[Dict[str, Any]]:
        holdings = self._load_quarter(quarter)
        hs = [h for h in holdings if h.stock_code == stock_code]
        hs.sort(key=lambda x: -x.market_value)
        return [h.to_dict() for h in hs]

    def get_stock_signal(self, stock_code: str, quarter: str = "latest") -> Dict[str, Any]:
        """全市场社保持仓口径下，单只股票的持仓信号（JEV state 用）。

        返回结构：{held, funds_count, total_shares, total_mv_yi,
                   latest_change, quarter}
        latest_change 取该股票多组合里最强的 QoQ 信号（new > increase > decrease > unchanged）。
        数据源不可用 / 该票无持仓 -> held=False 其余 0/none，不静默报错。
        """
        sig_rank = {"new": 3, "increase": 2, "decrease": 1, "unchanged": 0, "exit": -1}
        try:
            hs = self.fetch_stock_holders(stock_code, quarter)
        except Exception:
            return {"held": False, "funds_count": 0, "total_shares": 0,
                    "total_mv_yi": 0.0, "latest_change": "none", "quarter": quarter}
        if not hs:
            return {"held": False, "funds_count": 0, "total_shares": 0,
                    "total_mv_yi": 0.0, "latest_change": "none", "quarter": quarter}
        qoq = [h.get("change_type_qoq") or h.get("change_type", "unchanged") for h in hs]
        latest_change = max(qoq, key=lambda x: sig_rank.get(x, 0))
        total_shares = sum(int(h.get("shares", 0)) for h in hs)
        total_mv = sum(float(h.get("market_value", 0)) for h in hs)
        funds_count = len(set(h.get("fund_code", "") for h in hs))
        return {
            "held": True,
            "funds_count": funds_count,
            "total_shares": total_shares,
            "total_mv_yi": round(total_mv / 1e8, 2),
            "latest_change": latest_change,
            "quarter": hs[0].get("quarter", quarter),
        }

    def fetch_changes(self, from_quarter: str = "2026Q2", to_quarter: str = "2026Q3") -> List[Dict[str, Any]]:
        prev = {f"{h.fund_code}|{h.stock_code}": h for h in self._load_quarter(from_quarter)}
        curr = {f"{h.fund_code}|{h.stock_code}": h for h in self._load_quarter(to_quarter)}
        changes = []
        for key in set(prev.keys()) | set(curr.keys()):
            p, c = prev.get(key), curr.get(key)
            if p and c:
                chg = c.shares - p.shares
                ctype = "increase" if chg > 0 else ("decrease" if chg < 0 else "unchanged")
                changes.append({"fund_code": c.fund_code, "stock_code": c.stock_code,
                    "stock_name": c.stock_name, "prev_shares": p.shares, "curr_shares": c.shares,
                    "change_shares": chg, "change_type": ctype,
                    "prev_market_value": p.market_value, "curr_market_value": c.market_value})
            elif c and not p:
                changes.append({"fund_code": c.fund_code, "stock_code": c.stock_code,
                    "stock_name": c.stock_name, "prev_shares": 0, "curr_shares": c.shares,
                    "change_shares": c.shares, "change_type": "new",
                    "prev_market_value": 0, "curr_market_value": c.market_value})
            elif p and not c:
                changes.append({"fund_code": p.fund_code, "stock_code": p.stock_code,
                    "stock_name": p.stock_name, "prev_shares": p.shares, "curr_shares": 0,
                    "change_shares": -p.shares, "change_type": "exit",
                    "prev_market_value": p.market_value, "curr_market_value": 0})
        changes.sort(key=lambda x: (-abs(x["change_shares"]), x["fund_code"]))
        return changes


def build_default_registry() -> DataSourceRegistry:
    registry = DataSourceRegistry()
    registry.register(LocalFileDataSource())
    registry.register(JevDataSource())
    registry.register(SearchDataSource())
    registry.register(SocialSecurityFundDataSource())
    return registry


def get_source(name: str) -> Optional[DataSource]:
    return build_default_registry().get(name)


def list_sources() -> List[str]:
    return build_default_registry().names()
