#!/usr/bin/env python3
"""每日监测 CLI 入口。

流程：
  1. 抓价格与锚价偏离（fetch_realtime + anchor_status）
  2. 抓每只股票 2-3 条新闻（Search API）
  3. 构造 state，调用 JEV decision（jev_adapter.jev_yes_no）
  4. 生成 reports/monitor/YYYY-MM-DD.md

用法：
    python3 src/monitor/run.py                  # 真实运行
    python3 src/monitor/run.py --dry-run        # 只跑数据采集，不写报告
    python3 src/monitor/run.py --mock-jev       # JEV 用 mock
    python3 src/monitor/run.py --no-search      # 跳过新闻抓取
    python3 src/monitor/run.py --date 2026-10-22

不执行任何交易，只输出判断。
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from monitor import (data_collect, decide, instance_lock, jev_questions, market,
                     market_social, report_writer, runtime_audit, session_guard)
from stock_codes import ALL_POOL

TZ = timezone(timedelta(hours=8))


def _now():
    return datetime.now(TZ)


def _print_step(n, total, title):
    print("[%d/%d] %s..." % (n, total, title))


def _dev_text(q):
    dev = q.get("deviation")
    if dev is None:
        return "N/A"
    return "%+.2f%%" % dev


def run(dry_run=False, mock_jev=False, no_search=False, report_date=None,
        update_anchor=True, session=None):
    """执行完整监测流程，返回结果字典。"""
    now = _now()
    report_date = report_date or now.strftime("%Y-%m-%d")
    session = session or session_guard.session_status()
    total = 5

    _print_step(1, total, "抓取价格与锚价偏离")
    quotes = data_collect.collect_quotes(include_anchor_update=update_anchor)
    quotes = [q for q in quotes if q.get("code") != "ALL"]
    for q in quotes:
        print("  %s %s: %s (dev %s, %s)" % (
            q.get("code"), q.get("name"), q.get("price"),
            _dev_text(q), q.get("status")))

    _print_step(2, total, "构造大盘环境")
    mkt = market.build_market_context(quotes)
    print("  %s" % mkt.get("summary"))

    _print_step(3, total, "抓取新闻（Search API）")
    news_map = {}
    if no_search:
        for s in ALL_POOL:
            news_map[s.code] = {"code": s.code, "available": False,
                                 "status": "skipped", "items": [], "query": ""}
    else:
        for s in ALL_POOL:
            n = data_collect.fetch_news(s, limit=3)
            news_map[s.code] = n
            print("  %s %s: %d 条 (%s)" % (
                s.code, s.name, len(n.get("items", [])), n.get("status")))

    _jev_model = jev_questions.JEV_MODEL or jev_questions.jev_adapter.DEFAULT_MODEL
    _print_step(4, total, "JEV 决策（请求 %s，串行 %.0f RPM）" % (
        _jev_model, jev_questions.JEV_RPM))
    print("  每只 3 问 × %d 只 = %d 次调用，按 %.1fs 间隔约需 %.0f 分钟" % (
        len(ALL_POOL), len(ALL_POOL) * 3, jev_questions.JEV_INTER_CALL_DELAY_S,
        len(ALL_POOL) * 3 * jev_questions.JEV_INTER_CALL_DELAY_S / 60.0))
    runtime_audit.start_run()
    _jev_started = time.monotonic()
    stocks = []
    for s in ALL_POOL:
        q = next((x for x in quotes if x.get("code") == s.code), None)
        if q is None:
            q = {"code": s.code, "name": s.name, "price": None, "anchor": None,
                 "deviation": None, "status": "未抓到行情", "has_anchor": False}
        n = news_map.get(s.code, {"items": [], "status": "skipped"})
        d = decide.judge_stock(q, n, mkt, use_mock=mock_jev)
        sf = d.get("social_fund") or {}
        print("  社保 %s %s: %s（%s）" % (
            s.code, s.name,
            (sf.get("funds_count") and "%s 家 / %s" % (sf.get("funds_count"),
                                                       sf.get("latest_change")))
            or sf.get("status") or "unknown",
            sf.get("as_of") or sf.get("coverage") or ""))
        stocks.append(d)
        entry = d["jev"]["entry"]
        print("  %s %s: %s (entry=%s)" % (
            s.code, s.name, d["action"],
            entry.get("answer") or entry.get("error_code")))

    _jev_runtime = runtime_audit.summarize_runtime(
        stocks, _jev_model, jev_questions.JEV_RPM,
        jev_questions.JEV_INTER_CALL_DELAY_S, time.monotonic() - _jev_started)
    _rpm_txt = ("%.2f RPM" % _jev_runtime["effective_rpm"]
                if _jev_runtime["effective_rpm"] is not None
                else "mock 不计 RPM")
    if (_jev_runtime["effective_rpm"] is not None
            and _jev_runtime["effective_rpm"] > _jev_runtime["configured_rpm"] * 1.2):
        # 实测明显超过配置，说明闸门没生效或有并行进程共用同一额度。
        print("  [warn] 实测 %s 高于配置 %.0f RPM，检查限速闸门与并行进程"
              % (_rpm_txt, _jev_runtime["configured_rpm"]))
    print("  实际调用 %d 次 / 重试 %d / 429 %d / %.1fs（实际 %s）；"
          "供应商回显模型：%s" % (
              _jev_runtime["calls"], _jev_runtime["retries"],
              _jev_runtime["rate_limited"], _jev_runtime["window_s"], _rpm_txt,
              ", ".join(_jev_runtime["served_models"]) or "未回显"))

    print("[4b/5] 汇总全市场社保动向...")
    try:
        ms = market_social.build_market_social(
            pool_codes=[s.code for s in ALL_POOL])
        print("  覆盖 %s 只股票 / %s 个组合，报告期 %s" % (
            ms.get("total_stocks", "N/A"), ms.get("total_funds", "N/A"),
            ms.get("latest", "N/A")))
    except Exception as e:
        ms = {"status": "unavailable", "reason": str(e)[:120]}
        print("  [warn] 全市场社保汇总失败：%s" % str(e)[:120])

    _print_step(5, total, "生成监测报告")
    ts = next((q.get("timestamp") for q in quotes if q.get("timestamp")), None)
    result = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "report_date": report_date,
        "quote_timestamp": ts,
        "mock_jev": bool(mock_jev),
        "no_search": bool(no_search),
        "session_phase": session.get("phase"),
        "session_note": session.get("note"),
        "jev_model": _jev_model,
        "jev_rpm": jev_questions.JEV_RPM,
        "jev_runtime": _jev_runtime,
        "market": mkt,
        "market_social": ms,
        "stocks": stocks,
    }
    if dry_run:
        print("  [dry-run] 不写文件")
        return result

    content = report_writer.render(result)
    path = report_writer.save(content, report_date)
    print("  报告已保存：%s" % path)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="A股医药池 + ETF 每日监测")
    parser.add_argument("--date", help="报告日期 YYYY-MM-DD（默认今天）")
    parser.add_argument("--dry-run", action="store_true", help="只跑采集，不写报告")
    parser.add_argument("--mock-jev", action="store_true", help="JEV 用 mock")
    parser.add_argument("--no-search", action="store_true", help="跳过新闻抓取")
    parser.add_argument("--no-anchor-update", action="store_true",
                        help="不更新 anchor_status.json 的 current/prev_close")
    parser.add_argument("--json", help="结果 JSON 路径（默认与 md 并排）")
    parser.add_argument("--force", action="store_true",
                        help="交易时段内也强制运行（默认跳过）")
    parser.add_argument("--install-cron", action="store_true",
                        help="安装每日收盘后 crontab 条目")
    parser.add_argument("--yes", action="store_true",
                        help="配合 --install-cron 真正写入 crontab（默认仅预览）")
    args = parser.parse_args()

    print("=" * 60)
    print("A股医药持仓池 + ETF 每日监测")
    print("=" * 60)

    _warn_if_social_fund_unavailable()

    if args.install_cron:
        return install_cron(confirm=args.yes)

    status = session_guard.session_status()
    print("时段：%s（%s）" % (status["phase"], status["note"]))
    if status["in_trading_session"] and not args.force:
        print("处于连续竞价时段，按约定跳过监测（用 --force 可强制运行）。")
        return 0
    if status["phase"] == "lunch_break" and not args.force:
        print("处于午休时段，行情为上午收盘快照；按约定跳过监测"
              "（用 --force 可强制运行）。")
        return 0

    lock_fd = None
    if not args.mock_jev:
        lock_fd = instance_lock.acquire()
        if lock_fd is None:
            print("已有一路真实监测在运行（单实例锁 %s），本次跳过。"
                  % instance_lock.INSTANCE_LOCK)
            return 0
    try:
        result = run(
            dry_run=args.dry_run,
            mock_jev=args.mock_jev,
            no_search=args.no_search,
            report_date=args.date,
            update_anchor=not args.no_anchor_update,
            session=status,
        )
    finally:
        instance_lock.release(lock_fd)

    if not args.dry_run:
        # 默认与 md 并排落一份 JSON，便于重渲染报告时不重复消耗 JEV 额度。
        json_path = args.json or os.path.join(
            report_writer.REPORTS_DIR,
            "%s.json" % result.get("report_date"))
        os.makedirs(os.path.dirname(json_path), exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, default=str)
        print("JSON 已保存：%s" % json_path)

    print("=" * 60)
    print("完成（不执行任何交易）")
    return 0


def _warn_if_social_fund_unavailable() -> None:
    """社保数据源状态提示（不阻塞运行，不消耗 JEV 额度）。"""
    try:
        from data_provider import get_source
        src = get_source("social_security_fund")
        if src is None:
            print("[warn] 社保数据源未注册（adapters.py 可能未更新）")
            return
        cfg = src.provider_config() if hasattr(src, "provider_config") else {}
        print("[info] 社保数据源：实时十大流通股东优先；失败回退本地快照（%s）"
              % cfg.get("snapshot_dir", "N/A"))
    except Exception as e:
        print("[warn] 社保持仓数据源检查异常: %s" % e)


CRON_MARKER = "# ── AI股票系统 daily monitor ──"
CRON_LINE = ("30 15 * * 1-5 cd /Users/xiashuang/AI-股票系统 && "
             "/usr/bin/python3 /Users/xiashuang/AI-股票系统/src/monitor/run.py "
             ">> /Users/xiashuang/AI-股票系统/scratch/daily_monitor.log 2>&1")


def install_cron(confirm: bool = False) -> int:
    """安装每日 15:30（交易日）收盘后 crontab 条目，幂等。

    注意：Codex heartbeat 自动化（automation a）已在收盘后执行同一流程。
    两者并跑会重复消耗 AMD JEV 额度并覆盖同一份报告，
    因此需要显式加 --yes 才真正写入 crontab。
    """
    import subprocess

    proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    current = proc.stdout if proc.returncode == 0 else ""
    if CRON_MARKER in current and CRON_LINE in current:
        print("Crontab 条目已存在。")
        return 0
    if not confirm:
        print("将安装 crontab（每交易日 15:30）：")
        print("  " + CRON_LINE)
        print("注意：Codex heartbeat 自动化已在收盘后执行同一流程，并跑会重复消耗 "
              "AMD JEV 额度。确认需要系统级兜底时再加 --yes。")
        return 0

    lines = current.rstrip("\n").splitlines()
    if CRON_MARKER not in lines:
        lines.append(CRON_MARKER)
    lines.append(CRON_LINE)
    new_cron = "\n".join(lines) + "\n"
    proc = subprocess.run(["crontab"], input=new_cron, text=True, capture_output=True)
    if proc.returncode != 0:
        print("安装 crontab 失败：%s" % proc.stderr, file=sys.stderr)
        return 1
    print("已安装 crontab：每交易日 15:30 运行监测")
    return 0


if __name__ == "__main__":
    sys.exit(main())
