#!/usr/bin/env python3
"""全市场社保持仓观察（十大流通股东口径，本地季度快照）。

与 social_fund_view.py 的区别：
  - social_fund_view 只渲染监控池 8 只，用于逐股段落
  - 本模块覆盖全部社保持仓股，回答「除开医药，社保还买了什么」

口径：本地快照由 src/scripts/fetch/fetch_social_allmarket.py 生成，按组合号
枚举全部有效组合、按季度分页拉全。旧版快照（每只基金只抓第 1 页 500 行）
仍是已知残缺的下限口径，因此渲染时必须区分这两种来源，不能混为一谈。
"""
from __future__ import annotations

import json
import os
from datetime import date
from typing import Any, Dict, List, Optional

from data_provider.env import load_env

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))

# 独立调用本模块（例如手工渲染）时也必须读到 .env，否则会静默回落到
# ~/harness/social_fund 的旧快照，报告口径与实际数据不一致。
load_env(["SOCIAL_FUND_DATA_DIR"], os.path.join(_PROJECT_ROOT, ".env"))

DEFAULT_DATA_DIR = os.environ.get("SOCIAL_FUND_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), "harness", "social_fund")

CHANGE_CN = {"new": "新进", "increase": "增持", "decrease": "减持",
             "unchanged": "不变", "exit": "跌出前十"}
_RANK = {"new": 5, "increase": 4, "decrease": 3, "unchanged": 2, "exit": 1, "none": 0}

# 全量抓取器写入的 source 标记；命中则按「组合枚举 + 分页拉全」口径描述，
# 否则按旧的首页快照下限口径描述，避免把残缺数据说成全量。
FULL_SOURCE = "eastmoney_rpt_f10_allmarket"
COVERAGE_NOTE_FULL = "按社保组合号枚举有效组合、按季度分页拉全"
COVERAGE_NOTE_SNAPSHOT = "本地快照每只基金仅抓第 1 页，为已知残缺下限口径"


def _load(data_dir: str, quarter: str) -> Optional[List[Dict[str, Any]]]:
    path = os.path.join(data_dir, "holdings_%s.json" % quarter)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _coverage_note(rows: List[Dict[str, Any]]) -> str:
    """按数据来源选口径说明；混入旧快照行时回落到下限口径。"""
    if rows and all(r.get("source") == FULL_SOURCE for r in rows):
        return COVERAGE_NOTE_FULL
    return COVERAGE_NOTE_SNAPSHOT


def _quarter_end(quarter: str) -> Optional[date]:
    """2026Q3 -> date(2026, 9, 30)。"""
    try:
        year, label = int(quarter[:4]), quarter[4:]
        month_day = {"Q1": (3, 31), "Q2": (6, 30),
                     "Q3": (9, 30), "Q4": (12, 31)}[label]
    except (ValueError, KeyError, IndexError):
        return None
    return date(year, *month_day)


def staleness_days(latest: str, today: Optional[date] = None) -> Optional[int]:
    """距最新报告期季末的天数；用于提示快照是否需要刷新。"""
    end = _quarter_end(latest or "")
    if end is None:
        return None
    return ((today or date.today()) - end).days


def _quarters(data_dir: str) -> List[str]:
    """按时间倒序列出可用季度。"""
    if not os.path.isdir(data_dir):
        return []
    names = [n for n in os.listdir(data_dir)
             if n.startswith("holdings_") and n.endswith(".json")]
    out = []
    for n in names:
        q = n[len("holdings_"):-len(".json")]
        if q == "latest" or len(q) != 6 or q[4] != "Q":
            continue
        try:
            int(q[:4]), int(q[5:])
        except ValueError:
            continue
        out.append(q)
    return sorted(set(out), reverse=True)


def _aggregate(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """按股票聚合多个社保组合的持仓。"""
    agg: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = r.get("stock_code") or ""
        if not code:
            continue
        cur = agg.setdefault(code, {
            "code": code, "name": r.get("stock_name") or "",
            "funds": set(), "market_value": 0.0, "shares": 0,
            "changes": [],
        })
        cur["funds"].add(r.get("fund_code") or "")
        cur["market_value"] += float(r.get("market_value") or 0)
        cur["shares"] += int(r.get("shares") or 0)
        cur["changes"].append(
            r.get("change_type_qoq") or r.get("change_type") or "unchanged")
    for v in agg.values():
        kinds = v.pop("changes")
        v["funds_count"] = len(v["funds"])
        v.pop("funds")
        v["signal"] = max(kinds, key=lambda k: _RANK.get(k, 0)) if kinds else "none"
        v["market_value_yi"] = round(v["market_value"] / 1e8, 2)
        v.pop("market_value")
    return agg


def build_market_social(data_dir: Optional[str] = None,
                        pool_codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """汇总全市场社保持仓与环比变动。"""
    data_dir = os.path.expanduser(data_dir or DEFAULT_DATA_DIR)
    quarters = _quarters(data_dir)
    if not quarters:
        return {"status": "unavailable", "reason": "无季度数据文件",
                "data_dir": data_dir, "quarters": []}

    latest = quarters[0]
    prev = quarters[1] if len(quarters) > 1 else None
    curr_rows = _load(data_dir, latest)
    if curr_rows is None:
        return {"status": "unavailable", "reason": "读取 %s 失败" % latest,
                "data_dir": data_dir, "quarters": quarters}
    curr = _aggregate(curr_rows)
    prev_agg = _aggregate(_load(data_dir, prev) or []) if prev else {}

    exited = []
    for code, p in prev_agg.items():
        if code not in curr:
            exited.append({"code": code, "name": p["name"],
                           "market_value_yi": p["market_value_yi"],
                           "funds_count": p["funds_count"]})
    exited.sort(key=lambda x: -x["market_value_yi"])

    groups: Dict[str, List[Dict[str, Any]]] = {"new": [], "increase": [],
                                               "decrease": [], "unchanged": []}
    for v in curr.values():
        groups.setdefault(v["signal"], []).append(v)
    for k in groups:
        groups[k].sort(key=lambda x: -x["market_value_yi"])

    pool = set(pool_codes or [])
    overlap = sorted([v for v in curr.values() if v["code"] in pool],
                     key=lambda x: -x["market_value_yi"])

    coverage_note = _coverage_note(curr_rows)
    full = coverage_note == COVERAGE_NOTE_FULL
    age = staleness_days(latest)
    return {
        "status": "ok",
        "data_dir": data_dir,
        "quarters": quarters[:4],
        "latest": latest,
        "prev": prev,
        "total_stocks": len(curr),
        "total_rows": len(curr_rows),
        "total_funds": len({r.get("fund_code") for r in curr_rows}),
        "total_mv_yi": round(sum(v["market_value_yi"] for v in curr.values()), 2),
        "groups": groups,
        "exited": exited,
        "overlap": overlap,
        "coverage": "full_combination_enum" if full else "stale_snapshot",
        "coverage_note": coverage_note,
        "staleness_days": age,
    }


def _fmt_top(items: List[Dict[str, Any]], n: int = 10) -> List[str]:
    out = []
    for v in items[:n]:
        out.append("| %s | %s | %d | %.2f |" % (
            v["name"], v["code"], v["funds_count"], v["market_value_yi"]))
    return out


def render_market_social(lines: List[str], data: Dict[str, Any]) -> None:
    """渲染全市场社保动向段。"""
    lines.append("## C. 全市场社保动向")
    lines.append("")
    if data.get("status") != "ok":
        lines.append("- 数据不可用：%s（目录 %s）" % (
            data.get("reason", "unknown"), data.get("data_dir", "")))
        lines.append("")
        return

    full = data.get("coverage") == "full_combination_enum"
    caveat = ("**这是下限口径，不等于社保全部持仓。**" if not full
              else "**仍只覆盖前十大流通股东，不等于社保全部持仓。**")
    lines.append("> 口径：%s。覆盖 %d 只股票 / %d 个社保组合，合计市值 %.2f 亿元。%s" % (
        data.get("coverage_note", ""), data.get("total_stocks", 0),
        data.get("total_funds", 0), data.get("total_mv_yi", 0), caveat))
    lines.append("> 报告期：%s；对比期：%s。以下为事实层，不含推断。" % (
        data.get("latest"), data.get("prev") or "无"))
    age = data.get("staleness_days")
    if isinstance(age, int) and age > 120:
        lines.append("> **快照已 %d 天未更新**（最新报告期 %s），"
                     "请跑 src/scripts/fetch/fetch_social_allmarket.py 刷新。" % (
                         age, data.get("latest")))
    lines.append("")
    if not full:
        lines.append("> 数据来源为旧版首页快照（每只基金只抓第 1 页），"
                     "覆盖率不完整；跑 src/scripts/fetch/fetch_social_allmarket.py "
                     "可刷新为全量组合口径。")
        lines.append("")

    overlap = data.get("overlap") or []
    if overlap:
        lines.append("### C1. 与监控池交叉")
        lines.append("")
        lines.append("| 名称 | 代码 | 组合数 | 市值(亿) | 信号 |")
        lines.append("|---|---|---|---|---|")
        for v in overlap:
            lines.append("| %s | %s | %d | %.2f | %s |" % (
                v["name"], v["code"], v["funds_count"], v["market_value_yi"],
                CHANGE_CN.get(v["signal"], v["signal"])))
        lines.append("")

    titles = [("new", "C2. 新进（按市值 Top10）"),
              ("increase", "C3. 增持（按市值 Top10）"),
              ("decrease", "C4. 减持（按市值 Top10）")]
    for key, title in titles:
        items = (data.get("groups") or {}).get(key) or []
        lines.append("### %s" % title)
        lines.append("")
        if not items:
            lines.append("- 本期无")
        else:
            lines.append("| 名称 | 代码 | 组合数 | 市值(亿) |")
            lines.append("|---|---|---|---|")
            lines.extend(_fmt_top(items, 10))
            if len(items) > 10:
                lines.append("")
                lines.append("（共 %d 只，仅列市值前 10）" % len(items))
        lines.append("")

    exited = data.get("exited") or []
    lines.append("### C5. 跌出前十（上期持有、本期不在名单）")
    lines.append("")
    if not exited:
        lines.append("- 本期无")
    else:
        lines.append("| 名称 | 代码 | 上期组合数 | 上期市值(亿) |")
        lines.append("|---|---|---|---|")
        for v in exited[:10]:
            lines.append("| %s | %s | %d | %.2f |" % (
                v["name"], v["code"], v["funds_count"], v["market_value_yi"]))
        if len(exited) > 10:
            lines.append("")
            lines.append("（共 %d 只，仅列市值前 10）" % len(exited))
        lines.append("")
    lines.append("- 跌出前十不等于清仓，仅代表不在前十大流通股东名单内。")
    lines.append("")
