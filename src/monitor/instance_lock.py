#!/usr/bin/env python3
"""真实监测运行的单实例锁（跨进程 fcntl 锁）。

收盘 cron 与 heartbeat 可能同时触发真实 JEV 运行，两个进程各跑
24 问会把额度和 429 风险翻倍。真实运行只允许一路；mock 运行不消耗
额度，也不和真实报告抢文件，因此不经过这里。
"""
import fcntl
import os

_SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTANCE_LOCK = os.path.expanduser(os.environ.get(
    "MONITOR_INSTANCE_LOCK",
    os.path.join(_SRC, "..", "scratch", "monitor_instance.lock")))


def acquire():
    """非阻塞拿单实例锁；返回 fd 表示拿到，None 表示已有运行在跑。"""
    path = INSTANCE_LOCK
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def release(fd) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
