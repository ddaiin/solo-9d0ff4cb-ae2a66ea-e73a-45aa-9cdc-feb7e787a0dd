"""本地复跑 scripts/browser_acceptance.py：起真实服务，按页面请求停/启，注入重启期间的变化。

不依赖 Docker；Docker 环境里把 BASE 指向容器并自行重启容器即可。
    python3 scripts/acceptance_runner.py
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(ROOT, "data", "acceptance.db")
BASE = "http://127.0.0.1:8765"
STOP_FLAG = os.path.join(HERE, "stop.flag")
START_FLAG = os.path.join(HERE, "start.flag")


def start_server():
    env = dict(os.environ, PRINTROOM_DB=DB, PRINTROOM_HOST="127.0.0.1",
               PRINTROOM_PORT="8765")
    proc = subprocess.Popen(
        [sys.executable, "-m", "printroom"], cwd=ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=0.5)
            return proc
        except Exception:
            time.sleep(0.1)
    raise SystemExit("服务未能启动")


def main() -> int:
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    for path in (DB, DB + "-wal", DB + "-shm", STOP_FLAG, START_FLAG):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    proc = start_server()
    print("服务已启动 pid", proc.pid, flush=True)
    env = dict(os.environ, BASE=BASE, RESTART_CMD="1")
    test = subprocess.Popen([sys.executable, os.path.join(HERE, "browser_acceptance.py")],
                            cwd=ROOT, env=env)

    while test.poll() is None:
        if os.path.exists(STOP_FLAG):
            print("停止服务…", flush=True)
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
            while not os.path.exists(START_FLAG):
                time.sleep(0.1)
            proc = start_server()
            print("服务已重启 pid", proc.pid, flush=True)
            os.remove(STOP_FLAG)
            os.remove(START_FLAG)
        time.sleep(0.1)

    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
    return test.returncode


if __name__ == "__main__":
    raise SystemExit(main())
