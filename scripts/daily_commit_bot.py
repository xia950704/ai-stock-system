#!/usr/bin/env python3
"""Daily commit bot for ai-stock-system.

Keeps the repository alive by:
1. Running the daily_judge engine as a mock probe (no API quota)
2. Running the daily positions snapshot script
3. Running the monitor in mock mode into reports/monitor_shadow/
4. Committing any new report as a daily shadow run
5. Committing a fix-style message if the engine fails

Usage:
    python3 scripts/daily_commit_bot.py            # run and commit if changed
    python3 scripts/daily_commit_bot.py --dry-run  # print what would happen
    python3 scripts/daily_commit_bot.py --install-cron  # add crontab entry

Design:
  - Engine probe and monitor run use --mock-jev/--mock-search: this bot only
    keeps the repository alive and proves the pipeline assembles. Real decision
    calls belong to the post-close heartbeat run (real JEV, RPM 5 serial).
  - The cron entry runs at 16:10, after the 15:40 heartbeat has finished
    writing reports/monitor/. Running at 15:40 would race the real monitor and
    let `git add reports/` capture half-written JSON.
  - Only stages reports/ (and this script's own changes if it changes).
  - Never stages user-modified files under src/ or p*-audit/.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone, timedelta

TZ = timezone(timedelta(hours=8))
ROOT = os.environ.get("AI_STOCK_SYSTEM_ROOT") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)
ENGINE = os.path.join(ROOT, "src", "engine", "daily_judge.py")
MONITOR = os.path.join(ROOT, "src", "monitor", "run.py")
SNAPSHOT = os.path.join(ROOT, "scripts", "daily_positions_snapshot.py")
SHADOW_MONITOR_DIR = os.path.join(ROOT, "reports", "monitor_shadow")

CRONTAB_MARKER = "# ── AI股票系统 daily commit bot ──"

def _build_cron_line(root: str) -> str:
    """构建 crontab 条目，路径使用指定 root（支持 AI_STOCK_SYSTEM_ROOT）。"""
    return (
        "10 16 * * 1-5 cd {root} && "
        "/usr/bin/python3 {root}/scripts/daily_commit_bot.py "
        ">> {root}/scratch/daily_commit_bot.log 2>&1"
    ).format(root=root)


def run(cmd: list[str], cwd: str = ROOT, check: bool = True) -> subprocess.CompletedProcess:
    """Run a subprocess with UTF-8 text capture."""
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run(["git", *args], check=check)


def has_git_repo() -> bool:
    return os.path.isdir(os.path.join(ROOT, ".git"))


def run_engine(today: str, dry_run: bool) -> tuple[bool, str]:
    """Run the engine probe in mock mode; returns (success, log).

    Real JEV calls here would spend the daily quota on a repository-keeping
    job and would make "Engine FAILED" mean "model was busy". The real
    judgment run is the post-close monitor / heartbeat.
    """
    if dry_run:
        return True, "[dry-run] would run engine probe (mock jev / mock search)"
    cmd = [
        sys.executable,
        ENGINE,
        "--date", today,
        "--mock-jev",
        "--mock-search",
        "--json",
        "--force",
    ]
    proc = run(cmd, check=False)
    log = proc.stdout + proc.stderr
    success = proc.returncode == 0
    return success, log


def run_positions_snapshot(dry_run: bool) -> str:
    """Run the daily positions snapshot script."""
    if dry_run:
        return "[dry-run] would run positions snapshot"
    proc = subprocess.run(
        [sys.executable, SNAPSHOT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return (proc.stdout + proc.stderr).strip()


def run_monitor(today: str, dry_run: bool) -> str:
    """生成 reports/monitor/YYYY-MM-DD.md。

    用 --mock-jev 跑通行情/新闻/社保/渲染全链路，写入 reports/monitor_shadow/，
    不额外消耗 AMD 额度、也不覆盖真实的 reports/monitor/ 报告。
    真实 JEV 判断由收盘后的 heartbeat 自动化负责。
    """
    if dry_run:
        return "[dry-run] would run monitor (mock jev)"
    sys.path.insert(0, os.path.join(ROOT, "src"))
    from monitor.session_guard import session_status

    status = session_status()
    if status["phase"] != "post_close":
        return "SKIP: %s（%s）" % (status["phase"], status["note"])
    proc = subprocess.run(
        [sys.executable, MONITOR, "--date", today, "--mock-jev", "--force"],
        cwd=ROOT, capture_output=True, text=True, check=False,
        env={**os.environ, "MONITOR_REPORTS_DIR": SHADOW_MONITOR_DIR},
    )
    if proc.returncode != 0:
        return "FAILED: %s" % (proc.stdout + proc.stderr)[-400:]
    return "OK"


def has_report_changes() -> bool:
    """Whether reports/ has uncommitted changes."""
    if not has_git_repo():
        return False
    out = run(["git", "status", "--porcelain", "--", "reports/"], check=False)
    return bool(out.stdout.strip())


def real_monitor_running() -> bool:
    """真实监测是否仍在运行（持有 instance_lock）。

    16:10 已避开 15:40 的 heartbeat，但模型慢时真实监测可能拖到更晚。
    此时 git add reports/ 会抓到写了一半的报告，因此宁可跳过当天提交。
    """
    sys.path.insert(0, os.path.join(ROOT, "src"))
    from monitor import instance_lock

    fd = instance_lock.acquire()
    if fd is None:
        return True
    instance_lock.release(fd)
    return False


def stage_and_commit(message: str, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] would commit: {message}")
        return
    git("add", "--", "reports/")
    git("commit", "-m", message, check=False)


def install_cron() -> int:
    """Add a daily crontab entry for this bot, idempotently."""
    cron_line = _build_cron_line(ROOT)
    proc = run(["crontab", "-l"], check=False)
    current = proc.stdout if proc.returncode == 0 else ""

    lines = current.rstrip("\n").splitlines()
    stale = [l for l in lines if "daily_commit_bot.py" in l and l != cron_line]
    if cron_line in lines:
        print("Crontab entry already exists.")
        return 0
    if stale:
        # 旧条目（13:00 午休档）会生成盘中快照报告，安装时一并替换掉。
        # 新条目排在 16:10，避开 15:40 的 heartbeat 真实监测。
        lines = [l for l in lines if l not in stale]
        print("Replacing stale cron line(s): %d" % len(stale))
    lines = [l for l in lines if l.strip() != CRONTAB_MARKER]
    lines.append(CRONTAB_MARKER)
    lines.append(cron_line)
    new_cron = "\n".join(lines) + "\n"
    proc = subprocess.run(["crontab"], input=new_cron, text=True, capture_output=True)
    if proc.returncode != 0:
        print(f"Failed to install crontab: {proc.stderr}", file=sys.stderr)
        return 1
    print("Installed crontab entry for daily commit bot.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print actions without running git")
    parser.add_argument("--install-cron", action="store_true", help="install daily crontab entry")
    args = parser.parse_args()

    if args.install_cron:
        return install_cron()

    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")

    if not has_git_repo():
        print("Not a git repository; skipping daily commit bot.", file=sys.stderr)
        return 1

    print(f"=== daily_commit_bot {today} ===")
    success, log = run_engine(today, args.dry_run)

    snap_result = run_positions_snapshot(args.dry_run)
    print(f"  持仓快照: {snap_result}")

    monitor_result = run_monitor(today, args.dry_run)
    print(f"  每日监测: {monitor_result}")

    if success:
        print("Engine OK")
        if not has_report_changes():
            print("No report changes; skipping commit.")
            return 0
        if real_monitor_running():
            print("真实监测仍在运行，跳过本次提交（避免提交写了一半的报告）。")
            return 0
        stage_and_commit(f"chore: daily shadow run {today}", args.dry_run)
    else:
        print("Engine FAILED")
        print(log[-2000:])
        stage_and_commit(f"fix: daily engine health check failed on {today}", args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
