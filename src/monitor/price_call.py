#!/usr/bin/env python3
"""一句话结论 + 参考单价（报告 B0 段）。

职责：
  - 把「动作建议 + 锚价 + 现价」压成一行可执行结论
  - 给出参考单价区间（建仓 / 加仓 / 减仓 / 退出）

价格口径（重要）：
  - 参考价以**现价**为基准，因为现价才是可成交价；
    锚价只作为估值背景，不直接生成带区间。
  - 建仓/加仓带 = 现价 -3% ~ +3%（分两批的执行区间）
  - 减仓/退出带 = 现价 -3% ~ +3%
  - 当现价显著低于锚价（偏离 < -15%）时，额外提示「锚价可能已偏高，
    需人工复核」，避免拿过期锚价指导买入。

全部为推断，不构成投资建议，不含持仓与成本。
"""
from typing import Any, Dict, Optional, Tuple

BAND_PCT = 0.03
STALE_ANCHOR_PCT = -15.0


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _fmt(p: Optional[float]) -> str:
    return "%.2f" % p if p is not None else "N/A"


def _spot_band(price: Optional[float]) -> Optional[Tuple[float, float]]:
    """以现价为中心的 ±3% 执行带。"""
    if price is None:
        return None
    return (price * (1 - BAND_PCT), price * (1 + BAND_PCT))


def _band_text(band: Optional[Tuple[float, float]]) -> str:
    if band is None:
        return "N/A（无现价）"
    return "%s ~ %s 元" % (_fmt(band[0]), _fmt(band[1]))


def reference_prices(quote: Dict[str, Any]) -> Dict[str, Any]:
    """给出执行参考价（以现价为基准）。"""
    anchor = _num(quote.get("anchor"))
    price = _num(quote.get("price"))
    return {
        "anchor": anchor,
        "price": price,
        "band": _spot_band(price),
        "anchor_stale": (
            anchor is not None and price is not None
            and (price - anchor) / anchor * 100 < STALE_ANCHOR_PCT
        ),
    }


BASIS_LABELS = {
    "jev_entry": "JEV 建仓",
    "jev_add": "JEV 加仓",
    "jev_reduce": "JEV 减仓",
    "jev_exit": "JEV 退出",
    "price_band": "价格分档",
    "no_anchor": "无锚价",
    "jev_unavailable": "JEV 不可用",
}


def _basis_text(row: Dict[str, Any]) -> str:
    """动作的真实触发依据；缺失时明确写 unknown，不默认成 JEV。"""
    basis = row.get("action_basis") or row.get("basis")
    if not basis:
        return "未知触发"
    return BASIS_LABELS.get(basis, basis)


def _verdict_core(row: Dict[str, Any]) -> Tuple[str, str, str]:
    """返回 (结论短语, 参考单价文本, 触发依据)。"""
    q = row.get("quote") or {}
    action = row.get("action") or ""
    basis = _basis_text(row)
    ref = reference_prices(q)
    price = ref["price"]
    band = ref["band"]
    dev = q.get("deviation")
    stale = ref["anchor_stale"]

    note = ""
    if stale:
        note = "；锚价 %.2f 明显高于现价，仅作参考，需人工复核" % ref["anchor"]

    if action == "CONSIDER_ENTRY":
        return ("适合建仓（分两批，现价附近）",
                "参考单价 %s%s" % (_band_text(band), note), basis)
    if action == "CONSIDER_ADD":
        return ("适合加仓（已有仓位）",
                "参考单价 %s%s" % (_band_text(band), note), basis)
    if action == "CONSIDER_REDUCE":
        return ("适合减仓", "参考单价 %s%s" % (_band_text(band), note), basis)
    if action == "CONSIDER_EXIT":
        return ("适合退出", "参考单价 %s%s" % (_band_text(band), note), basis)

    if dev is None:
        return ("暂不动作（无锚价，无法估值）", "N/A", basis)
    if dev < -5:
        return ("暂不建仓：价位低但 JEV 未确认",
                "确认后参考单价 %s%s" % (_band_text(band), note), basis)
    if dev < 0:
        return ("等待：略低于锚价，JEV 未给方向",
                "若转 yes 参考单价 %s%s" % (_band_text(band), note), basis)
    if dev > 10:
        return ("偏高，倾向减仓", "减仓参考单价 %s%s" % (_band_text(band), note), basis)
    return ("持有观望", "加仓参考单价 %s%s" % (_band_text(band), note), basis)


def _social_of(row: Dict[str, Any]) -> Dict[str, Any]:
    """社保字段兼容两种结构：监测结果在顶层，引擎结果嵌在 state 里。"""
    return (row.get("social_fund")
            or (row.get("state") or {}).get("social_fund")
            or {})


def render_social_changes(lines, rows) -> None:
    """社保动向：只列本期有变化或需注意的标的，无变化时明说。"""
    from monitor.social_fund_view import CHANGE_LABELS, short_social

    notable = []
    quiet = []
    etf = []
    for r in rows:
        sf = _social_of(r)
        status = sf.get("status")
        if status == "not_applicable":
            etf.append(r.get("name"))
            continue
        if status == "unavailable":
            notable.append("%s（%s）：数据不可用，不能据此推断未持有"
                           % (r.get("name"), r.get("code")))
            continue
        if sf.get("held"):
            change = sf.get("latest_change")
            label = CHANGE_LABELS.get(change, change or "")
            text = "%s（%s）：%d 家组合合计 %s 股，本期%s（%s）" % (
                r.get("name"), r.get("code"), int(sf.get("funds_count") or 0),
                "{:,}".format(int(sf.get("total_shares") or 0)), label,
                sf.get("as_of") or sf.get("quarter") or "N/A")
            if sf.get("coverage") == "stale_snapshot":
                text += "，来源为本地快照"
            notable.append(text)
        elif sf.get("exit_period"):
            notable.append("%s（%s）：本期跌出前十（上期 %s），不等于清仓"
                           % (r.get("name"), r.get("code"), sf.get("exit_period")))
        else:
            quiet.append("%s（%s）" % (r.get("name"), r.get("code")))

    lines.append("## B1. 社保基金动向")
    lines.append("")
    lines.append("> 口径：东方财富十大流通股东，最新报告期；**不在前十 ≠ 未持有**，"
                 "且披露滞后一个季度。以下为事实层，不含推断。")
    lines.append("")
    if notable:
        for t in notable:
            lines.append("- %s" % t)
    else:
        lines.append("- 本期监控池内无社保持仓变动记录")
    if quiet:
        lines.append("- 本期未进前十（不代表未持有）：%s" % "、".join(quiet))
    if etf:
        lines.append("- ETF 不适用十大流通股东口径：%s" % "、".join(etf))
    lines.append("")


def render_price_calls(lines, rows) -> None:
    """渲染「直接结论与参考单价」表。"""
    lines.append("## B0. 直接结论与参考单价")
    lines.append("")
    lines.append("> 参考单价以**现价 ±3%** 推算，便于分批执行；锚价仅作估值背景。"
                 "全部为**推断**，不是实盘指令，不构成投资建议。")
    lines.append("")
    from monitor.social_fund_view import short_social

    lines.append("| 标的 | 现价 | 社保（最新期） | 结论 | 参考单价 | 依据 |")
    lines.append("|---|---|---|---|---|---|")
    for r in rows:
        q = r.get("quote") or {}
        try:
            head, ref_txt, basis = _verdict_core(r)
        except Exception:
            head, ref_txt, basis = ("结论生成失败", "N/A", "internal_error")
        lines.append("| %s（%s） | %s | %s | %s | %s | %s |" % (
            r.get("name"), r.get("code"), _fmt(_num(q.get("price"))),
            short_social(_social_of(r)), head, ref_txt, basis))
    lines.append("")
