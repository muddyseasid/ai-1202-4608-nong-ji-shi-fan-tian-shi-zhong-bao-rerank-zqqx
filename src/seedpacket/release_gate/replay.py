"""留样回放的领域判定：同一查询在现行/待上线名录上的召回与重排对照规则。"""

from __future__ import annotations

from typing import Iterable, List, Sequence, Tuple

from seedpacket.release_gate.contracts import SeedBatchQueryComparison, SeedBatchReplayQuery, SeedBatchReplayView

BLOCKING = "blocking"
WARNING = "warning"
INFO = "info"


def sed_family_set(sed_families: Iterable[str]) -> Tuple[str, ...]:
    return tuple(sorted({f for f in sed_families if f}))


def sed_classify_replay_pair(
    sed_base: SeedBatchReplayView,
    sed_cand: SeedBatchReplayView,
) -> Tuple[Tuple[str, ...], Tuple[dict, ...]]:
    """对照单条留样查询的两份回放观测，返回标记与判定理由。"""
    sed_flags: List[str] = []
    sed_reasons: List[dict] = []
    sed_bn = len(sed_base.sed_result_ids)
    sed_cn = len(sed_cand.sed_result_ids)
    sed_br = len(sed_base.sed_recall_ids)
    sed_cr = len(sed_cand.sed_recall_ids)
    sed_bf = len(sed_base.sed_families)
    sed_cf = len(sed_cand.sed_families)

    where = {"baseline": {"recall": sed_br, "results": sed_bn, "families": sed_bf},
             "candidate": {"recall": sed_cr, "results": sed_cn, "families": sed_cf}}

    if sed_br > 0 and sed_cr == 0:
        sed_flags.append("SED_REPLAY_RECALL_COLLAPSE")
        sed_reasons.append(
            {
                "code": "SED_REPLAY_RECALL_COLLAPSE",
                "severity": BLOCKING,
                "message": "现行名录能召回的留样查询在待上线名录上召回为空，疑为召回通道退化。",
                "counts": where,
            }
        )
    if sed_bn > 0 and sed_cn == 0:
        sed_flags.append("SED_REPLAY_RESULT_COLLAPSE")
        sed_reasons.append(
            {
                "code": "SED_REPLAY_RESULT_COLLAPSE",
                "severity": BLOCKING,
                "message": "原本有匹配品种的留样查询在待上线名录上变成空单，发布入口必须拦下该批。",
                "counts": where,
            }
        )
    if sed_bf >= 2 and sed_cf == 1:
        sed_flags.append("SED_REPLAY_FAMILY_COLLAPSE")
        sed_reasons.append(
            {
                "code": "SED_REPLAY_FAMILY_COLLAPSE",
                "severity": BLOCKING,
                "message": "待上线名录的排序结果退化到只剩一个科属，轮作选择不足。",
                "counts": where,
            }
        )
    elif sed_cf < sed_bf:
        sed_flags.append("SED_REPLAY_FAMILY_DIVERSITY_DROP")
        sed_reasons.append(
            {
                "code": "SED_REPLAY_FAMILY_DIVERSITY_DROP",
                "severity": WARNING,
                "message": "待上线名录的科属覆盖较现行名录收窄，请复核配额分配。",
                "counts": where,
            }
        )
    if sed_br == 0 and sed_cr > 0:
        sed_flags.append("SED_REPLAY_EMPTY_QUERY_RECOVERED")
        sed_reasons.append(
            {
                "code": "SED_REPLAY_EMPTY_QUERY_RECOVERED",
                "severity": INFO,
                "message": "空召回留样在待上线名录上能重新找回品种（回暖，不拦截）。",
                "counts": where,
            }
        )
    if sed_bn > 0 and sed_cn > 0 and sed_cn < sed_bn:
        sed_flags.append("SED_REPLAY_RESULT_COUNT_DROP")
        sed_reasons.append(
            {
                "code": "SED_REPLAY_RESULT_COUNT_DROP",
                "severity": WARNING,
                "message": "待上线名录的推荐条数较现行名录减少，但未降至空单。",
                "counts": where,
            }
        )
    return tuple(sed_flags), tuple(sed_reasons)


def sed_build_comparison(
    sed_query: SeedBatchReplayQuery,
    sed_base: SeedBatchReplayView,
    sed_cand: SeedBatchReplayView,
) -> SeedBatchQueryComparison:
    sed_flags, _ = sed_classify_replay_pair(sed_base, sed_cand)
    return SeedBatchQueryComparison(
        sed_query=sed_query,
        sed_baseline=sed_base,
        sed_candidate=sed_cand,
        sed_flags=sed_flags,
    )


def sed_merge_reasons(
    sed_comparisons: Sequence[SeedBatchQueryComparison],
) -> Tuple[dict, ...]:
    sed_out: List[dict] = []
    for sed_cmp in sed_comparisons:
        _, sed_rs = sed_classify_replay_pair(sed_cmp.sed_baseline, sed_cmp.sed_candidate)
        for sed_r in sed_rs:
            sed_detailed = dict(sed_r)
            sed_detailed["query_id"] = sed_cmp.sed_query.sed_replay_id
            sed_detailed["query_text"] = sed_cmp.sed_query.sed_text
            sed_out.append(sed_detailed)
    return tuple(sed_out)


def sed_has_blocking(sed_reasons: Sequence[dict]) -> bool:
    return any(str(r.get("severity")) == BLOCKING for r in sed_reasons)
