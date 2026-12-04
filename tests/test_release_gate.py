"""发布前留样回放闸门测试：同一组留样对照现行/待上线名录的召回与重排。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from seedpacket.db_store import AgronomyLedger
from seedpacket.pipeline import (
    SeedBatchPipelineConflictError,
    SeedBatchPipelineReplayBlockedError,
    VarietyTrialPipeline,
)
from seedpacket.release_gate.contracts import SeedBatchReplayQuery
from seedpacket.release_gate.replay import BLOCKING, WARNING, sed_classify_replay_pair
from seedpacket.release_gate.service import SeedBatchReplayGateService
from seedpacket.seed_loader import load_sed_baseline_seed, load_sed_dirty_bundle, load_sed_release_holdout


def _row(item_id: str, title: str, zone: str, code: str, tags: list[str], metric: float = 0.5, score: float = 0.5) -> dict:
    return {
        "item_id": item_id,
        "title": title,
        "zone": zone,
        "code": code,
        "tags": tags,
        "base_metric": metric,
        "base_score": score,
        "exposure_pos": 2,
        "window_start": "2026-01-01T00:00:00Z",
        "window_end": "2027-04-01T00:00:00Z",
    }


class TestReleaseHoldoutRegistry(unittest.TestCase):
    def test_default_holdout_is_nonempty_and_stable(self) -> None:
        payload = load_sed_release_holdout()
        self.assertGreaterEqual(len(payload["queries"]), 3)
        ids = [q.get("query_id") for q in payload["queries"]]
        self.assertTrue(all(ids))


class TestReplayClassification(unittest.TestCase):
    def test_recall_and_result_collapse_are_blocking(self) -> None:
        from seedpacket.release_gate.contracts import SeedBatchReplayView

        base = SeedBatchReplayView("SED_OK", ("A", "B"), ("A", "B"), ("禾本科", "豆科"))
        cand = SeedBatchReplayView("SED_ZERO_RELEVANT_HITS", (), (), ())
        flags, reasons = sed_classify_replay_pair(base, cand)
        self.assertIn("SED_REPLAY_RECALL_COLLAPSE", flags)
        self.assertIn("SED_REPLAY_RESULT_COLLAPSE", flags)
        blocking = [r for r in reasons if r["severity"] == BLOCKING]
        self.assertIn("SED_REPLAY_RECALL_COLLAPSE", {r["code"] for r in blocking})
        self.assertIn("SED_REPLAY_RESULT_COLLAPSE", {r["code"] for r in blocking})

    def test_family_collapse_to_single_family_is_blocking(self) -> None:
        from seedpacket.release_gate.contracts import SeedBatchReplayView

        base = SeedBatchReplayView("SED_OK", ("A", "B", "C"), ("A", "B", "C"), ("禾本科", "豆科", "菊科"))
        cand = SeedBatchReplayView("SED_OK", ("A", "B", "C"), ("A", "B", "C"), ("禾本科",))
        flags, reasons = sed_classify_replay_pair(base, cand)
        self.assertIn("SED_REPLAY_FAMILY_COLLAPSE", flags)
        self.assertEqual(reasons[0]["severity"], BLOCKING)

    def test_empty_query_recovered_is_info_not_blocking(self) -> None:
        from seedpacket.release_gate.contracts import SeedBatchReplayView

        base = SeedBatchReplayView("SED_ZERO_RELEVANT_HITS", (), (), ())
        cand = SeedBatchReplayView("SED_OK", ("A",), ("A",), ("禾本科",))
        flags, reasons = sed_classify_replay_pair(base, cand)
        self.assertIn("SED_REPLAY_EMPTY_QUERY_RECOVERED", flags)
        self.assertFalse(any(r["severity"] == BLOCKING for r in reasons))

    def test_partial_diversity_drop_is_warning_only(self) -> None:
        from seedpacket.release_gate.contracts import SeedBatchReplayView

        base = SeedBatchReplayView("SED_OK", ("A", "B", "C"), ("A", "B", "C"), ("禾本科", "豆科", "菊科"))
        cand = SeedBatchReplayView("SED_OK", ("A", "B", "C"), ("A", "B", "C"), ("禾本科", "豆科"))
        flags, reasons = sed_classify_replay_pair(base, cand)
        self.assertIn("SED_REPLAY_FAMILY_DIVERSITY_DROP", flags)
        self.assertFalse(any(r["severity"] == BLOCKING for r in reasons))
        self.assertTrue(any(r["severity"] == WARNING for r in reasons))


class TestReleaseGatePipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AgronomyLedger(Path(self._tmp.name) / "seedpacket.sqlite3")
        load_sed_baseline_seed(self.store.connection)
        self.pipe = VarietyTrialPipeline(self.store)
        self.gate = SeedBatchReplayGateService(self.store.connection)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _stage(self, batch_id: str, rows: list[dict]) -> None:
        self.pipe.stage_sed_catalog_batch(batch_id, rows, "2026-12-02T11:00:00Z")

    def test_replay_passes_healthy_batch_and_issues_no_formal_receipt(self) -> None:
        bundle = load_sed_dirty_bundle()
        self._stage("b-ok", bundle["stage_valid_rows"])
        ev = self.pipe.replay_sed_catalog_batch("b-ok", "2026-12-02T11:00:00Z")
        self.assertEqual(ev["verdict"], "SED_REPLAY_PASS")
        self.assertTrue(ev["passed"])
        self.assertEqual(ev["authority"], "replay_only")
        self.assertFalse(ev["formal_receipt_issued"])
        self.assertIsNone(ev["receipt_id"])
        self.assertEqual(ev["query_count"], len(load_sed_release_holdout()["queries"]))
        # 回放不得在正式回执台账留下记录
        receipts = self.store.connection.execute("SELECT COUNT(1) FROM sed_issued_receipts").fetchone()
        self.assertEqual(int(receipts[0]), 0)

    def test_replay_compares_same_queries_on_both_catalogs(self) -> None:
        self._stage("b-cmp", [_row("SED-807", "耐旱春播谷子试种包 禾本科M3", "谷子科组", "ML-DRT-03", ["耐旱", "春播", "示范田", "谷子"])])
        holdout = {"queries": [{"query_id": "H1", "text": "谷子", "at": "2026-12-02T10:00:00Z"}]}
        ev = self.pipe.replay_sed_catalog_batch("b-cmp", "2026-12-02T11:00:00Z", holdout=holdout)
        q = ev["queries"][0]
        self.assertEqual(q["query"]["query_id"], "H1")
        self.assertNotIn("SED-807", q["current_catalog"]["result_ids"])
        self.assertIn("SED-807", q["pending_catalog"]["result_ids"])
        self.assertIn("SED_REPLAY_EMPTY_QUERY_RECOVERED", q["flags"])

    def test_publish_blocks_on_result_collapse(self) -> None:
        self._stage(
            "b-collapse",
            [
                _row("SED-801", "水稻育秧盘 禾本科X1", "禾本科", "RC-01", ["水稻", "育秧"], metric=0.1, score=0.1),
                _row("SED-802", "水稻育秧盘 禾本科X2", "禾本科", "RC-02", ["水稻", "育秧"], metric=0.1, score=0.1),
                _row("SED-803", "水稻育秧盘 禾本科X3", "禾本科", "RC-03", ["水稻", "育秧"], metric=0.1, score=0.1),
                _row("SED-804", "水稻育秧盘 禾本科X4", "禾本科", "RC-04", ["水稻", "育秧"], metric=0.1, score=0.1),
                _row("SED-806", "水稻育秧盘 禾本科X6", "禾本科", "RC-06", ["水稻", "育秧"], metric=0.1, score=0.1),
            ],
        )
        with self.assertRaises(SeedBatchPipelineReplayBlockedError) as ctx:
            self.pipe.publish_sed_catalog_batch("b-collapse", 1, "2026-12-02T11:05:00Z")
        payload = ctx.exception.sed_replay_payload
        self.assertEqual(payload["status"], "SED_REPLAY_BLOCK")
        codes = {r["code"] for r in payload["blocking_reasons"]}
        self.assertIn("SED_REPLAY_RESULT_COLLAPSE", codes)
        self.assertIn("SED_REPLAY_RECALL_COLLAPSE", codes)
        # 拦截后目录世代不得推进
        self.assertEqual(self.gate._sed_catalog.current_sed_cat_gen(), 1)

    def test_publish_blocks_on_family_collapse(self) -> None:
        self._stage(
            "b-family",
            [
                _row("SED-803", "高蛋白耐旱春播大豆试种包 禾本科B1", "禾本科", "SB-DRT-01", ["耐旱", "春播", "示范田", "大豆", "间作"]),
                _row("SED-804", "耐盐碱春播油葵试种包 禾本科C1", "禾本科", "SF-DRT-01", ["耐旱", "春播", "示范田", "油葵"]),
                _row("SED-806", "早熟抗赤霉病春小麦 禾本科W1", "禾本科", "WH-RES-01", ["早熟抗赤霉病春小麦", "春播", "抗病"]),
            ],
        )
        with self.assertRaises(SeedBatchPipelineReplayBlockedError) as ctx:
            self.pipe.publish_sed_catalog_batch("b-family", 1, "2026-12-02T11:05:00Z")
        codes = {r["code"] for r in ctx.exception.sed_replay_payload["blocking_reasons"]}
        self.assertIn("SED_REPLAY_FAMILY_COLLAPSE", codes)

    def test_stale_replay_after_quarantine_update_must_recompute(self) -> None:
        bundle = load_sed_dirty_bundle()
        self._stage("b-stale", bundle["stage_valid_rows"])
        holdout = {"queries": [{"query_id": "H1", "text": "耐旱春玉米包 示范田", "at": "2026-12-02T10:00:00Z"}]}
        ev = self.pipe.replay_sed_catalog_batch("b-stale", "2026-12-02T11:00:00Z", holdout=holdout)
        self.assertEqual(ev["verdict"], "SED_REPLAY_PASS")

        self.pipe.set_sed_restriction(
            {
                "item_id": "SED-801",
                "reason": "SED_LATE_QUARANTINE",
                "win_start": "2026-01-01T00:00:00Z",
                "win_end": "2027-01-01T00:00:00Z",
                "suspended": True,
            },
            "2026-12-02T11:02:00Z",
        )
        with self.assertRaises(SeedBatchPipelineConflictError) as ctx:
            self.pipe.publish_sed_catalog_batch(
                "b-stale", 1, "2026-12-02T11:05:00Z", evidence_id=ev["evidence_id"]
            )
        self.assertIn("SED_REPLAY_EVIDENCE_STALE", str(ctx.exception))

        ev2 = self.pipe.replay_sed_catalog_batch("b-stale", "2026-12-02T11:06:00Z", holdout=holdout)
        self.assertEqual(ev2["editions"]["restriction"], 2)
        pub = self.pipe.publish_sed_catalog_batch(
            "b-stale", 1, "2026-12-02T11:07:00Z", evidence_id=ev2["evidence_id"]
        )
        self.assertEqual(pub["generation"], 2)
        self.assertEqual(pub["release_decision"]["verdict"], "SED_REPLAY_PASS")

    def test_replay_evidence_bound_to_batch_content(self) -> None:
        bundle = load_sed_dirty_bundle()
        self._stage("b-drift", bundle["stage_valid_rows"])
        ev = self.pipe.replay_sed_catalog_batch("b-drift", "2026-12-02T11:00:00Z")
        # 批次内容变更后，旧证据应失效
        self._stage("b-drift", [_row("SED-807", "耐旱春播谷子试装包 禾本科M3", "谷子科组", "ML-DRT-03", ["耐旱", "春播", "示范田", "谷子"], metric=0.8)])
        with self.assertRaises(SeedBatchPipelineConflictError) as ctx:
            self.pipe.publish_sed_catalog_batch(
                "b-drift", 1, "2026-12-02T11:05:00Z", evidence_id=ev["evidence_id"]
            )
        self.assertIn("SED_REPLAY_EVIDENCE_STALE", str(ctx.exception))

    def test_publish_response_carries_release_decision(self) -> None:
        bundle = load_sed_dirty_bundle()
        self._stage("b-decision", bundle["stage_valid_rows"])
        ev = self.pipe.replay_sed_catalog_batch("b-decision", "2026-12-02T11:00:00Z")
        pub = self.pipe.publish_sed_catalog_batch(
            "b-decision", 1, "2026-12-02T11:05:00Z", evidence_id=ev["evidence_id"]
        )
        decision = pub["release_decision"]
        self.assertEqual(decision["mode"], "holdout_replay")
        self.assertEqual(decision["evidence_id"], ev["evidence_id"])
        self.assertEqual(decision["verdict"], "SED_REPLAY_PASS")
        self.assertEqual(decision["query_count"], len(load_sed_release_holdout()["queries"]))
        self.assertFalse(decision["formal_receipt_issued"])

    def test_replay_does_not_depend_on_holdout_order(self) -> None:
        bundle = load_sed_dirty_bundle()
        self._stage("b-order", bundle["stage_valid_rows"])
        q = [
            SeedBatchReplayQuery("Q1", "耐旱春玉米包 示范田", "2026-12-02T10:00:00Z"),
            SeedBatchReplayQuery("Q2", "海水养殖海带育苗筏", "2026-12-02T10:00:00Z"),
        ]
        a = self.gate.evaluate_sed_batch("b-order", q, "2026-12-02T11:00:00Z")
        b = self.gate.evaluate_sed_batch("b-order", list(reversed(q)), "2026-12-02T11:00:00Z")
        self.assertEqual(a.sed_holdout_digest, b.sed_holdout_digest)


if __name__ == "__main__":
    unittest.main()
