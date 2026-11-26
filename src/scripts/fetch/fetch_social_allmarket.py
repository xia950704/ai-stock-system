#!/usr/bin/env python3
"""全市场社保基金持仓抓取（东财十大流通股东，按组合反向查询）。

为什么需要它：
  旧快照每只基金只抓了第 1 页 500 行，丢弃 40-59% 数据，
  且只覆盖 10 个组合（漏掉一一零/四一零/四一三/四一八等），
  据此得出的「未持有」会误判。

本脚本按组合号枚举全部组合，只抓目标季度的季末行，输出与
monitor.market_social.build_market_social 兼容的季度文件。
变动口径（新进/增持/减持/不变）直接复用 data_provider.social_fund_live，
保证与实时逐股查询的结果语义一致。

用法：
    python3 src/scripts/fetch/fetch_social_allmarket.py              # 最近 2 个已结束季度
    python3 src/scripts/fetch/fetch_social_allmarket.py --quarters 2026Q3,2026Q2
    python3 src/scripts/fetch/fetch_social_allmarket.py --dry-run    # 只探测组合数

输出：$SOCIAL_FUND_DATA_DIR/holdings_<quarter>.json + holdings_latest.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.dirname(os.path.dirname(_HERE))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from data_provider.env import load_env  # noqa: E402
from data_provider import social_fund_allmarket as allmarket  # noqa: E402
from data_provider.social_fund_live import _classify, _delta_shares  # noqa: E402

load_env(["SOCIAL_FUND_DATA_DIR"], os.path.join(os.path.dirname(_SRC), ".env"))

DEFAULT_DATA_DIR = os.environ.get("SOCIAL_FUND_DATA_DIR") or os.path.expanduser(
    "~/harness/social_fund")

QUARTER_ENDS = {3: (3, 31), 6: (6, 30), 9: (9, 30), 12: (12, 31)}
_Q_LABEL = {3: "Q1", 6: "Q2", 9: "Q3", 12: "Q4"}


def _quarter_end_dates(quarters: List[str]) -> Dict[str, str]:
    """2026Q3 -> {'2026Q3': '2026-09-30'}。"""
    out = {}
    for q in quarters:
        year, label = q[:4], q[4:]
        month = {"Q1": 3, "Q2": 6, "Q3": 9, "Q4": 12}.get(label)
        if not month or not year.isdigit():
            raise ValueError("非法季度: %s" % q)
        out[q] = "%s-%02d-%02d" % ((year,) + QUARTER_ENDS[month])
    return out


def normalize(rows: List[Dict[str, Any]], quarter: str,
              end_date: str) -> List[Dict[str, Any]]:
    """东财原始行 -> market_social 兼容结构，只保留该季度的季末行。"""
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        if str(row.get("END_DATE") or "")[:10] != end_date:
            continue
        secucode = str(row.get("SECUCODE") or "")
        num, _, market = secucode.partition(".")
        if not num or market.upper() not in ("SH", "SZ", "BJ"):
            continue
        code = market.lower() + num
        holder = str(row.get("HOLDER_CODE") or row.get("HOLDER_NAME") or "")
        key = (holder, code)
        if key in seen:  # 同一组合同一股票同季只保留一条
            continue
        seen.add(key)
        hold_num = int(float(row.get("HOLD_NUM") or 0))
        change_raw = row.get("HOLD_NUM_CHANGE")
        change_type = _classify(change_raw, hold_num)
        out.append({
            "fund_code": holder,
            "fund_name": row.get("HOLDER_NAME") or "",
            "stock_code": code,
            "stock_name": row.get("SECURITY_NAME_ABBR") or "",
            "quarter": quarter,
            "market_value": float(row.get("HOLDER_MARKET_CAP") or 0),
            "pct_of_nav": 0.0,
            "pct_of_float": float(row.get("FREE_HOLDNUM_RATIO") or 0),
            "shares": hold_num,
            "change_type": change_type,
            "change_shares": _delta_shares(change_raw, hold_num),
            "prev_shares": 0,
            "change_type_qoq": change_type,
            "source": "eastmoney_rpt_f10_allmarket",
            "raw_row": {
                "SECUCODE": secucode,
                "HOLD_NUM": row.get("HOLD_NUM"),
                "HOLD_NUM_CHANGE": change_raw,
                "HOLDER_RANK": row.get("HOLDER_RANK"),
                "END_DATE": row.get("END_DATE"),
            },
        })
    return out


def completed_quarters(n: int = 2, today: Optional[datetime.date] = None) -> List[str]:
    """最近 n 个「已结束」季度（披露滞后，不保证接口已有数据）。"""
    today = today or datetime.date.today()
    candidates: List[str] = []
    for year in (today.year, today.year - 1):
        for month in (12, 9, 6, 3):
            end = datetime.date(year, *QUARTER_ENDS[month])
            if end <= today:
                candidates.append("%d%s" % (year, _Q_LABEL[month]))
    return candidates[:n]


def main() -> int:
    ap = argparse.ArgumentParser(description="全市场社保基金持仓抓取")
    ap.add_argument("--quarters", help="逗号分隔，如 2026Q3,2026Q2；默认最近 2 个已结束季度")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--dry-run", action="store_true", help="只探测组合，不写文件")
    args = ap.parse_args()

    data_dir = os.path.expanduser(args.data_dir)
    quarters = ([q.strip().upper() for q in args.quarters.split(",") if q.strip()]
                if args.quarters else completed_quarters(2))
    date_map = _quarter_end_dates(quarters)
    print("数据目录：%s" % data_dir)
    print("目标季度：%s" % ", ".join("%s(%s)" % (q, date_map[q]) for q in quarters))

    print("[1/3] 探测社保组合...")
    funds = allmarket.discover_funds(args.timeout)
    print("  实际存在 %d 个组合" % len(funds))
    if not funds:
        print("未发现任何组合，终止")
        return 1
    if args.dry_run:
        print("[dry-run] 不写文件")
        return 0

    print("[2/3] 按季度拉取各组合持仓...")
    all_rows: List[Dict[str, Any]] = []
    failed: List[str] = []
    empty: List[str] = []
    for i, (code, name) in enumerate(funds, 1):
        try:
            dates = sorted(date_map.values())
            rows = allmarket.fetch_fund_rows(code, dates[0], dates[-1], args.timeout)
            all_rows.extend(rows)
            if rows:
                print("  [%d/%d] %s %s: %d 行" % (
                    i, len(funds), code, name, len(rows)))
            else:
                empty.append(code)
                print("  [%d/%d] %s %s: 目标季度无记录（疑似已停用组合）" % (
                    i, len(funds), code, name))
        except Exception as exc:  # noqa: BLE001
            failed.append(code)
            print("  [%d/%d] %s %s 失败: %s" % (
                i, len(funds), code, name, str(exc)[:100]))

    print("[3/3] 归一化并写文件...")
    os.makedirs(data_dir, exist_ok=True)
    written: List[Tuple[str, str, int, int]] = []
    for quarter in quarters:
        norm = normalize(all_rows, quarter, date_map[quarter])
        if not norm:
            print("  %s: 无数据，跳过" % quarter)
            continue
        path = os.path.join(data_dir, "holdings_%s.json" % quarter)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(norm, f, ensure_ascii=False, indent=1)
        stocks = len({r["stock_code"] for r in norm})
        funds_n = len({r["fund_code"] for r in norm})
        print("  %s: %d 行 / %d 只股票 / %d 个组合 -> %s" % (
            quarter, len(norm), stocks, funds_n, path))
        written.append((quarter, path, len(norm), stocks))

    if written:
        newest = sorted(written, key=lambda x: x[0])[-1]
        latest_path = os.path.join(data_dir, "holdings_latest.json")
        with open(newest[1], encoding="utf-8") as f:
            payload = f.read()
        with open(latest_path, "w", encoding="utf-8") as f:
            f.write(payload)
        print("  最新季 %s 已写入 %s" % (newest[0], latest_path))

        manifest = os.path.join(data_dir, "manifest.csv")
        header = "quarter,funds,holding_rows,stocks,failed_funds,fetched_at\n"
        for quarter, _path, rows_n, stocks_n in written:
            line = "%s,%d,%d,%d,%s,%s\n" % (
                quarter, len(funds), rows_n, stocks_n, len(failed),
                time.strftime("%Y-%m-%dT%H:%M:%S"))
            with open(manifest, "a", encoding="utf-8") as f:
                if not os.path.isfile(manifest) or os.path.getsize(manifest) == 0:
                    f.write(header)
                f.write(line)
        if empty:
            print("  [info] %d 个组合在目标季度无记录（不参与汇总）: %s" % (
                len(empty), ", ".join(empty)))
        if failed:
            print("  [warn] %d 个组合抓取失败: %s" % (len(failed), ", ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
