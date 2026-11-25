"""最小 .env 读取（不依赖第三方库，不打印值）。"""
from __future__ import annotations

import os


def load_env(keys, env_path: str) -> None:
    """把 env_path 中 keys 指定的变量补进 os.environ（已存在的值不覆盖）。"""
    if not env_path or not os.path.isfile(env_path):
        return
    wanted = set(keys)
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key in wanted and not os.environ.get(key):
                    os.environ[key] = val.strip().strip('"').strip("'")
    except OSError:
        pass
