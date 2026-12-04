"""农技示范田试种包重排主业务编排管道：串联 7 个独立子包并维护四维版本同步。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from seedpacket.db_store import AgronomyLedger
from seedpacket.crop_normalizer.service import SeedBatchLexiconService
from seedpacket.variety_books.service import SeedBatchCatalogConflictError, SeedBatchCatalogService
from seedpacket.quarantine_rules.service import SeedBatchRestrictionService
from seedpacket.plot_recall.service import SeedBatchRecallService
from seedpacket.soil_moisture_feed.service import SeedBatchTelemetryService
from seedpacket.seasonal_reranker.service import SeedBatchRankerService
from seedpacket.trial_manifest.service import SeedBatchAuditService, SeedBatchStaleReceiptError
from seedpacket.release_gate.contracts import SeedBatchReleaseEvidence
from seedpacket.release_gate.service import (
    SeedBatchReplayGateService,
    SeedBatchReplayBlockedError,
    sed_build_replay_queries,
)
from seedpacket.seed_loader import load_sed_release_holdout


class VarietyTrialPipeline:
    """负责农技示范田试种包重排的在线检索、暂存发布、回滚、禁售更新与回执核验。"""

    def __init__(self, store: AgronomyLedger) -> None:
        self.sed_store = store
        self.sed_lock = threading.RLock()
        conn = store.connection
        self.sed_lexicon = SeedBatchLexiconService(conn)
        self.sed_catalog = SeedBatchCatalogService(conn)
        self.sed_restriction = SeedBatchRestrictionService(conn)
        self.sed_recall = SeedBatchRecallService()
        self.sed_telemetry = SeedBatchTelemetryService(conn)
        self.sed_ranker = SeedBatchRankerService(conn)
        self.sed_audit = SeedBatchAuditService(conn)
        self.sed_replay_gate = SeedBatchReplayGateService(conn)

    def read_sed_status(self) -> Dict[str, Any]:
        """汇总数据库模式、表记录数、四维世代与熔断状态。"""
        with self.sed_lock:
            editions = self.sed_audit.read_sed_editions()
            return {
                "service": "seedpacket",
                "title": "农技示范田试种包重排",
                "mode": "diversity",
                "db_path": str(self.sed_store.sed_db_path),
                "journal_mode": self.sed_store.read_sed_journal_mode(),
                "editions": editions.serialize_sed_editions(),
                "active_schema": self.sed_telemetry.active_sed_schema(),
                "breaker_tripped": self.sed_ranker.is_sed_breaker_tripped(),
                "counts": self.sed_store.fetch_sed_counts(),
            }

    def execute_sed_query(
        self,
        query_text: str,
        at: str = "2026-12-02T10:00:00Z",
        zone: str = "",
        limit: int = 5,
        user_id: Optional[str] = None,
        subject_id: str = "",
        layer: str = "",
        history: Optional[Sequence[str]] = None,
        export_receipt_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """执行从词典解析、禁售过滤、双路召回、双时点遥测到重排与回执签发的完整链路。"""
        with self.sed_lock:
            parsed = self.sed_lexicon.parse_sed_request(
                query_text,
                at,
                history,
            )
            items = self.sed_catalog.list_sed_items()
            cat_gen = self.sed_catalog.current_sed_cat_gen()
            visibility = self.sed_restriction.evaluate_sed_items(
                items,
                at,
                user_id,
            )
            recall_res = self.sed_recall.retrieve_sed_candidates(
                parsed,
                items,
                visibility,
                zone,
            )
            bundle = self.sed_telemetry.resolve_sed_bundle(items, at)
            plan = self.sed_ranker.rank_sed_candidates(
                recall_res,
                items,
                bundle,
                limit,
                subject_id,
                layer,
                at,
            )
            slip = self.sed_audit.issue_sed_receipt(
                parsed,
                visibility,
                plan,
                cat_gen,
                bundle.sed_tel_gen,
                at,
                export_receipt_path,
            )
            plan_data = plan.serialize_sed_plan()
            return {
                "service": "seedpacket",
                "evaluated_at": at,
                "outcome_code": plan_data["outcome_code"],
                "recommended_varieties": plan_data["recommended_varieties"],
                "quota_allocation": plan_data["quota_allocation"],
                "experiment_arm": plan_data["experiment_arm"],
                "breaker_tripped": plan_data["breaker_tripped"],
                "breaker_reason": plan_data["breaker_reason"],
                "grounded_answer": plan_data["grounded_answer"],
                "query_analysis": parsed.serialize_sed_query(),
                "visibility": visibility.serialize_sed_visibility(),
                "recall": recall_res.serialize_sed_recall(),
                "telemetry": bundle.serialize_sed_bundle(),
                "receipt": slip.serialize_sed_receipt(),
            }

    def upsert_sed_lexicon_rule(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_lexicon.upsert_sed_rule(payload, at)

    def list_sed_lexicon_rules(self) -> List[Dict[str, Any]]:
        with self.sed_lock:
            return [r.serialize_sed_rule() for r in self.sed_lexicon.list_sed_rules()]

    def stage_sed_catalog_batch(
        self,
        batch_id: str,
        rows: Sequence[Dict[str, Any]],
        at: str,
    ) -> Dict[str, Any]:
        with self.sed_lock:
            summary = self.sed_catalog.stage_sed_batch(batch_id, rows, at)
            return summary.serialize_sed_stage()

    def replay_sed_catalog_batch(
        self,
        batch_id: str,
        at: str,
        holdout: Optional[Dict[str, Any]] = None,
        holdout_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """发布前用同一组留样并行回放现行名录与待上线名录，产出判定证据（不签发正式回执）。"""
        with self.sed_lock:
            queries = sed_build_replay_queries(
                holdout if holdout is not None else load_sed_release_holdout(holdout_path)
            )
            evidence = self.sed_replay_gate.evaluate_sed_batch(batch_id, queries, at)
            self.sed_replay_gate.save_sed_evidence(evidence, at)
            return evidence.serialize_sed_evidence()

    def publish_sed_catalog_batch(
        self,
        batch_id: str,
        expected_generation: int,
        at: str,
        holdout: Optional[Dict[str, Any]] = None,
        holdout_path: Optional[Path] = None,
        evidence_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """通过留样回放闸门后按乐观锁签发批次，并在响应中给出判定理由。"""
        with self.sed_lock:
            staged = self.sed_catalog.list_sed_staged_batch(batch_id)
            if not staged:
                raise ValueError(f"SED_EMPTY_STAGE_BATCH: {batch_id}")
            if evidence_id:
                evidence_doc = self.sed_replay_gate.validate_sed_evidence(evidence_id, batch_id, staged)
            else:
                queries = sed_build_replay_queries(
                    holdout if holdout is not None else load_sed_release_holdout(holdout_path)
                )
                evidence = self.sed_replay_gate.evaluate_sed_batch(batch_id, queries, at)
                self.sed_replay_gate.save_sed_evidence(evidence, at)
                evidence_doc = evidence.serialize_sed_evidence()

            decision = self.sed_replay_gate.build_sed_release_decision(evidence_doc, "holdout_replay")
            if not decision["passed"]:
                blocked = SeedBatchReleaseEvidence(
                    sed_evidence_id=str(evidence_doc.get("evidence_id")),
                    sed_batch_id=batch_id,
                    sed_evaluated_at=str(evidence_doc.get("evaluated_at", at)),
                    sed_verdict=str(evidence_doc.get("verdict")),
                    sed_passed=False,
                    sed_reasons=tuple(evidence_doc.get("reasons", [])),
                    sed_editions=dict(evidence_doc.get("editions", {})),
                    sed_batch_digest=str(evidence_doc.get("batch_digest", "")),
                    sed_holdout_digest=str(evidence_doc.get("holdout_digest", "")),
                    sed_holdout_source=str(evidence_doc.get("holdout_source", "custom")),
                )
                raise SeedBatchReplayBlockedError("SED_REPLAY_BLOCKED", blocked)

            def _sed_revalidate(sed_staged: List[Any]) -> None:
                self.sed_replay_gate.validate_sed_evidence(evidence_id or str(evidence_doc["evidence_id"]), batch_id, sed_staged)

            edition = self.sed_catalog.publish_sed_batch(
                batch_id,
                expected_generation,
                at,
                sed_guard=_sed_revalidate,
            )
            payload = edition.serialize_sed_edition()
            payload["release_decision"] = decision
            return payload

    def list_sed_replay_evidence(self, evidence_id: str) -> Dict[str, Any]:
        with self.sed_lock:
            doc = self.sed_replay_gate.load_sed_evidence(evidence_id)
            if doc is None:
                raise ValueError(f"SED_REPLAY_EVIDENCE_MISSING: {evidence_id}")
            return doc

    def restore_sed_catalog_generation(
        self,
        target_generation: int,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.sed_lock:
            edition = self.sed_catalog.restore_sed_generation(target_generation, expected_generation, at)
            return edition.serialize_sed_edition()

    def list_sed_catalog_items(self) -> List[Dict[str, Any]]:
        with self.sed_lock:
            return [it.serialize_sed_item() for it in self.sed_catalog.list_sed_items()]

    def set_sed_restriction(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_restriction.set_sed_restriction(payload, at)

    def upsert_sed_grant(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_restriction.upsert_sed_grant(payload, at)

    def ingest_sed_telemetry(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_telemetry.ingest_sed_point(payload, at)

    def trip_sed_breaker(self, reason: str, at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_ranker.trip_sed_breaker(reason, at)

    def reset_sed_breaker(self, at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_ranker.reset_sed_breaker(at)

    def verify_sed_receipt(self, receipt_id: str) -> Dict[str, Any]:
        with self.sed_lock:
            chk = self.sed_audit.verify_sed_receipt(receipt_id)
            return chk.serialize_sed_check()

    def submit_sed_feedback(self, receipt_id: str, note: str, at: str) -> Dict[str, Any]:
        with self.sed_lock:
            return self.sed_audit.submit_sed_feedback(receipt_id, note, at)


SeedBatchPipelineConflictError = SeedBatchCatalogConflictError
SeedBatchPipelineStaleReceiptError = SeedBatchStaleReceiptError
SeedBatchPipelineReplayBlockedError = SeedBatchReplayBlockedError
