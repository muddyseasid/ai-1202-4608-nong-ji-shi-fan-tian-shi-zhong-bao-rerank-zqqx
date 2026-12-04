"""试种名录发布前留样回放闸门的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

REPLAY_AUTHORITY = "replay_only"
REPLAY_SCHEMA = "sed-replay-v1"


@dataclass(frozen=True)
class SeedBatchReplayQuery:
    """一条留样查询；同一查询会分别对现行名录与待上线名录回放。"""

    sed_replay_id: str
    sed_text: str
    sed_at: str
    sed_zone: str = ""
    sed_limit: int = 5
    sed_user_id: str = ""
    sed_subject_id: str = ""
    sed_layer: str = ""
    sed_history: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_sed_query(self) -> Dict[str, Any]:
        return {
            "query_id": self.sed_replay_id,
            "text": self.sed_text,
            "at": self.sed_at,
            "zone": self.sed_zone,
            "limit": self.sed_limit,
            "user_id": self.sed_user_id,
            "subject_id": self.sed_subject_id,
            "layer": self.sed_layer,
            "history": list(self.sed_history),
        }


@dataclass(frozen=True)
class SeedBatchReplayView:
    """单一名录（现行或待上线）对某条留样查询的回放观测。"""

    sed_outcome_code: str
    sed_recall_ids: Tuple[str, ...] = field(default_factory=tuple)
    sed_result_ids: Tuple[str, ...] = field(default_factory=tuple)
    sed_families: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_sed_view(self) -> Dict[str, Any]:
        return {
            "outcome_code": self.sed_outcome_code,
            "recall_count": len(self.sed_recall_ids),
            "recall_ids": list(self.sed_recall_ids),
            "result_count": len(self.sed_result_ids),
            "result_ids": list(self.sed_result_ids),
            "families": list(self.sed_families),
            "family_count": len(self.sed_families),
        }


@dataclass(frozen=True)
class SeedBatchQueryComparison:
    """同一留样查询在现行/待上线两份名录上的召回与重排对照。"""

    sed_query: SeedBatchReplayQuery
    sed_baseline: SeedBatchReplayView
    sed_candidate: SeedBatchReplayView
    sed_flags: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_sed_comparison(self) -> Dict[str, Any]:
        base_set = set(self.sed_baseline.sed_recall_ids)
        cand_set = set(self.sed_candidate.sed_recall_ids)
        return {
            "query": self.sed_query.serialize_sed_query(),
            "current_catalog": self.sed_baseline.serialize_sed_view(),
            "pending_catalog": self.sed_candidate.serialize_sed_view(),
            "recall_delta": len(cand_set) - len(base_set),
            "result_delta": len(self.sed_candidate.sed_result_ids) - len(self.sed_baseline.sed_result_ids),
            "family_delta": len(self.sed_candidate.sed_families) - len(self.sed_baseline.sed_families),
            "dropped_recall_ids": sorted(base_set - cand_set),
            "added_recall_ids": sorted(cand_set - base_set),
            "flags": list(self.sed_flags),
        }


@dataclass(frozen=True)
class SeedBatchReleaseEvidence:
    """留样回放判定证据：仅用于发布闸门，不是正式试种回执。"""

    sed_evidence_id: str
    sed_batch_id: str
    sed_evaluated_at: str
    sed_verdict: str
    sed_passed: bool
    sed_reasons: Tuple[Dict[str, Any], ...]
    sed_editions: Dict[str, int]
    sed_batch_digest: str
    sed_holdout_digest: str
    sed_holdout_source: str
    sed_comparisons: Tuple[SeedBatchQueryComparison, ...] = field(default_factory=tuple)

    def serialize_sed_evidence(self) -> Dict[str, Any]:
        blocking = [r for r in self.sed_reasons if r.get("severity") == "blocking"]
        return {
            "schema": REPLAY_SCHEMA,
            "authority": REPLAY_AUTHORITY,
            "formal_receipt_issued": False,
            "receipt_id": None,
            "evidence_id": self.sed_evidence_id,
            "batch_id": self.sed_batch_id,
            "evaluated_at": self.sed_evaluated_at,
            "verdict": self.sed_verdict,
            "status": "SED_REPLAY_PASS" if self.sed_passed else "SED_REPLAY_BLOCK",
            "passed": self.sed_passed,
            "can_publish": self.sed_passed,
            "reasons": [dict(r) for r in self.sed_reasons],
            "blocking_reasons": [dict(r) for r in blocking],
            "editions": dict(self.sed_editions),
            "batch_digest": self.sed_batch_digest,
            "holdout_digest": self.sed_holdout_digest,
            "holdout_source": self.sed_holdout_source,
            "query_count": len(self.sed_comparisons),
            "queries": [c.serialize_sed_comparison() for c in self.sed_comparisons],
        }
