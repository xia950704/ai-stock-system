#!/usr/bin/env python3
"""JEV 调用的限速闸门与速率配置。

默认按最紧的一路配：RPM 5 -> 串行 12s/次。换成 AMD Clef/d3 想提速时
只改 MONITOR_JEV_RPM=18，不改代码。测试与调用方通过 jev_questions
再导出这些名字，导入路径保持兼容。

闸门是**跨进程**共享的：状态落在 scratch/jev_rate_gate.json，用 fcntl
文件锁串行化读写。收盘 cron 与 heartbeat 同时跑时共用同一份 5 RPM
预算，否则两个进程各按 5 RPM 发，合起来就是 10 RPM，必然吃 429。
共用一份预算是刻意保守：若上游限额其实按模型分开，最多只是慢一点。

实现要点：
  - 落盘用 time.time() 而不是 time.monotonic()，跨进程/跨重启都可比较；
  - 用 O_RDWR 打开同一个 inode 后原地 truncate+写，不用 os.replace，
    避免换 inode 后另一个进程锁到新文件、绕过互斥。
"""
import fcntl
import json
import os
import threading
import time

from data_provider.env import load_env

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
load_env(
    ("JEV_MAX_RETRIES", "JEV_BACKOFF_BASE_S", "MONITOR_JEV_RPM",
     "MONITOR_JEV_MODEL", "JEV_INTER_CALL_DELAY_S", "JEV_BUCKET_RATE",
     "JEV_RATE_GATE_PATH"),
    os.path.join(_REPO_ROOT, ".env"),
)

MAX_RETRIES = int(os.environ.get("JEV_MAX_RETRIES", "5"))
BACKOFF_BASE_S = float(os.environ.get("JEV_BACKOFF_BASE_S", "4.0"))

# 限速只有一个旋钮：每分钟请求数。默认按最紧的一路（HMS jev-1.13-free
# 的 RPM 5）配，串行发 12s 一次，宁可慢也不吃整窗 429。
RPM = float(os.environ.get("MONITOR_JEV_RPM", "5"))

_MIN_INTERVAL_S = 60.0 / max(RPM, 1e-6)
INTERVAL_S = float(os.environ.get("JEV_INTER_CALL_DELAY_S", str(_MIN_INTERVAL_S)))

_BUCKET_RATE = float(os.environ.get("JEV_BUCKET_RATE", str(RPM / 60.0)))
GATE_PATH = os.path.expanduser(os.environ.get(
    "JEV_RATE_GATE_PATH", os.path.join(_REPO_ROOT, "scratch", "jev_rate_gate.json")))

# 进程内锁只保护本进程线程；跨进程靠 fcntl.flock 锁 GATE_PATH。
_BUCKET_LOCK = threading.Lock()


def _read_next_allowed(f) -> float:
    """从已加锁的 fd 读下次可发时刻；内容损坏时按 0 处理（fail-open）。"""
    f.seek(0)
    raw = f.read()
    if not raw.strip():
        return 0.0
    try:
        return float(json.loads(raw).get("next_allowed") or 0.0)
    except (ValueError, TypeError, AttributeError):
        return 0.0


def _write_next_allowed(f, value: float) -> None:
    """在同一个 fd 上原地覆盖，保持 inode 不变，锁才有效。"""
    payload = json.dumps({"next_allowed": value, "pid": os.getpid(),
                          "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    f.seek(0)
    f.truncate()
    f.write(payload)
    f.flush()
    os.fsync(f.fileno())


def _try_acquire(interval: float) -> float:
    """跨进程取一个 token；拿到返回 0，没拿到返回还需等待的秒数。"""
    parent = os.path.dirname(GATE_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(GATE_PATH, os.O_RDWR | os.O_CREAT, 0o644)
    with os.fdopen(fd, "r+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            now = time.time()
            next_allowed = _read_next_allowed(f)
            # 时钟回拨或脏状态可能留下很远的未来时刻；超过两个间隔就视为
            # 失效，按空闸门重来，免得整条链路被一个坏文件卡死一小时。
            if next_allowed - now > interval * 2:
                next_allowed = 0.0
            if now >= next_allowed:
                _write_next_allowed(f, now + interval)
                return 0.0
            return next_allowed - now
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _acquire_token(timeout_s: float = 60.0) -> bool:
    """跨进程 + 线程安全的调用间隔闸门。

    间隔取 max(1/rate, INTERVAL_S)；两者都由 MONITOR_JEV_RPM 推导，
    显式传入 JEV_INTER_CALL_DELAY_S 时以它为下限。默认 RPM=5 -> 12s/次。
    """
    interval = max(1.0 / max(_BUCKET_RATE, 1e-6), INTERVAL_S)
    deadline = time.monotonic() + timeout_s
    with _BUCKET_LOCK:
        while True:
            wait = _try_acquire(interval)
            if wait <= 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(wait, 0.5))
