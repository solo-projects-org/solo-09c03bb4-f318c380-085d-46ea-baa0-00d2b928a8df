"""核心逻辑与 HTTP 全流程测试（unittest，无需外部服务）。

运行：python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import create_app, db  # noqa: E402
from app.services import inventory as inv  # noqa: E402
from app.services import query as qsvc  # noqa: E402
from app.services import vouchers as vsvc  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")


def sample_bytes(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as fh:
        return fh.read()


def seed_conn(conn):
    """往连接里播种样例凭证 + 转售分支库存表。"""
    db.init_schema(conn)
    vrows, verr = vsvc.parse_voucher_csv(sample_bytes("vouchers_2026-11.csv"))
    assert not verr
    vsvc.import_csv_rows(conn, vrows, filename="vouchers_2026-11.csv")
    irows, ierr = inv.parse_inventory_csv(sample_bytes("inventory_resale_branch.csv"))
    assert not ierr
    inv.replace_inventory(conn, irows, filename="inventory_resale_branch.csv")
    conn.commit()


class CsvParseTest(unittest.TestCase):
    def test_parse_inventory_ok(self):
        rows, errors = inv.parse_inventory_csv(sample_bytes("inventory_resale_branch.csv"))
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]["txn_no"], "T100")
        self.assertEqual(rows[0]["qty_in"], 1000)
        self.assertEqual(rows[0]["qty_onhand"], 100)
        self.assertIsNone(rows[0]["upstream_txn_no"])
        self.assertEqual(rows[1]["upstream_txn_no"], "T100")

    def test_parse_chinese_headers_and_gbk(self):
        text = "交易号,调入件数,期末在库件数,上游交易号\nT100,1000,100,\nT110,400,50,T100\n"
        rows, errors = inv.parse_inventory_csv(text.encode("gbk"))
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["qty_onhand"], 50)

    def test_parse_bad_qty_and_dup(self):
        text = ("txn_no,qty_in,qty_onhand,upstream_txn_no\n"
                "T1,0,5,\n"          # 调入件数必须为正
                "T2,10,-1,\n"        # 在库不能为负
                "T3,abc,5,\n"        # 非整数
                "T4,10,5,\n"
                "T4,10,5,\n")        # 重复交易号
        rows, errors = inv.parse_inventory_csv(text)
        self.assertEqual([r["txn_no"] for r in rows], ["T4"])
        self.assertEqual(len(errors), 4)

    def test_parse_missing_columns(self):
        with self.assertRaises(Exception):
            inv.parse_inventory_csv("a,b,c\n1,2,3\n")

    def test_parse_voucher_status_aliases(self):
        rows, errors = vsvc.parse_voucher_csv(
            "txn_no,seller_id,buyer_id,status\nX1,C1,C2,待核\nX2,C1,C2,正常\n")
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["status"], vsvc.PENDING)
        self.assertEqual(rows[1]["status"], vsvc.POSTED)


class ValidationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vouchers, _ = vsvc.parse_voucher_csv(sample_bytes("vouchers_2026-11.csv"))
        cls.vmap = {r["txn_no"]: r for r in cls.vouchers}

    def kinds(self, rows):
        return {e["kind"] for e in inv.validate_inventory(rows, self.vmap)}

    def parse(self, name):
        rows, errors = inv.parse_inventory_csv(sample_bytes(name))
        self.assertEqual(errors, [])
        return rows

    def test_branch_sample_passes(self):
        self.assertEqual(self.kinds(self.parse("inventory_resale_branch.csv")), set())

    def test_missing_voucher(self):
        kinds = self.kinds(self.parse("inventory_bad_missing_voucher.csv"))
        self.assertEqual(kinds, {inv.ERR_MISSING_VOUCHER})

    def test_broken_chain(self):
        kinds = self.kinds(self.parse("inventory_bad_broken_chain.csv"))
        self.assertEqual(kinds, {inv.ERR_BROKEN_CHAIN})

    def test_cycle(self):
        kinds = self.kinds(self.parse("inventory_bad_cycle.csv"))
        self.assertEqual(kinds, {inv.ERR_CYCLE})

    def test_self_cycle(self):
        rows = [{"txn_no": "T100", "qty_in": 10, "qty_onhand": 0,
                 "upstream_txn_no": "T100", "row_no": 2}]
        self.assertIn(inv.ERR_CYCLE, self.kinds(rows))

    def test_company_mismatch(self):
        kinds = self.kinds(self.parse("inventory_bad_company_mismatch.csv"))
        self.assertEqual(kinds, {inv.ERR_COMPANY_MISMATCH})

    def test_qty_overflow(self):
        kinds = self.kinds(self.parse("inventory_bad_qty_overflow.csv"))
        self.assertEqual(kinds, {inv.ERR_QTY_OVERFLOW})

    def test_onhand_alone_cannot_exceed_qty_in(self):
        rows = [{"txn_no": "T100", "qty_in": 10, "qty_onhand": 11,
                 "upstream_txn_no": None, "row_no": 2}]
        self.assertIn(inv.ERR_QTY_OVERFLOW, self.kinds(rows))


class ReplaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        seed_conn(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_failed_upload_keeps_original(self):
        before = inv.get_active_table(self.conn)
        rows, _ = inv.parse_inventory_csv(sample_bytes("inventory_bad_qty_overflow.csv"))
        with self.assertRaises(inv.InventoryValidationError):
            inv.replace_inventory(self.conn, rows, filename="bad.csv")
        self.conn.rollback()
        after = inv.get_active_table(self.conn)
        self.assertEqual(before["table_id"], after["table_id"])
        self.assertEqual(len(inv.get_table_rows(self.conn, after["table_id"])), 8)

    def test_successful_upload_replaces_whole_table(self):
        before = inv.get_active_table(self.conn)
        rows, _ = inv.parse_inventory_csv(sample_bytes("inventory_resale_adjust.csv"))
        result = inv.replace_inventory(self.conn, rows, filename="adjust.csv")
        self.conn.commit()
        self.assertGreater(result["table_id"], before["table_id"])
        active = inv.get_active_table(self.conn)
        self.assertEqual(active["table_id"], result["table_id"])
        old = self.conn.execute(
            "SELECT status FROM inventory_tables WHERE table_id=?",
            (before["table_id"],)).fetchone()
        self.assertEqual(old["status"], "replaced")


class ChainViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.tmp.name, "t.db"))
        seed_conn(self.conn)
        self.table = inv.get_active_table(self.conn)
        self.rows = inv.get_table_rows(self.conn, self.table["table_id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def view(self, root="T100"):
        vmap = vsvc.load_voucher_map(self.conn)
        return qsvc.build_chain_view(self.rows, vmap, root)

    def test_confirmed_totals_by_company(self):
        view = self.view()
        self.assertEqual(view["confirmed"]["total_onhand"], 480)
        totals = {c["buyer_id"]: c["onhand"] for c in view["confirmed"]["by_company"]}
        self.assertEqual(
            totals,
            {"C01": 100, "C02": 50, "C03": 200, "C04": 0, "C05": 100, "C06": 30},
        )
        self.assertEqual(view["pending"]["txn_count"], 0)

    def test_pending_voucher_propagates_downstream(self):
        vsvc.save_web_voucher(self.conn, {
            "txn_no": "T110", "seller_id": "C01", "buyer_id": "C02", "status": "pending",
        })
        self.conn.commit()
        view = self.view()
        self.assertEqual({d["txn_no"] for d in view["pending"]["rows"]},
                         {"T110", "T111", "T112"})
        self.assertEqual(view["pending"]["total_onhand"], 250)
        self.assertEqual(view["confirmed"]["total_onhand"], 230)

    def test_broken_link_after_correction(self):
        vsvc.save_web_voucher(self.conn, {
            "txn_no": "T121", "seller_id": "C09", "buyer_id": "C06", "status": "posted",
        })
        self.conn.commit()
        view = self.view()
        pending = {d["txn_no"] for d in view["pending"]["rows"]}
        self.assertIn("T121", pending)
        self.assertEqual(view["confirmed"]["total_onhand"], 450)
        t121 = next(d for d in view["details"] if d["txn_no"] == "T121")
        self.assertTrue(any("不衔接" in r for r in t121["reasons"]))

    def test_second_root_unaffected(self):
        vsvc.save_web_voucher(self.conn, {
            "txn_no": "T110", "seller_id": "C01", "buyer_id": "C02", "status": "pending",
        })
        self.conn.commit()
        view = self.view("T200")
        self.assertEqual(view["confirmed"]["total_onhand"], 380)
        self.assertEqual(view["pending"]["txn_count"], 0)

    def test_details_and_totals_same_snapshot(self):
        view = self.view()
        valid_sum = sum(d["qty_onhand"] for d in view["details"] if d["valid"])
        self.assertEqual(valid_sum, view["confirmed"]["total_onhand"])
        company_sum = sum(c["onhand"] for c in view["confirmed"]["by_company"])
        self.assertEqual(company_sum, view["confirmed"]["total_onhand"])

    def test_read_snapshot_isolated_from_concurrent_commit(self):
        """读事务期间另一连接更正凭证并提交，本快照仍见旧的已提交状态。"""
        with db.read_snapshot(self.conn):
            before = vsvc.load_voucher_map(self.conn)["T110"]["status"]
            other = db.connect(os.path.join(self.tmp.name, "t.db"))
            try:
                vsvc.save_web_voucher(other, {
                    "txn_no": "T110", "seller_id": "C01", "buyer_id": "C02",
                    "status": "pending",
                })
                other.commit()
            finally:
                other.close()
            during = vsvc.load_voucher_map(self.conn)["T110"]["status"]
        after = vsvc.load_voucher_map(self.conn)["T110"]["status"]
        self.assertEqual(before, "posted")
        self.assertEqual(during, "posted")   # 快照内不受并发提交影响
        self.assertEqual(after, "pending")   # 快照结束后新查询反映现行底表


class FlaskFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        conn = db.connect(self.db_path)
        seed_conn(conn)
        conn.close()
        self.app = create_app({"DB_PATH": self.db_path, "TESTING": True,
                               "SECRET_KEY": "test"})
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def upload(self, name):
        return self.client.post(
            "/api/inventory/upload",
            data={"inventory_file": (io.BytesIO(sample_bytes(name)), name)},
            content_type="multipart/form-data",
        )

    def test_full_flow(self):
        # 初始查询
        resp = self.client.get("/api/query/T100")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["confirmed"]["total_onhand"], 480)

        # 坏表上传 -> 422，原表不动
        resp = self.upload("inventory_bad_cycle.csv")
        self.assertEqual(resp.status_code, 422)
        self.assertIn("cycle", resp.get_json()["error_kinds"])
        cur = self.client.get("/api/inventory/current").get_json()
        self.assertEqual(cur["table"]["row_count"], 8)

        # 整表替换
        resp = self.upload("inventory_resale_adjust.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["row_count"], 8)
        q = self.client.get("/api/query/T100").get_json()
        self.assertEqual(q["confirmed"]["total_onhand"], 530)

        # 凭证更正 -> 新查询反映现行底表
        resp = self.client.post("/api/vouchers/T110",
                                json={"status": "pending"})
        self.assertEqual(resp.status_code, 200)
        q = self.client.get("/api/query/T100").get_json()
        self.assertEqual(q["confirmed"]["total_onhand"], 280)
        self.assertEqual(q["pending"]["total_onhand"], 250)

        # 页面冒烟
        for path in ("/", "/inventory", "/query?root=T100", "/vouchers"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_healthz(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
