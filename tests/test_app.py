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
from app.formatting import yuan_to_fen  # noqa: E402
from app.services import recon, tree as tree_svc, versions as version_svc, vouchers as voucher_svc  # noqa: E402

SAMPLES = os.path.join(ROOT, "samples")


def sample_bytes(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as fh:
        return fh.read()


V1_NODES, V1_ERRORS = tree_svc.parse_tree_csv(sample_bytes("org_tree_v1.csv"))
V2_NODES, _ = tree_svc.parse_tree_csv(sample_bytes("org_tree_v2_adjust.csv"))
VOUCHER_ROWS, VOUCHER_ERRORS = tree_svc.parse_voucher_csv(sample_bytes("vouchers_2026-11.csv"))


class TreeLogicTests(unittest.TestCase):
    def test_sample_files_parse_cleanly(self):
        self.assertEqual(V1_ERRORS, [])
        self.assertEqual(VOUCHER_ERRORS, [])
        self.assertEqual(len(V1_NODES), 14)
        self.assertEqual(len(VOUCHER_ROWS), 9)

    def test_lca_v1_assignments(self):
        parent = tree_svc.build_parent_map(V1_NODES)
        # T1: C1001(华东销售) vs C1002(华东制造) -> 华东大区 GHD
        self.assertEqual(tree_svc.find_lca(parent, "C1001", "C1002"), "GHD")
        # T3: 华东 vs 华南 -> 集团 G00
        self.assertEqual(tree_svc.find_lca(parent, "C1001", "C2001"), "G00")
        # T5: 同属华东销售中心 -> GHD-S
        self.assertEqual(tree_svc.find_lca(parent, "C1001", "C1004"), "GHD-S")
        # T6: 同属华南制造中心 -> GHN-M
        self.assertEqual(tree_svc.find_lca(parent, "C2002", "C2003"), "GHN-M")

    def test_lca_changes_after_adjustment(self):
        parent_v2 = tree_svc.build_parent_map(V2_NODES)
        # C1002 调到 GHN-M 后，T1 的 LCA 上移到 G00；T4 则落到 GHN-M
        self.assertEqual(tree_svc.find_lca(parent_v2, "C1001", "C1002"), "G00")
        self.assertEqual(tree_svc.find_lca(parent_v2, "C1002", "C2003"), "GHN-M")

    def test_cycle_and_missing_company_validation(self):
        bad_cycle, errs = tree_svc.parse_tree_csv(sample_bytes("org_tree_bad_cycle.csv"))
        errors, _ = tree_svc.validate_tree(bad_cycle, ["C1001", "C1002", "C2003"])
        self.assertTrue(any("环路" in e for e in errors), errors)

        bad_missing, _ = tree_svc.parse_tree_csv(sample_bytes("org_tree_bad_missing_company.csv"))
        errors, _ = tree_svc.validate_tree(bad_missing, ["C2003"])
        self.assertTrue(any("C2003" in e and "保留记账公司" in e for e in errors), errors)

    def test_amount_parsing(self):
        self.assertEqual(tree_svc.parse_amount("12500000"), 12_500_000)
        self.assertEqual(tree_svc.parse_amount("1,250,000"), 1_250_000)
        self.assertIsNone(tree_svc.parse_amount(""))
        self.assertEqual(yuan_to_fen("88000.00"), 8_800_000)
        self.assertEqual(yuan_to_fen("4990.00"), 499_000)
        with self.assertRaises(ValueError):
            yuan_to_fen("1.234")
        with self.assertRaises(tree_svc.AmountParseError):
            tree_svc.parse_amount("abc")

    def test_chinese_headers(self):
        csv_text = "组织编码,组织名称,上级编码\nA,甲,\nB,乙,A\n"
        nodes, errors = tree_svc.parse_tree_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual([n["node_id"] for n in nodes], ["A", "B"])
        self.assertEqual(nodes[1]["parent_id"], "A")
        vcsv = "交易号,卖方公司编码,买方公司编码,卖方金额(分),买方金额(分)\nT1,C1,C2,100,100\n"
        rows, errs = tree_svc.parse_voucher_csv(vcsv)
        self.assertEqual(errs, [])
        self.assertEqual(rows[0]["seller_amount_fen"], 100)


class ReconServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.conn = db.connect(self.db_path)
        db.init_schema(self.conn)
        db.set_meta(self.conn, "period_month", "2026-11")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _seed_v1_with_vouchers(self):
        v1 = version_svc.stage_tree(self.conn, "V1", "org_tree_v1.csv",
                                    sample_bytes("org_tree_v1.csv"))
        self.assertTrue(v1["ok"], v1["errors"])
        version_svc.activate_version(self.conn, v1["version_id"])
        voucher_svc.import_csv_rows(self.conn, VOUCHER_ROWS, "vouchers_2026-11.csv")
        self.conn.commit()
        return v1["version_id"]

    def test_initial_classification_and_rollups(self):
        vid = self._seed_v1_with_vouchers()
        rows = recon.load_vouchers(self.conn)
        txn_rows, rollup = recon.compute_recon(V1_NODES, rows)
        by_no = {r["txn_no"]: r for r in txn_rows}
        self.assertEqual(by_no["TX20261101"]["classify"], recon.ELIGIBLE)
        self.assertEqual(by_no["TX20261101"]["lca_id"], "GHD")
        self.assertEqual(by_no["TX20261106"]["classify"], recon.MISSING)
        self.assertEqual(by_no["TX20261106"]["missing_side"], "buyer")
        self.assertEqual(by_no["TX20261108"]["missing_side"], "seller")
        self.assertEqual(by_no["TX20261107"]["classify"], recon.MISMATCH)
        self.assertEqual(by_no["TX20261107"]["diff_fen"], 1000)
        # G00 本级 = T3 + T4（T7 是不符，不算可抵销）
        self.assertEqual(rollup["G00"]["own_eligible_count"], 2)
        self.assertEqual(rollup["G00"]["own_eligible_fen"], 47_800_000)
        # 全集团可抵销 6 笔 / 79,850,000 分
        summary = recon.summarize(txn_rows)
        self.assertEqual(summary["eligible_count"], 6)
        self.assertEqual(summary["eligible_fen"], 79_850_000)

    def test_supplement_rebuilds_active_tree(self):
        self._seed_v1_with_vouchers()
        # 网页补报 T6 买方
        voucher_svc.save_web_voucher(self.conn, {
            "txn_no": "TX20261106", "txn_date": "2026-11-15",
            "seller_id": "C2002", "buyer_id": "C2003",
            "seller_name": None, "buyer_name": None,
            "seller_amount_fen": 8_800_000, "buyer_amount_fen": 8_800_000,
            "memo": "补报",
        })
        self.conn.commit()
        view = recon.get_org_view(self.conn, 1, "GHN-M")
        self.assertEqual(view["stats"]["own_eligible_count"], 1)
        self.assertEqual(view["stats"]["own_eligible_fen"], 8_800_000)

    def test_failed_switch_keeps_old_tree(self):
        v1_id = self._seed_v1_with_vouchers()
        bad = version_svc.stage_tree(self.conn, "bad", "bad.csv",
                                     sample_bytes("org_tree_bad_cycle.csv"))
        self.conn.commit()
        with self.assertRaises(version_svc.TreeSwitchError):
            version_svc.activate_version(self.conn, bad["version_id"])
        self.conn.rollback()
        active = recon.get_active_version(self.conn)
        self.assertEqual(active["version_id"], v1_id)
        # 原树底表仍可查且数字未变
        view = recon.get_org_view(self.conn, v1_id, "GHD")
        self.assertEqual(view["stats"]["own_eligible_fen"], 12_500_000)

    def test_switch_to_v2_redistributes_levels(self):
        self._seed_v1_with_vouchers()
        v2 = version_svc.stage_tree(self.conn, "V2", "v2.csv",
                                    sample_bytes("org_tree_v2_adjust.csv"))
        self.assertTrue(v2["ok"], v2["errors"])
        result = version_svc.activate_version(self.conn, v2["version_id"])
        self.conn.commit()
        self.assertEqual(result["summary"]["eligible_count"], 6)  # 补报前仍是 6 笔
        g00 = recon.get_org_view(self.conn, v2["version_id"], "G00")
        # V2 下 T4 随 C1002 迁到 GHN-M；G00 本级只有 T1(12.5M，LCA 上移) + T3(32M) = 44.5M
        self.assertEqual(g00["stats"]["own_eligible_fen"], 44_500_000)
        gnm = recon.get_org_view(self.conn, v2["version_id"], "GHN-M")
        self.assertEqual(gnm["stats"]["own_eligible_fen"], 15_800_000)  # 仅 T4

    def test_csv_merge_semantics(self):
        self._seed_v1_with_vouchers()
        rows, errs = tree_svc.parse_voucher_csv(sample_bytes("vouchers_supplement.csv"))
        self.assertEqual(errs, [])
        result = voucher_svc.import_csv_rows(self.conn, rows, "supplement.csv")
        self.conn.commit()
        self.assertEqual(result["created"], 0)
        # T6 已? 初始未补报 -> 本次补 T6 buyer（updated）；T7 更正（updated）；T8 补 seller（updated）
        self.assertEqual(result["updated"], 3)
        ov = recon.get_org_view(self.conn, 1, "G00")
        # T7 更正后在 G00 本级变为可抵销 500000；T6 在 GHN-M；T8 在 GHD-S
        self.assertEqual(ov["stats"]["own_eligible_fen"], 48_300_000)  # 47.8M + 0.5M


class HttpFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "http.db")
        self.app = create_app({"DB_PATH": self.db_path, "TESTING": True,
                               "SECRET_KEY": "test-secret"})
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _upload(self, path, field, filename, content, label=None):
        data = {field: (io.BytesIO(content), filename)}
        if label is not None:
            data["label"] = label
        return self.client.post(path, data=data, content_type="multipart/form-data")

    def test_full_web_flow(self):
        # 健康检查
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        # 空库看板可打开
        self.assertEqual(self.client.get("/").status_code, 200)
        # 上传 V1 树（HTML 路由，暂存）
        resp = self._upload("/tree/upload", "tree_file", "org_tree_v1.csv",
                           sample_bytes("org_tree_v1.csv"), label="V1")
        self.assertEqual(resp.status_code, 302)
        # 版本列表能看到待生效版本
        page = self.client.get("/tree/versions").get_data(as_text=True)
        self.assertIn("V1", page)
        # 直接用 API 生效 V1（找版本号）
        versions = self.client.get("/api/versions").get_json()["versions"]
        v1_id = [v["version_id"] for v in versions if v["label"] == "V1"][0]
        resp = self.client.post(f"/api/tree/activate/{v1_id}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        # 上传初始凭证
        resp = self._upload("/vouchers/upload", "voucher_file", "vouchers_2026-11.csv",
                           sample_bytes("vouchers_2026-11.csv"))
        self.assertEqual(resp.status_code, 302)
        ov = self.client.get("/api/overview").get_json()
        self.assertEqual(ov["eligible_count"], 6)
        # 网页补报 T6（元）
        resp = self.client.post("/vouchers/save", data={
            "txn_no": "TX20261106", "txn_date": "2026-11-15",
            "seller_id": "C2002", "buyer_id": "C2003",
            "seller_amount_yuan": "88000.00", "buyer_amount_yuan": "88000.00",
        })
        self.assertEqual(resp.status_code, 302)
        ov = self.client.get("/api/overview").get_json()
        self.assertEqual(ov["eligible_count"], 7)
        # 上传坏树并尝试生效 -> 422，原树不变
        resp = self._upload("/api/tree/upload", "tree_file", "bad.csv",
                            sample_bytes("org_tree_bad_cycle.csv"), label="bad")
        self.assertEqual(resp.status_code, 422)
        bad_id = resp.get_json()["version_id"]
        resp = self.client.post(f"/api/tree/activate/{bad_id}")
        self.assertEqual(resp.status_code, 422)
        ov = self.client.get("/api/overview").get_json()
        self.assertEqual(ov["active_version"]["version_id"], v1_id)
        # 上传并生效 V2
        resp = self._upload("/api/tree/upload", "tree_file", "v2.csv",
                            sample_bytes("org_tree_v2_adjust.csv"), label="V2")
        self.assertEqual(resp.status_code, 200)
        v2_id = resp.get_json()["version_id"]
        resp = self.client.post(f"/api/tree/activate/{v2_id}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        g00 = self.client.get(f"/api/org/G00?v={v2_id}").get_json()
        self.assertEqual(g00["stats"]["own_eligible_fen"], 44_500_000)
        # 页面渲染
        for path in ["/", "/tree", "/tree/versions", "/org/G00", "/org/GHN-M",
                     "/vouchers", "/vouchers/TX20261106/edit", f"/org/G00?v={v1_id}"]:
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code}: {r.data[:200]}")
        # 404
        self.assertEqual(self.client.get("/org/NOPE").status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
