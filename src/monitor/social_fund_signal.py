#!/usr/bin/env python3
"""社保信号 -> 事实句（供 JEV 问句使用）。

与 social_fund_view.py（报告渲染）分开：这里是给决策模型看的事实，
必须区分「未进前十」「ETF 不适用」「数据不可用」「快照降级」四种口径。
"""
from typing import Any, Dict, Optional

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
