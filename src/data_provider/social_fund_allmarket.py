#!/usr/bin/env python3
"""东财十大流通股东全市场查询（按社保组合号反向查询）。

与 social_fund_live.py 的分工：
  - social_fund_live  ：已知股票 -> 查它的十大流通股东（逐股，实时链路）
  - 本模块            ：已知组合号 -> 查它持有的全部股票（全市场汇总用）

两者共用同一份口径（QUARTER_ENDS 季末过滤、_classify 变动分类），
避免「逐股查询」与「全市场汇总」给出不一致的变动语义。
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

API_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT_NAME = "RPT_F10_EH_FREEHOLDERS"
COLUMNS = ("SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,END_DATE,HOLDER_CODE,"
           "HOLDER_NAME,HOLD_NUM,HOLD_NUM_CHANGE,HOLDER_MARKET_CAP,HOLDER_RANK,"
           "FREE_HOLDNUM_RATIO")
PAGE_SIZE = 500
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

# 东财命中 0 行时返回 success=false / code=9201 / message="返回数据为空"。
# 这是正常空结果（已停用组合在目标季度必然为空），不是故障。
EMPTY_RESULT_CODES = {9201}

# 社保组合号段：700101xx（一零一~一一九）、700104xx（四零一~四一九）。
# 用代码号段而非中文数字推算，避免「一一零」被逐位映射成「一一〇」。
FUND_CODE_PREFIXES = ("700101", "700104")
FUND_CODE_RANGE = range(1, 20)


def request(params: Dict[str, Any], timeout: float, retries: int = 3) -> Dict[str, Any]:
    """请求东财接口；`result` 为 null 表示命中 0 行，属正常返回。"""
    url = "%s?%s" % (API_URL, urllib.parse.urlencode(params))
    last: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept": "application/json",
                "Referer": "https://data.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if payload.get("code") in EMPTY_RESULT_CODES:
                return {"success": True, "result": None, "empty": True}
            if payload.get("success") is False and payload.get("code") not in (0, None):
                raise RuntimeError("eastmoney: %s" % (payload.get("message") or "unknown"))
            return payload
        except Exception as exc:  # noqa: BLE001 - 网络重试需要兜住所有异常
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败: %s" % last)


def probe_fund_code(code: str, timeout: float = 20.0) -> Tuple[str, int]:
    """按 HOLDER_CODE 探测组合，返回 (组合名, 记录数)；0 表示该号段未使用。"""
    payload = request({
        "reportName": REPORT_NAME, "columns": "HOLDER_CODE,HOLDER_NAME",
        "pageNumber": 1, "pageSize": 1, "sortColumns": "END_DATE", "sortTypes": -1,
        "source": "WEB", "client": "WEB",
        "filter": '(HOLDER_CODE="%s")' % code,
    }, timeout)
    result = payload.get("result") or {}
    rows = result.get("data") or []
    name = (rows[0].get("HOLDER_NAME") if rows else "") or ""
    return name, int(result.get("count") or 0)


def discover_funds(timeout: float = 20.0,
                   sleep_s: float = 0.2) -> List[Tuple[str, str]]:
    """枚举实际存在的社保组合，返回 [(holder_code, holder_name)]。"""
    found: List[Tuple[str, str]] = []
    for prefix in FUND_CODE_PREFIXES:
        for suffix in FUND_CODE_RANGE:
            code = "%s%02d" % (prefix, suffix)
            try:
                name, count = probe_fund_code(code, timeout)
            except Exception as exc:  # noqa: BLE001
                print("  [warn] 探测失败 %s: %s" % (code, str(exc)[:80]))
                continue
            if count:
                found.append((code, name))
                print("  %s %s: %d 行" % (code, name, count))
            time.sleep(sleep_s)
    return found


def fetch_fund_rows(holder_code: str, start_date: str, end_date: str,
                    timeout: float = 30.0,
                    sleep_s: float = 0.2) -> List[Dict[str, Any]]:
    """拉取单个组合在 [start_date, end_date] 内的季末持仓行（分页，不截断）。

    已停用组合（如四一零组合，最后披露 2012 年）在目标区间内无记录，
    接口返回空，此时返回空列表而不是抛错。
    """
    rows: List[Dict[str, Any]] = []
    page = 1
    while True:
        payload = request({
            "reportName": REPORT_NAME, "columns": COLUMNS, "pageNumber": page,
            "pageSize": PAGE_SIZE, "sortColumns": "END_DATE,SECURITY_CODE",
            "sortTypes": "-1,1", "source": "WEB", "client": "WEB",
            "filter": '(HOLDER_CODE="%s")(END_DATE>=\'%s\')(END_DATE<=\'%s\')' % (
                holder_code, start_date, end_date),
        }, timeout)
        result = payload.get("result") or {}
        data = result.get("data") or []
        rows.extend(data)
        if page >= int(result.get("pages") or 1) or not data:
            break
        page += 1
        time.sleep(sleep_s)
    return rows
