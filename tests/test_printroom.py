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

    def complete_job(self, job_id: int, total_sheets: int) -> dict:
        job = {}
        for sheet in range(1, total_sheets + 1):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["status"], "completed", job)
        return job

    def reprint_side(self, reprint_id: int, side: str, sheet_no=None):
        payload = {"side": side}
        if sheet_no is not None:
            payload["sheet_no"] = sheet_no
        return self.srv.post(f"/api/reprints/{reprint_id}/print", payload)

    def complete_reprint(self, reprint_id: int, sheet_no: int, required_back: bool) -> dict:
        code, rp = self.reprint_side(reprint_id, "front", sheet_no)
        self.assertEqual(code, 200, rp)
        if required_back:
            code, rp = self.reprint_side(reprint_id, "back", sheet_no)
            self.assertEqual(code, 200, rp)
        self.assertEqual(rp["status"], "completed", rp)
        return rp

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


class ReprintTests(BaseCase):
    def _completed_job(self, title: str = "补印作业", pages: int = 6, printer: str = "P1") -> tuple[int, int]:
        job_id = self.finalize(self.make_doc(title, pages))["id"]
        self.start(job_id, printer)
        total = (pages + 1) // 2
        self.complete_job(job_id, total)
        return job_id, total

    def test_void_marks_missing_and_keeps_history(self):
        job_id, total = self._completed_job(pages=6)
        code, body = self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 2, "reason": "破损"})
        self.assertEqual(code, 201, body)
        self.assertEqual(body["status"], "completed", "原作业必须保持完工")
        self.assertEqual(body["missing_sheets"], [2])
        self.assertEqual([c["sheet_no"] for c in body["collation"]], [1, 3])
        self.assertEqual(body["printed_sheets"], total - 1)
        # 原纸记录保留为 voided，失败/历史仍可查
        voided = [r for r in body["records"] if r["sheet_no"] == 2]
        self.assertTrue(any(r["status"] == "voided" for r in voided))
        self.assertTrue(all(r["status"] != "complete" for r in voided))

    def test_void_requires_completed_job_and_valid_sheet(self):
        job_id = self.finalize(self.make_doc("未完工", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 1})
        self.assertEqual(code, 409, body)

        done_id, _ = self._completed_job(pages=4, printer="P2")
        code, body = self.srv.post(f"/api/jobs/{done_id}/voids", {"sheet_no": 9})
        self.assertEqual(code, 400, body)
        code, _ = self.srv.post(f"/api/jobs/{done_id}/voids", {"sheet_no": 1})
        self.assertEqual(code, 201)
        # 同一缺张不能重复作废
        code, body = self.srv.post(f"/api/jobs/{done_id}/voids", {"sheet_no": 1})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "void_open")

    def test_reprint_full_flow_refills_list(self):
        job_id, total = self._completed_job(pages=6)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 2})
        code, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 2, "printer_id": "P2"})
        self.assertEqual(code, 201, rp)
        self.assertEqual(rp["status"], "printing")
        self.assertEqual((rp["front_page"], rp["back_page"]), (3, 4))
        self.assertTrue(rp["required_back"])
        self.assertEqual(rp["printer_id"], "P2")

        # 必须按原页码先正面后背面
        code, body = self.reprint_side(rp["id"], "back", 2)
        self.assertEqual(code, 409, body)
        code, body = self.reprint_side(rp["id"], "front", 2)
        self.assertEqual(code, 200, body)
        # 出齐前清单仍缺张
        self.assertEqual(self.job(job_id)["missing_sheets"], [2])
        code, body = self.reprint_side(rp["id"], "back", 2)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["status"], "completed")

        job = self.job(job_id)
        self.assertEqual(job["missing_sheets"], [])
        self.assertEqual(job["voids"][0]["status"], "filled")
        self.assertEqual([c["sheet_no"] for c in job["collation"]], [1, 2, 3])
        rec = next(r for r in job["records"] if r["is_reprint"] and r["sheet_no"] == 2 and r["status"] == "complete")
        self.assertEqual(rec["printer_id"], "P2")
        # 补齐后允许再次作废（重新进入缺张）
        code, body = self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 2})
        self.assertEqual(code, 201, body)
        self.assertEqual(body["missing_sheets"], [2])

    def test_odd_last_sheet_reprint_keeps_blank_back(self):
        job_id, _ = self._completed_job(pages=5)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 3})
        code, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 3})
        self.assertEqual(code, 201, rp)
        self.assertFalse(rp["required_back"])
        self.assertIsNone(rp["back_page"])
        code, body = self.reprint_side(rp["id"], "back", 3)
        self.assertEqual(code, 409, body)
        self.complete_reprint(rp["id"], 3, required_back=False)
        self.assertEqual(self.job(job_id)["missing_sheets"], [])

    def test_only_one_in_flight_reprint_per_missing_sheet(self):
        job_id, _ = self._completed_job(pages=6)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 2})
        code, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 2, "printer_id": "P2"})
        self.assertEqual(code, 201, rp)
        # 同一缺张第二份补印被拒（无论选哪台机）
        code, body = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 2, "printer_id": "P1"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "reprint_in_flight")
        # 没有缺张记录不能派补印
        code, body = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 1})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "no_void")

    def test_reprint_contention_with_normal_job(self):
        """补印与普通作业不能同时占用同一台机。"""
        job_id, _ = self._completed_job(pages=4)
        other_id = self.finalize(self.make_doc("普通作业", 4))["id"]
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 1})
        code, _ = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 1, "printer_id": "P2"})
        self.assertEqual(code, 201)
        # P2 被补印占用，普通作业不能上 P2
        code, body = self.srv.post(f"/api/jobs/{other_id}/start", {"printer_id": "P2"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")
        # 补印完成后 P2 释放，普通作业可以上
        rp = self.job(job_id)["reprints"][0]
        self.complete_reprint(rp["id"], 1, required_back=True)
        self.assertEqual(self.printer("P2")["state"], "idle")
        code, body = self.srv.post(f"/api/jobs/{other_id}/start", {"printer_id": "P2"})
        self.assertEqual(code, 200, body)

    def test_reprint_jam_stop_redispatch_and_complete(self):
        """补印卡纸：停稳释放机台，缺张可再派，重印两面后补齐。"""
        job_id, _ = self._completed_job(pages=4)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 1})
        code, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 1, "printer_id": "P2"})
        self.assertEqual(code, 201)
        rid = rp["id"]
        self.reprint_side(rid, "front", 1)
        code, body = self.srv.post(f"/api/reprints/{rid}/jam")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["status"], "jammed")
        # 卡纸待停稳时不能再派
        code, body = self.srv.post(f"/api/reprints/{rid}/redispatch", {})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "not_stopped")
        self.assertEqual(self.printer("P2")["state"], "jammed")
        # 缺张仍未补齐
        self.assertEqual(self.job(job_id)["missing_sheets"], [1])
        # 停稳幂等，停稳后机台释放
        self.srv.post(f"/api/reprints/{rid}/stop")
        code, body = self.srv.post(f"/api/reprints/{rid}/stop")
        self.assertEqual(code, 200, body)
        self.assertEqual(self.printer("P2")["state"], "idle")
        # 再派到空闲的 P1，失败半张的 scrapped 记录保留
        code, body = self.srv.post(f"/api/reprints/{rid}/redispatch", {})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["status"], "printing")
        self.assertEqual(body["printer_id"], "P1")
        self.assertTrue(any(a["status"] == "scrapped" for a in body["attempts"]))
        # 重复再派不产生第二个活动段
        code, again = self.srv.post(f"/api/reprints/{rid}/redispatch", {})
        self.assertEqual(code, 200, again)
        self.assertEqual(len(again["segments"]), 2)
        # 新段从该张开始重印两面
        code, body = self.reprint_side(rid, "back", 1)
        self.assertEqual(code, 409, "必须先重印正面")
        self.complete_reprint(rid, 1, required_back=True)
        job = self.job(job_id)
        self.assertEqual(job["missing_sheets"], [])
        self.assertEqual(job["status"], "completed")
        # 原纸 voided、卡纸 scrapped、补印 complete 三类记录都可查
        statuses = {(r["sheet_no"], r["status"]) for r in job["records"]}
        self.assertIn((1, "voided"), statuses)
        self.assertIn((1, "scrapped"), statuses)
        self.assertIn((1, "complete"), statuses)

    def test_reprint_survives_restart(self):
        job_id, _ = self._completed_job(pages=6)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 2})
        code, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 2, "printer_id": "P2"})
        self.assertEqual(code, 201)
        rid = rp["id"]
        self.reprint_side(rid, "front", 2)

        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        state = self.state()
        restored = next(j for j in state["jobs"] if j["id"] == job_id)
        self.assertEqual(restored["missing_sheets"], [2])
        rp2 = next(r for r in state["reprints"] if r["id"] == rid)
        self.assertEqual(rp2["status"], "printing")
        self.assertEqual(rp2["printer_id"], "P2")
        self.assertEqual(self.printer("P2")["reprint_id"], rid)
        # 重启前正面已出，重启后只需把背面出齐即可补齐
        code, body = self.reprint_side(rid, "back", 2)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["status"], "completed")
        self.assertEqual(self.job(job_id)["missing_sheets"], [])

    def test_stopped_reprint_survives_restart_and_redispatch(self):
        job_id, _ = self._completed_job(pages=4)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 1})
        code, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 1, "printer_id": "P2"})
        rid = rp["id"]
        self.reprint_side(rid, "front", 1)
        self.srv.post(f"/api/reprints/{rid}/jam")
        self.srv.post(f"/api/reprints/{rid}/stop")
        self.assertEqual(self.printer("P2")["state"], "idle")

        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        rp2 = next(r for r in self.state()["reprints"] if r["id"] == rid)
        self.assertEqual(rp2["status"], "stopped")
        self.assertEqual(self.job(job_id)["missing_sheets"], [1])
        code, body = self.srv.post(f"/api/reprints/{rid}/redispatch", {})
        self.assertEqual(code, 200, body)
        self.complete_reprint(rid, 1, required_back=True)
        self.assertEqual(self.job(job_id)["missing_sheets"], [])

    def test_concurrent_reprint_requests_create_one_order(self):
        job_id, _ = self._completed_job(pages=6)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 2})
        results = []
        lock = threading.Lock()

        def worker():
            code, body = self.srv.post(
                f"/api/jobs/{job_id}/reprints", {"sheet_no": 2, "printer_id": "P2"}
            )
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 只有一个请求成功，其余因机台忙或缺张在途被拒，但不会产生两份补印
        self.assertEqual(len([r for r in results if r[0] == 201]), 1, results)
        job = self.job(job_id)
        self.assertEqual(len(job["reprints"]), 1)
        self.assertEqual(self.printer("P2")["state"], "printing")

    def test_concurrent_redispatch_creates_one_segment(self):
        job_id, _ = self._completed_job(pages=4)
        self.srv.post(f"/api/jobs/{job_id}/voids", {"sheet_no": 1})
        _, rp = self.srv.post(f"/api/jobs/{job_id}/reprints", {"sheet_no": 1, "printer_id": "P2"})
        rid = rp["id"]
        self.reprint_side(rid, "front", 1)
        self.srv.post(f"/api/reprints/{rid}/jam")
        self.srv.post(f"/api/reprints/{rid}/stop")

        results = []
        lock = threading.Lock()

        def worker():
            code, body = self.srv.post(f"/api/reprints/{rid}/redispatch", {})
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 并发下不允许出现 409 之外的错误；关键不变量是只新建一个活动段
        self.assertTrue(all(code in (200, 409) for code, _ in results), results)
        rp2 = next(r for r in self.job(job_id)["reprints"] if r["id"] == rid)
        # 仍然只有一个补印单、一个新活动段（共两段），缺张在途唯一
        self.assertEqual(len(rp2["segments"]), 2)
        self.assertEqual(len([s for s in rp2["segments"] if s["status"] == "active"]), 1)
        self.assertEqual(rp2["status"], "printing")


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
