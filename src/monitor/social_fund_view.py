#!/usr/bin/env python3
"""监测报告里的社保基金块渲染（汇总列 + 逐股段落）。

从 report_writer.py 拆出，保持单文件 <300 行；渲染口径与
social_fund_signal.social_fund_text 共用同一套状态语义。
"""
from typing import Any, Dict, List

CHANGE_LABELS = {"new": "新进", "increase": "增持", "decrease": "减持",
                 "unchanged": "持有不变", "exit": "跌出前十",
                 "none": "无", "not_applicable": "不适用"}


def short_social(sf: Dict[str, Any]) -> str:
    """汇总表里的社保列（一行可读，含覆盖口径）。"""
    status = sf.get("status", "ok")
    if status == "not_applicable":
        return "不适用(ETF)"
    if status == "unavailable":
        return "不可用"
    if sf.get("held"):
        txt = "%d 家 / %s" % (sf.get("funds_count", 0),
                             CHANGE_LABELS.get(sf.get("latest_change"),
                                              sf.get("latest_change", "")))
        if sf.get("coverage") == "stale_snapshot":
            txt += "（快照）"
        return txt
    if sf.get("exit_period"):
        return "本期跌出前十（%s）" % sf.get("exit_period")
    if sf.get("coverage") == "stale_snapshot":
        return "快照无记录"
    return "未进前十"


def render_social(lines: List[str], sf: Dict[str, Any]) -> None:
    """逐股社保段落：事实 + 口径限制 + 推断边界。"""
    from monitor.social_fund_signal import social_fund_text

    lines.append("**社保基金观察（东财十大流通股东口径）：**")
    lines.append("")
    lines.append("- 结论：%s" % social_fund_text(sf))
    if sf.get("held"):
        lines.append("- 报告期：%s；组合数：%s；合计持股：%s 股；环比变动：%s 股" % (
            sf.get("quarter") or "N/A", sf.get("funds_count", 0),
            "{:,}".format(int(sf.get("total_shares", 0))),
            "{:+,}".format(int(sf.get("change_shares", 0)))))
        for h in (sf.get("holders") or [])[:5]:
            lines.append("  - %s：%s 股（%s）" % (
                h.get("fund_name", ""), "{:,}".format(int(h.get("shares", 0))),
                CHANGE_LABELS.get(h.get("change_type"), h.get("change_type", ""))))
        history = sf.get("history") or []
        if len(history) > 1:
            lines.append("- 近几期：%s" % "；".join(
                "%s %d 家/%s 股" % (p.get("period"), p.get("funds_count", 0),
                                   "{:,}".format(int(p.get("total_shares", 0))))
                for p in history[:4]))
    lines.append("- 口径限制：仅覆盖十大流通股东；**不在名单 ≠ 未持有**。")
    if sf.get("coverage") == "stale_snapshot":
        lines.append("- 数据来源：本地快照（已知残缺），仅作降级参考。")
    lines.append("")
