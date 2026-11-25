"""现有数据源的适配器（P3-2 基础设施）。

不修改 data_loader / jev_adapter / search.client 的内部实现，
仅包装它们以满足 DataSource 契约。

社保基金相关实现已拆分：
  - social_fund_live.py     ：实时十大流通股东（主源）
  - social_fund_snapshot.py ：本地归一化快照（降级兜底）
本文件只保留门面 SocialFundDataSource 与注册入口。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional

from .base import DataSource, DataSourceRegistry, SourceHealth
from .env import load_env
from .social_fund_live import SocialFundLiveDataSource, is_etf
from .social_fund_snapshot import SocialFundHolding, SocialSecurityFundDataSource

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC_ROOT = os.path.dirname(_HERE)
_PROJECT_ROOT = os.path.dirname(_SRC_ROOT)
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)

load_env(["SOCIAL_FUND_DATA_DIR"], os.path.join(_PROJECT_ROOT, ".env"))

__all__ = [
    "SocialFundHolding",
    "SocialSecurityFundDataSource",
    "SocialFundLiveDataSource",
    "SocialFundDataSource",
    "build_default_registry",
    "get_source",
    "list_sources",
]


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


class SocialFundDataSource(DataSource):
    """社保信号门面：实时十大流通股东优先，失败回退本地快照并显式标注降级。"""

    def __init__(self, live: Optional[SocialFundLiveDataSource] = None,
                 snapshot: Optional[SocialSecurityFundDataSource] = None):
        self._live = live or SocialFundLiveDataSource()
        self._snapshot = snapshot or SocialSecurityFundDataSource()
        self._live_failed = False
        self._failure_reason = ""

    @property
    def name(self) -> str:
        return "social_security_fund"

    @property
    def is_available(self) -> bool:
        return not self._live_failed or self._snapshot.is_available

    def provider_config(self) -> Dict[str, Any]:
        return {"mode": "live_first",
                "live": self._live.provider_config(),
                "snapshot_dir": self._snapshot.provider_config().get("data_dir"),
                "live_failed": self._live_failed,
                "live_failure_reason": self._failure_reason}

    def health_check(self) -> SourceHealth:
        health = self._live.health_check()
        if health.available:
            return SourceHealth(name=self.name, available=True,
                                detail="实时十大流通股东可用：%s" % health.detail,
                                config=self.provider_config())
        fallback = self._snapshot.health_check()
        return SourceHealth(
            name=self.name, available=fallback.available,
            detail="实时源不可用（%s）；回退本地快照：%s" % (health.detail, fallback.detail),
            config=self.provider_config(),
            error_code="live_down_snapshot_fallback" if fallback.available else "all_sources_down",
        )

    def get_stock_signal(self, stock_code: str) -> Dict[str, Any]:
        if is_etf(stock_code):
            return {"status": "not_applicable", "coverage": "not_applicable",
                    "source": "eastmoney_free_holders", "held": False,
                    "funds_count": 0, "total_shares": 0, "total_mv_yi": 0.0,
                    "change_shares": 0, "latest_change": "not_applicable",
                    "quarter": "", "as_of": "", "exit_period": None,
                    "holders": [], "history": [],
                    "note": "ETF 不适用十大流通股东口径（%s）" % stock_code}
        if not self._live_failed:
            live = self._live.get_stock_signal(stock_code)
            if live.get("status") != "unavailable":
                return live
            # 首次失败后本进程内不再打实时接口，避免 8 只标的重复超时
            self._live_failed = True
            self._failure_reason = live.get("error", "")
        return self._snapshot.get_stock_signal(stock_code)

    def fetch_stock_holders(self, stock_code: str, quarter: str = "latest") -> List[Dict[str, Any]]:
        return self._snapshot.fetch_stock_holders(stock_code, quarter)

    def fetch_holdings(self, quarter: str = "latest", fund_code: Optional[str] = None,
                       stock_code: Optional[str] = None) -> List[Dict[str, Any]]:
        return self._snapshot.fetch_holdings(quarter, fund_code, stock_code)

    def fetch_fund_summary(self, quarter: str = "latest") -> List[Dict[str, Any]]:
        return self._snapshot.fetch_fund_summary(quarter)

    def fetch_changes(self, from_quarter: str = "2026Q2",
                      to_quarter: str = "2026Q3") -> List[Dict[str, Any]]:
        return self._snapshot.fetch_changes(from_quarter, to_quarter)


def build_default_registry() -> DataSourceRegistry:
    registry = DataSourceRegistry()
    registry.register(LocalFileDataSource())
    registry.register(JevDataSource())
    registry.register(SearchDataSource())
    registry.register(SocialFundDataSource())
    registry.register(SocialSecurityFundDataSource())
    registry.register(SocialFundLiveDataSource())
    return registry


def get_source(name: str) -> Optional[DataSource]:
    return build_default_registry().get(name)


def list_sources() -> List[str]:
    return build_default_registry().names()
