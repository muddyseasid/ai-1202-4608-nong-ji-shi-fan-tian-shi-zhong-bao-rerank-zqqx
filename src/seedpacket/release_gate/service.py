"""试种名录发布前留样回放闸门服务：并行回放现行与待上线名录并给出发布判定。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from seedpacket.crop_normalizer.contracts import SeedBatchParsedQuery
from seedpacket.crop_normalizer.service import SeedBatchLexiconService
from seedpacket.plot_recall.contracts import SeedBatchRecallResult
from seedpacket.plot_recall.service import SeedBatchRecallService
from seedpacket.quarantine_rules.service import SeedBatchRestrictionService
from seedpacket.release_gate.contracts import (
    REPLAY_AUTHORITY,
    REPLAY_SCHEMA,
    SeedBatchQueryComparison,
    SeedBatchReleaseEvidence,
    SeedBatchReplayQuery,
    SeedBatchReplayView,
)
from seedpacket.release_gate.replay import (
    sed_build_comparison,
    sed_family_set,
    sed_has_blocking,
    sed_merge_reasons,
)
from seedpacket.seasonal_reranker.service import SeedBatchRankerService
from seedpacket.soil_moisture_feed.service import SeedBatchTelemetryService
from seedpacket.trial_manifest.contracts import SeedBatchEditionVector
from seedpacket.trial_manifest.service import SeedBatchAuditService
from seedpacket.variety_books.contracts import SeedBatchCatalogItem
from seedpacket.variety_books.service import SeedBatchCatalogConflictError, SeedBatchCatalogService

EVIDENCE_VERDICT_PASS = "SED_REPLAY_PASS"
EVIDENCE_VERDICT_BLOCK = "SED_REPLAY_BLOCK"


class SeedBatchReplayEvidenceMissingError(SeedBatchCatalogConflictError):
    """发布时引用了不存在或不属于本批次的回放结论。"""


class SeedBatchReplayEvidenceStaleError(SeedBatchCatalogConflictError):
    """回放结论绑定的世代已漂移（如检疫规则更新），必须重算。"""


class SeedBatchReplayBlockedError(SeedBatchCatalogConflictError):
    """留样回放判定为不可上线，发布入口拦截。"""

    def __init__(self, sed_message: str, sed_evidence: SeedBatchReleaseEvidence) -> None:
        super().__init__(sed_message)
        self.sed_evidence = sed_evidence

    @property
    def sed_replay_payload(self) -> Dict[str, Any]:
        return self.sed_evidence.serialize_sed_evidence()


def _sed_canonical_json(sed_obj: Any) -> str:
    return json.dumps(sed_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sed_batch_digest(sed_batch_id: str, sed_items: Sequence[SeedBatchCatalogItem]) -> str:
    """待上线批次的稳定摘要，用于把回放结论绑定到具体内容。"""
    sed_body = _sed_canonical_json(
        {
            "batch_id": sed_batch_id,
            "items": [it.serialize_sed_item() for it in sorted(sed_items, key=lambda x: x.seed_id)],
        }
    )
    return hashlib.sha256(sed_body.encode("utf-8")).hexdigest()[:24]


def sed_holdout_digest(sed_queries: Sequence[SeedBatchReplayQuery]) -> str:
    sed_body = _sed_canonical_json([q.serialize_sed_query() for q in sorted(sed_queries, key=lambda q: q.sed_replay_id)])
    return hashlib.sha256(sed_body.encode("utf-8")).hexdigest()[:24]


def sed_build_replay_queries(
    sed_payload: Optional[Dict[str, Any]] = None,
) -> List[SeedBatchReplayQuery]:
    """把留样 JSON（queries 数组或纯查询数组）解析为回放查询对象。"""
    if not sed_payload:
        return []
    if isinstance(sed_payload, list):
        sed_raw = sed_payload
    else:
        sed_raw = sed_payload.get("queries", [])
    sed_out: List[SeedBatchReplayQuery] = []
    for sed_idx, sed_rec in enumerate(sed_raw):
        if not isinstance(sed_rec, dict):
            continue
        sed_text = str(sed_rec.get("text", sed_rec.get("query", "")))
        if not sed_text.strip():
            continue
        sed_qid = str(sed_rec.get("query_id", sed_rec.get("id", f"SED-H{sed_idx + 1:02d}"))).strip()
        sed_hist = sed_rec.get("history", [])
        sed_out.append(
            SeedBatchReplayQuery(
                sed_replay_id=sed_qid or f"SED-H{sed_idx + 1:02d}",
                sed_text=sed_text,
                sed_at=str(sed_rec.get("at", "2026-12-02T10:00:00Z")),
                sed_zone=str(sed_rec.get("zone", "")),
                sed_limit=max(1, int(sed_rec.get("limit", 5))),
                sed_user_id=str(sed_rec.get("user_id", "") or ""),
                sed_subject_id=str(sed_rec.get("subject_id", "") or ""),
                sed_layer=str(sed_rec.get("layer", "") or ""),
                sed_history=tuple(str(x) for x in sed_hist) if isinstance(sed_hist, list) else (),
            )
        )
    return sed_out


def sed_overlay_candidate_catalog(
    sed_current: Sequence[SeedBatchCatalogItem],
    sed_staged: Sequence[SeedBatchCatalogItem],
) -> List[SeedBatchCatalogItem]:
    """按发布语义（按 seed_id 覆盖并追加）构造待上线名录的内存视图，不落库。"""
    sed_merged: Dict[str, SeedBatchCatalogItem] = {it.seed_id: it for it in sed_current}
    for sed_row in sed_staged:
        sed_merged[sed_row.seed_id] = sed_row
    return [sed_merged[sid] for sid in sorted(sed_merged)]


class SeedBatchReplayGateService:
    """对同一组留样查询并行回放现行名录与待上线名录，产出可审计的发布判定证据。"""

    def __init__(self, sed_conn: sqlite3.Connection) -> None:
        self._sed_conn = sed_conn
        self._sed_lexicon = SeedBatchLexiconService(sed_conn)
        self._sed_catalog = SeedBatchCatalogService(sed_conn)
        self._sed_restriction = SeedBatchRestrictionService(sed_conn)
        self._sed_recall = SeedBatchRecallService()
        self._sed_telemetry = SeedBatchTelemetryService(sed_conn)
        self._sed_ranker = SeedBatchRankerService(sed_conn)
        self._sed_audit = SeedBatchAuditService(sed_conn)

    # ---- 回放观测 ---------------------------------------------------------
    def _sed_observe(self, sed_items: Sequence[SeedBatchCatalogItem], sed_query: SeedBatchReplayQuery) -> SeedBatchReplayView:
        sed_parsed: SeedBatchParsedQuery = self._sed_lexicon.parse_sed_request(
            sed_query.sed_text, sed_query.sed_at, sed_query.sed_history
        )
        sed_vis = self._sed_restriction.evaluate_sed_items(
            sed_items, sed_query.sed_at, sed_query.sed_user_id or None
        )
        sed_rec: SeedBatchRecallResult = self._sed_recall.retrieve_sed_candidates(
            sed_parsed, sed_items, sed_vis, sed_query.sed_zone
        )
        sed_bundle = self._sed_telemetry.resolve_sed_bundle(sed_items, sed_query.sed_at)
        sed_plan = self._sed_ranker.rank_sed_candidates(
            sed_rec,
            sed_items,
            sed_bundle,
            sed_query.sed_limit,
            sed_query.sed_subject_id,
            sed_query.sed_layer,
            sed_query.sed_at,
        )
        sed_families = sed_family_set(e.crop_family for e in sed_plan.sed_entries)
        return SeedBatchReplayView(
            sed_outcome_code=sed_plan.sed_outcome_code,
            sed_recall_ids=tuple(h.seed_id for h in sed_rec.sed_hits),
            sed_result_ids=tuple(e.seed_id for e in sed_plan.sed_entries),
            sed_families=tuple(sed_families),
        )

    # ---- 判定 -------------------------------------------------------------
    def evaluate_sed_batch(
        self,
        sed_batch_id: str,
        sed_queries: Sequence[SeedBatchReplayQuery],
        sed_at: str,
    ) -> SeedBatchReleaseEvidence:
        """回放一个暂存批次；不写入正式试种回执，仅产出发布判定证据。"""
        sed_staged = self._sed_catalog.list_sed_staged_batch(sed_batch_id)
        if not sed_staged:
            raise ValueError(f"SED_EMPTY_STAGE_BATCH: {sed_batch_id}")
        if not sed_queries:
            raise ValueError("SED_EMPTY_HOLDOUT_QUERIES")
        sed_current = self._sed_catalog.list_sed_items()
        sed_candidate = sed_overlay_candidate_catalog(sed_current, sed_staged)
        sed_comparisons: List[SeedBatchQueryComparison] = []
        for sed_q in sed_queries:
            sed_base = self._sed_observe(sed_current, sed_q)
            sed_pend = self._sed_observe(sed_candidate, sed_q)
            sed_comparisons.append(sed_build_comparison(sed_q, sed_base, sed_pend))
        sed_reasons = sed_merge_reasons(sed_comparisons)
        sed_passed = not sed_has_blocking(sed_reasons)
        sed_editions = self._sed_audit.read_sed_editions()
        sed_bdig = sed_batch_digest(sed_batch_id, sed_staged)
        sed_hdig = sed_holdout_digest(sed_queries)
        sed_verdict = EVIDENCE_VERDICT_PASS if sed_passed else EVIDENCE_VERDICT_BLOCK
        sed_eid = self._sed_build_evidence_id(sed_batch_id, sed_bdig, sed_hdig, sed_editions, sed_verdict)
        return SeedBatchReleaseEvidence(
            sed_evidence_id=sed_eid,
            sed_batch_id=sed_batch_id,
            sed_evaluated_at=sed_at,
            sed_verdict=sed_verdict,
            sed_passed=sed_passed,
            sed_reasons=sed_reasons,
            sed_editions=sed_editions.serialize_sed_editions(),
            sed_batch_digest=sed_bdig,
            sed_holdout_digest=sed_hdig,
            sed_holdout_source="custom",
            sed_comparisons=tuple(sed_comparisons),
        )

    @staticmethod
    def _sed_build_evidence_id(
        sed_batch_id: str,
        sed_bdig: str,
        sed_hdig: str,
        sed_editions: SeedBatchEditionVector,
        sed_verdict: str,
    ) -> str:
        sed_seed = _sed_canonical_json(
            {
                "batch_id": sed_batch_id,
                "batch_digest": sed_bdig,
                "holdout_digest": sed_hdig,
                "editions": sed_editions.serialize_sed_editions(),
                "verdict": sed_verdict,
                "schema": REPLAY_SCHEMA,
                "authority": REPLAY_AUTHORITY,
            }
        )
        return "SRE-" + hashlib.sha256(sed_seed.encode("utf-8")).hexdigest()[:12].upper()

    # ---- 证据持久化与校验 -------------------------------------------------
    def save_sed_evidence(self, sed_ev: SeedBatchReleaseEvidence, sed_at: str) -> None:
        sed_doc = sed_ev.serialize_sed_evidence()
        sed_key = f"sed_replay_evidence:{sed_ev.sed_evidence_id}"
        with self._sed_conn:
            self._sed_conn.execute(
                "INSERT INTO sed_runtime_state (sed_state_key, sed_state_json, sed_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(sed_state_key) DO UPDATE SET sed_state_json=excluded.sed_state_json, sed_updated_at=excluded.sed_updated_at",
                (sed_key, json.dumps(sed_doc, ensure_ascii=False, sort_keys=True), sed_at),
            )

    def load_sed_evidence(self, sed_evidence_id: str) -> Optional[Dict[str, Any]]:
        sed_row = self._sed_conn.execute(
            "SELECT sed_state_json FROM sed_runtime_state WHERE sed_state_key = ?",
            (f"sed_replay_evidence:{sed_evidence_id}",),
        ).fetchone()
        if sed_row is None:
            return None
        return json.loads(sed_row[0])

    def validate_sed_evidence(
        self,
        sed_evidence_id: str,
        sed_batch_id: str,
        sed_staged: Sequence[SeedBatchCatalogItem],
    ) -> Dict[str, Any]:
        """发布入口校验：证据存在、属于该批、批次内容未变且世代未漂移。"""
        sed_doc = self.load_sed_evidence(sed_evidence_id)
        if sed_doc is None:
            raise SeedBatchReplayEvidenceMissingError(
                f"SED_REPLAY_EVIDENCE_MISSING: {sed_evidence_id}"
            )
        if str(sed_doc.get("batch_id")) != sed_batch_id:
            raise SeedBatchReplayEvidenceMissingError(
                f"SED_REPLAY_EVIDENCE_BATCH_MISMATCH: evidence={sed_doc.get('batch_id')} batch={sed_batch_id}"
            )
        if sed_doc.get("batch_digest") != sed_batch_digest(sed_batch_id, sed_staged):
            raise SeedBatchReplayEvidenceStaleError(
                "SED_REPLAY_EVIDENCE_STALE: 批次内容已变更，需重新回放"
            )
        sed_live = self._sed_audit.read_sed_editions().serialize_sed_editions()
        if dict(sed_doc.get("editions", {})) != dict(sed_live):
            sed_changed = sorted(
                k for k in sed_live if dict(sed_doc.get("editions", {})).get(k) != sed_live[k]
            )
            raise SeedBatchReplayEvidenceStaleError(
                "SED_REPLAY_EVIDENCE_STALE: 上游世代已漂移（"
                + ",".join(sed_changed)
                + "），旧回放结论失效，需重新回放后再发布"
            )
        return sed_doc

    def build_sed_release_decision(
        self,
        sed_doc: Dict[str, Any],
        sed_mode: str,
    ) -> Dict[str, Any]:
        """把回放证据压缩为发布响应里的判定理由。"""
        sed_blocking = [r for r in sed_doc.get("reasons", []) if r.get("severity") == "blocking"]
        sed_warnings = [r for r in sed_doc.get("reasons", []) if r.get("severity") == "warning"]
        sed_infos = [r for r in sed_doc.get("reasons", []) if r.get("severity") == "info"]
        return {
            "verdict": sed_doc.get("verdict"),
            "passed": bool(sed_doc.get("passed")),
            "mode": sed_mode,
            "evidence_id": sed_doc.get("evidence_id"),
            "evaluated_at": sed_doc.get("evaluated_at"),
            "query_count": sed_doc.get("query_count", len(sed_doc.get("queries", []))),
            "holdout_digest": sed_doc.get("holdout_digest"),
            "blocking_reasons": sed_blocking,
            "warning_reasons": sed_warnings,
            "info_reasons": sed_infos,
            "formal_receipt_issued": False,
        }
