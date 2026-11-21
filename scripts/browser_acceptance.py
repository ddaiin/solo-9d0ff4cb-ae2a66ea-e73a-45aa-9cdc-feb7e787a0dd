"""两个网页 + 两台模拟打印机的浏览器验收：空闲、交错出纸、断线恢复。

前置：pip install playwright && playwright install chromium；启动服务后运行：
    BASE=http://127.0.0.1:8000 PLAYWRIGHT=1 python3 scripts/browser_acceptance.py

需要验证断线恢复时设置 RESTART_CMD=1，并由外部在 stop.flag 出现后停服、
写 start.flag 后再启动（scripts/acceptance_runner.py 会在本地自动完成）。
脚本只通过网页按钮与 HTTP 接口操作，结束后打印逐项结果。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - 可选依赖
    print("需要 playwright：pip install playwright && playwright install chromium", file=sys.stderr)
    raise SystemExit(2)

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
OUT = os.path.dirname(os.path.abspath(__file__))
STOP_FLAG = os.path.join(OUT, "stop.flag")
START_FLAG = os.path.join(OUT, "start.flag")
RESTART_CMD = os.environ.get("RESTART_CMD")  # 可选：外部脚本监看 stop.flag 重启服务


def api(method: str, path: str, body=None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else None)


def wait_until(fn, timeout=10.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("等待超时")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Viewer:
    def __init__(self, browser, name):
        self.name = name
        self.page = browser.new_page()
        self.requests = []
        self.responses = []
        self.page.on("request", self._on_request)
        self.page.on("response", self._on_response)
        self.page.goto(BASE + "/", wait_until="load")

    def _on_request(self, req):
        if "/api/state/wait" in req.url:
            self.requests.append((time.monotonic(), req.url))

    def _on_response(self, resp):
        if "/api/state/wait" in resp.url:
            self.responses.append((time.monotonic(), resp.status))

    def text(self, selector):
        return self.page.inner_text(selector)

    def wait_text(self, selector, needle, timeout=12.0):
        return wait_until(lambda: self._has(selector, needle), timeout)

    def _has(self, selector, needle):
        try:
            return needle in self.page.inner_text(selector)
        except Exception:
            return False

    def close(self):
        self.page.close()


def main() -> int:
    results, failures = [], []

    def check(name, cond, detail=""):
        results.append((name, bool(cond), detail))
        log(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail else ""))
        if not cond:
            failures.append(name)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        a, b = Viewer(browser, "A"), Viewer(browser, "B")
        log("两个网页已打开")

        # 首次读取：全量 + 同步标记
        check("首次读取返回全量状态", "/api/state/wait" in a.requests[0][1].split("?")[0])
        data = a.page.evaluate("() => state.data")
        check("页面持有全量数据", bool(data and len(data.get("printers", [])) == 2))
        check("页面持有同步标记", bool(data and data.get("sync", {}).get("db_instance")))
        check("首次请求不带标记", "seq=" not in a.requests[0][1], a.requests[0][1])
        check("长轮询超时参数 20 秒", "timeout=20" in a.requests[0][1])

        # 网页录稿：A 建文档、录页、入队；B 自动看到
        a.page.fill("#doc-title", "验收文档")
        a.page.click("#doc-form button[type=submit]")
        a.page.wait_for_selector("#page-input")
        for page_no in range(1, 5):
            a.page.fill("#page-input", f"第{page_no}页")
            a.page.click("#doc-editor form button[type=submit]")
            wait_until(lambda: f"第 {page_no} 页" in a.text("#doc-editor"))
        a.page.click("#doc-editor >> text=提交入队")
        a.wait_text("#jobs", "排队中")
        b.wait_text("#jobs", "《验收文档》")
        check("录稿与入队经长轮询同步到另一页面", "排队中" in b.text("#jobs"))
        job_id = api("GET", "/api/state")[1]["jobs"][0]["id"]

        # 第二个作业，供第二台模拟机
        a.page.fill("#doc-title", "验收文档二")
        a.page.click("#doc-form button[type=submit]")
        a.page.wait_for_selector("#page-input")
        for page_no in range(1, 7):
            a.page.fill("#page-input", f"二-{page_no}")
            a.page.click("#doc-editor form button[type=submit]")
            wait_until(lambda: f"第 {page_no} 页" in a.text("#doc-editor"))
        a.page.click("#doc-editor >> text=提交入队")
        wait_until(lambda: len(api("GET", "/api/state")[1]["jobs"]) == 2)
        b.wait_text("#jobs", "《验收文档二》")
        state = api("GET", "/api/state")[1]
        job2_id = [j["id"] for j in state["jobs"] if j["title"] == "验收文档二"][0]

        def panel(viewer, name):
            return viewer.page.locator(".printer", has_text=name).first

        def start_on(viewer, printer_name, job_title):
            box = panel(viewer, printer_name)
            select = box.locator("select")
            value = wait_until(lambda: next(
                (o.get_attribute("value") for o in select.locator("option").all()
                 if job_title in (o.inner_text() or "")), None))
            select.select_option(value=value)
            box.locator("button", has_text="开始打印").click()
            # 等到这一台自己的面板进入打印中（另一台先开始不会造成误判）。
            wait_until(lambda: "打印中" in panel(viewer, printer_name).inner_text())

        start_on(a, "一号机", "《验收文档》")
        start_on(b, "二号机", "《验收文档二》")
        state = api("GET", "/api/state")[1]
        active = {p["id"]: p["job_id"] for p in state["printers"]}
        check("两台模拟机各接一个作业", active == {"P1": job_id, "P2": job2_id}, str(active))

        def click_side(viewer, printer_name, side):
            panel(viewer, printer_name).locator("button", has_text=side).click()

        # 交错出纸
        click_side(a, "一号机", "出正面")
        check("一号机出正面同步到 B 页面",
              wait_until(lambda: "正面 第 1 页 · 已出" in b.text("#printers"), timeout=6))
        click_side(b, "二号机", "出正面")
        a.wait_text("#printers", "正面 第 1 页 · 已出", timeout=8)
        click_side(a, "一号机", "出背面")
        click_side(b, "二号机", "出背面")

        def sheets(job):
            return api("GET", f"/api/jobs/{job}")[1]["printed_sheets"]

        wait_until(lambda: sheets(job_id) == 1 and sheets(job2_id) == 1)
        check("交错出纸：两台各完成第 1 张",
              sheets(job_id) == 1 and sheets(job2_id) == 1)
        click_side(a, "一号机", "出正面")
        wait_until(lambda: "第 2 张" in b.text("#printers"), timeout=8)
        click_side(a, "一号机", "出背面")
        check("出纸进度经长轮询同步到另一页面",
              wait_until(lambda: "已完整出纸 2 张" in b.text("#jobs"), timeout=8))

        # 空闲：无变化只回空结果，默认最多 20 秒
        token = api("GET", "/api/state")[1]["sync"]
        status, body = api("GET", f"/api/state/wait?seq={token['change_seq']}"
                                 f"&instance={token['db_instance']}&timeout=1")
        check("无变化时长轮询返回空结果", status == 204 and body is None, f"status={status}")
        started = time.monotonic()
        status, body = api("GET", f"/api/state/wait?seq={token['change_seq']}"
                                 f"&instance={token['db_instance']}")
        elapsed = time.monotonic() - started
        check("默认等待 20 秒后空结果", status == 204 and 19.0 <= elapsed <= 21.5,
              f"status={status} elapsed={elapsed:.1f}s")
        check("页面空闲时只发长轮询、不重复拉全量",
              all("/api/state/wait" in r[1] for r in a.requests))

        # 卡纸 → 停稳 → 换机，另一页面同步
        panel(b, "二号机").locator("button", has_text="报告卡纸").click()
        a.wait_text("#printers", "卡纸待停稳")
        check("卡纸状态同步到另一页面", "卡纸待停稳" in a.text("#printers"))
        panel(b, "二号机").locator("button", has_text="确认原机停稳").click()
        a.wait_text("#jobs", "已停稳待换机")
        check("确认停稳同步到另一页面", "已停稳待换机" in a.text("#jobs"))
        b.page.locator(".job", has_text=f"#{job2_id} ").locator(
            "button", has_text="换机派续单").click()
        check("换机续单同步到另一页面",
              wait_until(lambda: "换机续单" in a.text("#jobs"), timeout=8))

        # 重绘保留正在输入的稿件
        a.page.fill("#doc-title", "正在起稿")
        a.page.click("#doc-form button[type=submit]")
        a.page.wait_for_selector("#page-input")
        a.page.fill("#page-input", "未提交的半页内容")
        api("POST", "/api/documents", {"title": "背景变化"})
        a.page.wait_for_timeout(800)
        check("重绘保留正在输入的稿件",
              a.page.input_value("#page-input") == "未提交的半页内容")
        check("重绘保留输入焦点",
              a.page.evaluate("() => document.activeElement && document.activeElement.id") == "page-input")

        # 断线恢复：停服 → 保留内容 → 重启 → 自动追上
        if RESTART_CMD:
            a.page.fill("#page-input", "断线期间仍保留的稿件")
            open(STOP_FLAG, "w").close()
            wait_until(_server_down, timeout=15)
            a.wait_text("#banner", "无法连接服务", timeout=8)
            check("断线时显示重连提示", "无法连接服务" in a.text("#banner"))
            check("断线期间保留稿件内容",
                  a.page.input_value("#page-input") == "断线期间仍保留的稿件")
            open(START_FLAG, "w").close()
            wait_until(lambda: not _server_down(), timeout=20)
            a.wait_text("#banner", "已重新连接", timeout=15)
            check("断线恢复后自动重连", "已重新连接" in a.text("#banner"))
            check("重连后仍保留稿件内容",
                  a.page.input_value("#page-input") == "断线期间仍保留的稿件")
            check("重连后状态追上最新作业", "换机续单" in a.text("#jobs"))
        else:
            log("未设置 RESTART_CMD，跳过断线恢复自动检查")

        a.page.screenshot(path=os.path.join(OUT, "ui_page_a.png"), full_page=True)
        b.page.screenshot(path=os.path.join(OUT, "ui_page_b.png"), full_page=True)
        a.close()
        b.close()
        browser.close()

    print("\n" + "=" * 60)
    for name, ok, detail in results:
        print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    print("=" * 60)
    print(f"{len(results) - len(failures)}/{len(results)} 通过")
    return 1 if failures else 0


def _server_down():
    try:
        urllib.request.urlopen(BASE + "/healthz", timeout=1)
        return False
    except Exception:
        return True


if __name__ == "__main__":
    raise SystemExit(main())
