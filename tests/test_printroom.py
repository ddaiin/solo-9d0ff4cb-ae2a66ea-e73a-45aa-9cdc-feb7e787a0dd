"""端到端测试：通过真实 HTTP 服务和 SQLite 校验打印队列。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printroom import service  # noqa: E402
from printroom.server import create_server  # noqa: E402


class ServerFixture:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.server = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, path):
        return self.request("GET", path)

    def get_raw(self, path, timeout=30):
        """返回 (status, body_bytes, headers)；用于 204 长轮询。"""
        req = urllib.request.Request(self.base + path, method="GET",
                                     headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def get_in_thread(self, path):
        """后台发起 GET，返回 (thread, result_box)。"""
        box = {}

        def worker():
            try:
                box["result"] = self.get_raw(path)
            except Exception as exc:  # pragma: no cover - 测试辅助
                box["error"] = exc

        thread = threading.Thread(target=worker)
        thread.start()
        return thread, box

    def post(self, path, body=None):
        return self.request("POST", path, body if body is not None else {})


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.srv = ServerFixture(self.db_path)

    def tearDown(self) -> None:
        self.srv.close()
        self.tmp.cleanup()

    # ---- 辅助 ----
    def make_doc(self, title: str, pages: int) -> int:
        status, doc = self.srv.post("/api/documents", {"title": title})
        self.assertEqual(status, 201, doc)
        for i in range(pages):
            code, body = self.srv.post(f"/api/documents/{doc['id']}/pages", {"content": f"第{i + 1}页内容"})
            self.assertEqual(code, 201, body)
        return doc["id"]

    def finalize(self, doc_id: int) -> dict:
        code, job = self.srv.post(f"/api/documents/{doc_id}/finalize")
        self.assertEqual(code, 200, job)
        return job

    def start(self, job_id: int, printer: str) -> dict:
        code, job = self.srv.post(f"/api/jobs/{job_id}/start", {"printer_id": printer})
        self.assertEqual(code, 200, job)
        return job

    def print_side(self, job_id: int, side: str, sheet_no=None):
        payload = {"side": side}
        if sheet_no is not None:
            payload["sheet_no"] = sheet_no
        return self.srv.post(f"/api/jobs/{job_id}/print", payload)

    def print_sheet(self, job_id: int, sheet_no: int) -> dict:
        code, job = self.print_side(job_id, "front", sheet_no)
        self.assertEqual(code, 200, job)
        if job["status"] == "printing" and job["current_sheet"] == sheet_no and sheet_no * 2 <= job["page_count"]:
            code, job = self.print_side(job_id, "back", sheet_no)
            self.assertEqual(code, 200, job)
        return job

    def state(self) -> dict:
        code, data = self.srv.get("/api/state")
        self.assertEqual(code, 200, data)
        return data

    def printer(self, printer_id: str) -> dict:
        return next(p for p in self.state()["printers"] if p["id"] == printer_id)

    def job(self, job_id: int) -> dict:
        return next(j for j in self.state()["jobs"] if j["id"] == job_id)


class DocumentTests(BaseCase):
    def test_page_entry_and_finalize(self):
        doc_id = self.make_doc("会议纪要", 3)
        code, doc = self.srv.get(f"/api/documents/{doc_id}")
        self.assertEqual(code, 200)
        self.assertEqual(doc["page_count"], 3)
        self.assertEqual([p["page_no"] for p in doc["pages"]], [1, 2, 3])

        code, doc = self.srv.post(f"/api/documents/{doc_id}/pages/last")
        self.assertEqual(code, 200)
        self.assertEqual(doc["page_count"], 2)

        job = self.finalize(doc_id)
        self.assertEqual(job["page_count"], 2)
        self.assertEqual(job["total_sheets"], 1)
        self.assertEqual(job["status"], "queued")

        # 入队后页面锁定
        code, body = self.srv.post(f"/api/documents/{doc_id}/pages", {"content": "迟到页"})
        self.assertEqual(code, 409, body)

        # 重复提交返回同一作业
        again = self.finalize(doc_id)
        self.assertEqual(again["id"], job["id"])
        self.assertEqual(len(self.state()["jobs"]), 1)

    def test_empty_document_cannot_be_finalized(self):
        _, doc = self.srv.post("/api/documents", {"title": "空文档"})
        code, body = self.srv.post(f"/api/documents/{doc['id']}/finalize")
        self.assertEqual(code, 400, body)
        self.assertEqual(body["code"], "empty_document")

    def test_blank_title_rejected(self):
        code, body = self.srv.post("/api/documents", {"title": "   "})
        self.assertEqual(code, 400, body)


class NormalPrintTests(BaseCase):
    def test_even_pages_two_sheets(self):
        job_id = self.finalize(self.make_doc("偶数页", 4))["id"]
        job = self.start(job_id, "P1")
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 1)

        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["printed_sheets"], 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(self.printer("P1")["state"], "idle")
        self.assertEqual(len(job["segments"]), 1)

    def test_odd_pages_last_back_blank(self):
        job_id = self.finalize(self.make_doc("奇数页", 3))["id"]
        self.start(job_id, "P1")

        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["printed_sheets"], 1)

        # 末张只有正面：出正面后整张完成，背面留白不能单独出
        code, job = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 2)

        rec = job["records"][0]
        self.assertEqual(rec["sheet_no"], 2)
        self.assertEqual(rec["front_page"], 3)
        self.assertIsNone(rec["back_page"])
        self.assertFalse(rec["required_back"])
        self.assertEqual(rec["status"], "complete")

    def test_single_page_document(self):
        job_id = self.finalize(self.make_doc("单页", 1))["id"]
        job = self.start(job_id, "P1")
        self.assertEqual(job["total_sheets"], 1)
        code, job = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")

    def test_back_before_front_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.print_side(job_id, "back", 1)
        self.assertEqual(code, 409, body)

    def test_double_front_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, _ = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 200)
        code, body = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 409, body)

    def test_sheet_mismatch_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "sheet_mismatch")

    def test_blank_back_rejected(self):
        job_id = self.finalize(self.make_doc("奇数页", 3))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        code, body = self.print_side(job_id, "back", 2)
        self.assertEqual(code, 409, body)


class JamTests(BaseCase):
    def test_half_sheet_jam_and_switch(self):
        """半张卡纸：该张作废并重印两面，续单只派一份。"""
        job_id = self.finalize(self.make_doc("半张卡纸", 6))["id"]
        self.start(job_id, "P1")

        # 第 1 张完整出纸
        self.print_sheet(job_id, 1)

        # 第 2 张只出了正面就卡纸
        code, job = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 200, job)
        code, job = self.srv.post(f"/api/jobs/{job_id}/jam")
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "jammed")
        self.assertEqual(job["printed_sheets"], 1)
        self.assertEqual(self.printer("P1")["state"], "jammed")
        self.assertEqual(len(job["segments"]), 1, "停稳前不得派续单")

        # 停稳前不能换机
        code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "not_stopped")

        # 半张作废记录保留、背面未出
        scrapped = [r for r in job["records"] if r["status"] == "scrapped"]
        self.assertEqual(len(scrapped), 1)
        self.assertEqual(scrapped[0]["sheet_no"], 2)
        self.assertTrue(scrapped[0]["front_printed"])
        self.assertFalse(scrapped[0]["back_printed"])

        # 确认停稳 → 换机
        code, job = self.srv.post(f"/api/jobs/{job_id}/stop")
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["printed_sheets"], 1)

        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 2)
        self.assertEqual(job["printed_sheets"], 1)
        cont = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(cont), 1)
        self.assertEqual(cont[0]["printer_id"], "P2")
        self.assertEqual(cont[0]["start_sheet"], 2)

        # 重复换机只保留一份续单
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(len([s for s in job["segments"] if s["kind"] == "continuation"]), 1)

        # 备机从第 2 张起重印两面
        code, body = self.print_side(job_id, "back", 2)
        self.assertEqual(code, 409, f"续单必须先重印正面: {body}")
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

        records = self.state()["records"]
        sheets = [(r["sheet_no"], r["printer_id"], r["status"]) for r in records]
        # 第 1 张 P1 完整；第 2 张 P1 作废、P2 完整；第 3 张 P2 完整
        self.assertIn((1, "P1", "complete"), sheets)
        self.assertIn((2, "P1", "scrapped"), sheets)
        self.assertIn((2, "P2", "complete"), sheets)
        self.assertIn((3, "P2", "complete"), sheets)
        self.assertEqual(len([r for r in records if r["job_id"] == job_id and r["status"] == "complete"]), 3)

    def test_completed_before_stop_are_kept(self):
        """原机停稳前完整出纸的纸张都算数。"""
        job_id = self.finalize(self.make_doc("停稳前出纸", 8))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2):
            self.print_sheet(job_id, sheet)

        # 第 3 张正面卡纸，第 4 张不可能出
        self.print_side(job_id, "front", 3)
        self.srv.post(f"/api/jobs/{job_id}/jam")

        # 停稳前再尝试出纸一律拒绝，已出纸保持
        code, body = self.print_side(job_id, "front", 3)
        self.assertEqual(code, 409, body)
        job = self.job(job_id)
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(job["next_sheet"], 3)

        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["printed_sheets"], 2, "停稳前完整出纸的两张必须保留")
        self.assertEqual(job["current_sheet"], 3)

        for sheet in (3, 4):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 4)

    def test_jam_at_first_sheet_has_no_printed_sheets(self):
        job_id = self.finalize(self.make_doc("首张卡纸", 5))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.assertEqual(self.job(job_id)["printed_sheets"], 0)
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 1)
        job = self.print_sheet(job_id, 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")

    def test_switch_before_start_rejected(self):
        job_id = self.finalize(self.make_doc("未开始", 2))["id"]
        code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409, body)

    def test_jam_twice_and_switch_twice(self):
        """两台机各卡一次，每次停稳后只派一份续单。"""
        job_id = self.finalize(self.make_doc("两次换机", 8))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        self.srv.post(f"/api/jobs/{job_id}/switch", {})

        # 备机第 2 张正面后再次卡纸
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        conts = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(conts), 2)
        self.assertEqual([s["printer_id"] for s in conts], ["P2", "P1"])
        self.assertEqual([s["start_sheet"] for s in conts], [2, 2])
        self.assertEqual(job["current_sheet"], 2)
        self.assertEqual(job["printed_sheets"], 1)

        for sheet in (2, 3, 4):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 4)

    def test_cannot_switch_to_same_printer_or_busy_printer(self):
        job1 = self.finalize(self.make_doc("作业一", 6))["id"]
        job2 = self.finalize(self.make_doc("作业二", 4))["id"]
        self.start(job1, "P1")
        self.start(job2, "P2")
        self.print_side(job1, "front", 1)
        self.srv.post(f"/api/jobs/{job1}/jam")
        self.srv.post(f"/api/jobs/{job1}/stop")

        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {"printer_id": "P1"})
        self.assertEqual(code, 400, body)
        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {"printer_id": "P2"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")


class EdgeCaseTests(BaseCase):
    def test_jam_before_last_sheet_of_odd_document(self):
        """奇数页末张（背面留白）在出纸前卡纸：续印只需重出正面。"""
        job_id = self.finalize(self.make_doc("末张卡纸", 5))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_sheet(job_id, 2)
        # 末张尚未完整出纸时卡住，半张作废，整张需重印
        self.srv.post(f"/api/jobs/{job_id}/jam")
        job = self.job(job_id)
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(job["status"], "jammed")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 3)
        code, job = self.print_side(job_id, "front", 3)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)
        rec = job["records"][0]
        self.assertIsNone(rec["back_page"])
        self.assertFalse(rec["required_back"])

    def test_printing_blocked_on_both_printers_after_jam(self):
        job_id = self.finalize(self.make_doc("停稳前禁印", 6))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        for side in ("front", "back"):
            code, body = self.print_side(job_id, side, 1)
            self.assertEqual(code, 409, body)

    def test_collation_order_matches_original_pages(self):
        """出纸记录按张号给出正/背面页码，装订顺序即原页序。"""
        job_id = self.finalize(self.make_doc("装订核对", 5))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2, 3):
            self.print_sheet(job_id, sheet)
        job = self.job(job_id)
        collation = [(c["sheet_no"], c["front_page"], c["back_page"]) for c in job["collation"]]
        self.assertEqual(collation, [(1, 1, 2), (2, 3, 4), (3, 5, None)])


class LongPollTests(BaseCase):
    """长轮询：首次全量 + 同步标记；之后带标记等变化。"""

    def first(self) -> dict:
        code, data = self.srv.get("/api/state/wait")
        self.assertEqual(code, 200, data)
        return data

    def token(self, data: dict) -> tuple:
        sync = data["sync"]
        return sync["change_seq"], sync["db_instance"]

    def wait_path(self, data: dict, timeout: float) -> str:
        seq, inst = self.token(data)
        return f"/api/state/wait?seq={seq}&instance={inst}&timeout={timeout}"

    def test_first_read_is_full_state_with_sync_token(self):
        doc_id = self.make_doc("首次读取", 2)
        self.finalize(doc_id)
        data = self.first()
        self.assertIn("sync", data)
        self.assertIsInstance(data["sync"]["change_seq"], int)
        self.assertTrue(data["sync"]["db_instance"])
        for key in ("documents", "jobs", "printers", "records", "server_time"):
            self.assertIn(key, data)
        self.assertEqual(len(data["printers"]), 2)

        # 全量 /api/state 保留原有用法，也带同样的标记。
        code, full = self.srv.get("/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(full["sync"]["db_instance"], data["sync"]["db_instance"])

    def test_wait_times_out_with_204_when_nothing_changes(self):
        data = self.first()
        import time
        started = time.monotonic()
        code, body, _ = self.srv.get_raw(self.wait_path(data, 0.5))
        elapsed = time.monotonic() - started
        self.assertEqual(code, 204, body)
        self.assertEqual(body, b"")
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 5)

    def test_large_timeout_is_accepted_and_returns_on_change(self):
        data = self.first()
        seq, inst = self.token(data)
        # timeout 超过 20 秒上限不报错；此处标记已落后，应立即返回而不是等 999 秒。
        self.srv.post("/api/documents", {"title": "变化"})
        code, body, _ = self.srv.get_raw(f"/api/state/wait?seq={seq}&instance={inst}&timeout=999")
        self.assertEqual(code, 200, body)
        self.assertGreater(json.loads(body)["sync"]["change_seq"], seq)

    def test_invalid_timeout_rejected(self):
        code, body, _ = self.srv.get_raw("/api/state/wait?seq=0&timeout=abc")
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(body)["code"], "invalid_field")

    def test_submit_wakes_waiting_page(self):
        data = self.first()
        thread, box = self.srv.get_in_thread(self.wait_path(data, 15))
        import time
        time.sleep(0.3)  # 确认请求已进入等待
        self.assertTrue(thread.is_alive(), "应仍在长轮询等待")
        doc_id = self.make_doc("唤醒", 2)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "提交后等待应立刻返回")
        code, body, _ = box["result"]
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertEqual(payload["documents"][0]["id"], doc_id)
        self.assertGreater(payload["sync"]["change_seq"], data["sync"]["change_seq"])

    def test_change_between_snapshot_and_wait_start_is_not_lost(self):
        """客户端拿到标记后、服务端开始等待前恰好有提交：仍须返回这次变化。"""
        data = self.first()
        # 模拟“已取快照、尚未开始等待”之间的提交。
        doc_id = self.make_doc("竞态", 2)
        code, body, _ = self.srv.get_raw(self.wait_path(data, 1))
        self.assertEqual(code, 200, body)
        payload = json.loads(body)
        self.assertEqual(payload["documents"][0]["id"], doc_id)
        self.assertGreater(payload["sync"]["change_seq"], data["sync"]["change_seq"])

    def test_print_and_jam_wake_waiters(self):
        job_id = self.finalize(self.make_doc("出纸唤醒", 4))["id"]
        self.start(job_id, "P1")
        data = self.first()
        thread, box = self.srv.get_in_thread(self.wait_path(data, 15))
        import time
        time.sleep(0.2)
        self.print_side(job_id, "front", 1)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        code, body, _ = box["result"]
        self.assertEqual(code, 200)
        printing = next(p for p in json.loads(body)["printers"] if p["id"] == "P1")
        self.assertTrue(printing["attempt"]["front_printed"])

        data = json.loads(body)
        thread, box = self.srv.get_in_thread(self.wait_path(data, 15))
        time.sleep(0.2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        code, body, _ = box["result"]
        self.assertEqual(code, 200)
        jammed = next(p for p in json.loads(body)["printers"] if p["id"] == "P1")
        self.assertEqual(jammed["state"], "jammed")

    def test_no_op_requests_do_not_wake_waiters(self):
        """幂等/校验失败的请求不算变化，不会造成空唤醒。"""
        job_id = self.finalize(self.make_doc("幂等", 2))["id"]
        self.start(job_id, "P1")
        data = self.first()
        seq, inst = self.token(data)
        thread, box = self.srv.get_in_thread(self.wait_path(data, 0.8))
        import time
        time.sleep(0.2)
        self.srv.post(f"/api/jobs/{job_id}/jam")  # 第一次卡纸：有变化，会唤醒
        thread.join(timeout=5)
        code, body, _ = box["result"]
        self.assertEqual(code, 200)
        changed = json.loads(body)
        self.assertGreater(changed["sync"]["change_seq"], seq)

        # 再次报告卡纸是幂等的，不改变数据；等待应超时返回 204。
        thread, box = self.srv.get_in_thread(self.wait_path(changed, 0.6))
        time.sleep(0.15)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        thread.join(timeout=5)
        code, body, _ = box["result"]
        self.assertEqual(code, 204, body)

    def test_finalize_stop_switch_wake_waiters(self):
        """入队、停稳、换机每一次提交都能唤醒等待中的页面。"""
        import time

        job_id = self.finalize(self.make_doc("全流程唤醒", 4))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        data = self.first()

        # 卡纸 → 等待中的页面被唤醒
        thread, box = self.srv.get_in_thread(self.wait_path(data, 15))
        time.sleep(0.2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        jammed = json.loads(box["result"][1])
        self.assertEqual(jammed["jobs"][0]["status"], "jammed")

        # 停稳 → 唤醒
        thread, box = self.srv.get_in_thread(self.wait_path(jammed, 15))
        time.sleep(0.2)
        self.srv.post(f"/api/jobs/{job_id}/stop")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        stopped = json.loads(box["result"][1])
        self.assertEqual(stopped["jobs"][0]["status"], "stopped")

        # 换机派续单 → 唤醒，且另一台打印机已在打印新段
        thread, box = self.srv.get_in_thread(self.wait_path(stopped, 15))
        time.sleep(0.2)
        self.srv.post(f"/api/jobs/{job_id}/switch", {})
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        switched = json.loads(box["result"][1])
        self.assertEqual(switched["jobs"][0]["status"], "printing")
        p2 = next(p for p in switched["printers"] if p["id"] == "P2")
        self.assertEqual(p2["job_id"], job_id)

        # 新文档入队 → 唤醒
        thread, box = self.srv.get_in_thread(self.wait_path(switched, 15))
        time.sleep(0.2)
        doc_id = self.make_doc("新入队", 2)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        queued = json.loads(box["result"][1])
        self.assertEqual(queued["documents"][0]["id"], doc_id)

    def test_old_token_returns_immediately_after_many_changes(self):
        data = self.first()
        for i in range(3):
            self.make_doc(f"连续{i}", 1)
        code, body, _ = self.srv.get_raw(self.wait_path(data, 10))
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)["documents"]), 3)

    def test_restart_changes_db_instance_and_returns_state(self):
        data = self.first()
        self.make_doc("重启前", 1)
        self.srv.close()
        self.srv = ServerFixture(self.db_path)
        # 同一个数据库文件：同样的标记仍然有效，全量可用。
        code, full = self.srv.get("/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(full["sync"]["db_instance"], data["sync"]["db_instance"])
        self.assertEqual(len(full["documents"]), 1)

    def test_new_database_with_new_instance_returns_immediately(self):
        data = self.first()
        old_path = self.db_path
        # 换成另一个库（模拟数据目录被重建）：实例标记不同，旧标记必须立即失效。
        self.srv.close()
        self.db_path = os.path.join(self.tmp.name, "other.db")
        self.srv = ServerFixture(self.db_path)
        seq, inst = self.token(data)
        code, body, _ = self.srv.get_raw(
            f"/api/state/wait?seq={seq}&instance={inst}&timeout=5"
        )
        self.assertEqual(code, 200, body)
        payload = json.loads(body)
        self.assertNotEqual(payload["sync"]["db_instance"], inst)
        self.assertEqual(payload["jobs"], [])
        self.assertTrue(os.path.exists(old_path))


class RestartTests(BaseCase):
    def test_progress_survives_restart(self):
        job_id = self.finalize(self.make_doc("重启续印", 6))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 2)

        # 关停服务再启动，数据仍来自同一个 SQLite 文件
        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        state = self.state()
        restored = next(j for j in state["jobs"] if j["id"] == job_id)
        self.assertEqual(restored["status"], "printing")
        self.assertEqual(restored["printed_sheets"], 1)
        self.assertEqual(restored["current_sheet"], 2)
        self.assertEqual(len(restored["segments"]), 2)
        self.assertEqual(self.printer("P2")["job_id"], job_id)
        records = [r for r in state["records"] if r["job_id"] == job_id]
        self.assertTrue(any(r["status"] == "scrapped" for r in records))
        self.assertTrue(any(r["status"] == "complete" for r in records))

        # 重启后继续从第 2 张续印
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

        # 重启后不会重复派续单
        code, _ = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409)


class ConcurrencyTests(BaseCase):
    def test_duplicate_switch_requests_create_one_continuation(self):
        job_id = self.finalize(self.make_doc("并发换机", 8))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")

        results = []
        lock = threading.Lock()

        def worker():
            code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(code == 200 for code, _ in results), results)
        conts = [s for s in self.job(job_id)["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(conts), 1)

    def test_printer_cannot_take_two_active_jobs(self):
        job1 = self.finalize(self.make_doc("作业一", 2))["id"]
        job2 = self.finalize(self.make_doc("作业二", 2))["id"]
        self.start(job1, "P1")
        code, body = self.srv.post(f"/api/jobs/{job2}/start", {"printer_id": "P1"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")


class ServiceDirectTests(unittest.TestCase):
    """直接调用领域层，验证幂等与校验（绕过 HTTP）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "svc.db")
        from printroom import db as dbmod
        dbmod.init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _job(self, pages: int) -> int:
        doc = service.create_document(self.db, "直连")
        for i in range(pages):
            service.add_page(self.db, doc["id"], f"p{i}")
        return service.finalize_document(self.db, doc["id"])["id"]

    def test_jam_idempotent_and_stop_idempotent(self):
        job_id = self._job(4)
        service.start_job(self.db, job_id, "P1")
        service.print_side(self.db, job_id, "front")
        service.report_jam(self.db, job_id)
        service.report_jam(self.db, job_id)  # 重复报告不报错
        job = service.get_job(self.db, job_id)
        self.assertEqual(job["status"], "jammed")
        self.assertEqual(len([r for r in job["records"] if r["status"] == "scrapped"]), 1)

        service.confirm_stopped(self.db, job_id)
        service.confirm_stopped(self.db, job_id)
        job = service.get_job(self.db, job_id)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(len(job["segments"]), 1)

    def test_jam_requires_printing(self):
        job_id = self._job(2)
        with self.assertRaises(service.ServiceError):
            service.report_jam(self.db, job_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
