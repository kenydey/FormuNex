"""审核批 1 簇 A 回归（05-chat #1 拒答门 / #5 封顶逃逸 / #11 notice 误报）。

项 19：insufficient/conflicting 计入拒答分子（阈值不动）；verified=[]
回退引用启发式。项 20：wiki+web 混合按最弱封顶并显式标记 capped_by
（web+KB 不封顶的既定决策保留）；封顶配置钳制 [0, 0.9]。
"""
from types import SimpleNamespace

from app.domain.schemas import Evidence
from app.pipeline.claim_checker import ClaimVerdict, VerifiedClaim
from app.services.chat_claims import _clamped_cap, build_sourced_claims
from app.services.chat_orchestration import _apply_answer_gates


def _settings(**over):
    base = dict(
        chat_numeric_check_enabled=False,
        chat_conflict_section_enabled=False,
        chat_abstention_threshold=0.5,
        wiki_claim_confidence_cap=0.6,
        web_claim_confidence_cap=0.6,
        web_claim_confidence_cap_undated=0.5,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _ev(source="literature", identifier="e1", relevance=0.9, pub_date=None):
    return Evidence(
        source=source, identifier=identifier, title="t", snippet="s",
        relevance=relevance, pub_date=pub_date,
    )


def _verified(*verdicts):
    return [
        VerifiedClaim(text=f"论断{i}。", verdict=v, evidence_indices=[0])
        for i, v in enumerate(verdicts)
    ]


def _gate(verified, citations=None, claims=None, settings=None):
    return _apply_answer_gates(
        "q", "答案[^1]。", citations if citations is not None else [_ev()],
        claims or [], verified, settings or _settings(),
    )


# ── 项 19：weak/conflicting 计入拒答分子 ─────────────────────────────


def test_all_insufficient_abstains():
    _, _, abstained, _ = _gate(_verified(*[ClaimVerdict.insufficient] * 3))
    assert abstained is True


def test_all_conflicting_abstains():
    _, _, abstained, _ = _gate(_verified(*[ClaimVerdict.conflicting] * 3))
    assert abstained is True


def test_majority_weak_and_unsupported_abstains():
    verified = _verified(
        ClaimVerdict.supported,
        ClaimVerdict.insufficient,
        ClaimVerdict.unsupported,
    )
    _, _, abstained, _ = _gate(verified)
    assert abstained is True  # 2/3 未获充分支撑 > 0.5


def test_minority_weak_does_not_abstain():
    verified = _verified(
        ClaimVerdict.supported,
        ClaimVerdict.supported,
        ClaimVerdict.insufficient,
    )
    gated, _, abstained, _ = _gate(verified)
    assert abstained is False
    assert gated == "答案[^1]。"


def test_half_weak_boundary_unchanged():
    # 1/2 = 0.5 不大于阈值 → 不拒答（阈值与严格大于语义不动）。
    verified = _verified(ClaimVerdict.supported, ClaimVerdict.conflicting)
    _, _, abstained, _ = _gate(verified)
    assert abstained is False


# ── 项 19：verified=[] 回退引用启发式 ────────────────────────────────


def test_empty_verified_weak_citations_abstain():
    _, _, abstained, _ = _gate([], citations=[_ev(relevance=0.1)])
    assert abstained is True  # max relevance < 0.3
    _, _, abstained, _ = _gate([], citations=[_ev(relevance=0.4)])
    assert abstained is True  # 单条中等引用 < 0.5


def test_empty_verified_strong_citation_passes():
    gated, _, abstained, _ = _gate([], citations=[_ev(relevance=0.9)])
    assert abstained is False
    assert gated == "答案[^1]。"


def test_empty_verified_matches_none_heuristic():
    citations = [_ev(identifier="a", relevance=0.4),
                 _ev(identifier="b", relevance=0.35)]
    _, _, ab_empty, _ = _gate([], citations=citations)
    _, _, ab_none, _ = _gate(None, citations=citations)
    assert ab_empty is ab_none is False  # ≥2 条且 max ≥ 0.3


# ── 项 20：wiki+web 混合封顶 ─────────────────────────────────────────


def _claim(sources, indices, settings=None):
    verified = [VerifiedClaim(
        text="论断。", verdict=ClaimVerdict.supported,
        evidence_indices=indices,
    )]
    return build_sourced_claims(
        "q", "论断。", sources, settings=settings or _settings(),
        verified=verified,
    )[0]


def _wiki():
    return _ev(source="wiki", identifier="wiki:p1")


def _web(pub_date="2026-12-20"):
    return _ev(source="Tavily", identifier="https://x.example",
               pub_date=pub_date)


def _kb():
    return _ev(source="kb", identifier="kb:1")


def test_wiki_web_mixed_capped_and_marked():
    claim = _claim([_wiki(), _web()], [0, 1])
    assert claim.confidence == 0.6
    assert claim.capped_by == "wiki+web"


def test_wiki_web_mixed_caps_at_weakest():
    # wiki 封顶 0.7、web 无日期封顶 0.5 → 按最弱 0.5。
    claim = _claim(
        [_wiki(), _web(pub_date=None)], [0, 1],
        settings=_settings(wiki_claim_confidence_cap=0.7),
    )
    assert claim.confidence == 0.5
    assert claim.capped_by == "wiki+web"


def test_strong_source_present_not_capped():
    # 既定决策保留：KB 在场不封顶（web+KB / wiki+KB）。
    assert _claim([_web(), _kb()], [0, 1]).confidence == 0.9
    assert _claim([_web(), _kb()], [0, 1]).capped_by is None
    assert _claim([_wiki(), _kb()], [0, 1]).confidence == 0.9
    assert _claim([_wiki(), _kb(), _web()], [0, 1, 2]).confidence == 0.9


def test_single_weak_source_marked():
    wiki_claim = _claim([_wiki()], [0])
    assert (wiki_claim.confidence, wiki_claim.capped_by) == (0.6, "wiki")
    web_claim = _claim([_web(pub_date=None)], [0])
    assert (web_claim.confidence, web_claim.capped_by) == (0.5, "web")


def test_unknown_source_does_not_veto_cap():
    from app.services.chat_claims import _weak_source_cap

    cap, source = _weak_source_cap(
        ["wiki:p1", "missing-id"], {"wiki:p1": _wiki()}, _settings()
    )
    assert (cap, source) == (0.6, "wiki")


# ── 项 20：封顶配置钳制 ──────────────────────────────────────────────


def test_cap_config_clamped():
    assert _clamped_cap(0, 0.6) == 0.0  # 显式 0 不再变回默认
    assert _clamped_cap(-1, 0.6) == 0.0
    assert _clamped_cap(5, 0.6) == 0.9  # >0.9 不再使封顶失效口径外溢
    assert _clamped_cap(None, 0.6) == 0.6
    assert _clamped_cap(float("nan"), 0.6) == 0.6
    assert _clamped_cap("bad", 0.6) == 0.6


def test_cap_zero_config_honored_end_to_end():
    claim = _claim([_wiki()], [0],
                   settings=_settings(wiki_claim_confidence_cap=0))
    assert claim.confidence == 0.0
    assert claim.capped_by == "wiki"


def test_cap_above_baseline_does_not_mark():
    claim = _claim([_web()], [0],
                   settings=_settings(web_claim_confidence_cap=2.0))
    assert claim.confidence == 0.9
    assert claim.capped_by is None


# ── #11：web 封顶不再误报 wiki notice ────────────────────────────────


def test_web_only_cap_no_wiki_notice():
    web = _web(pub_date=None)
    claim = _claim([web], [0])
    verified = _verified(ClaimVerdict.supported)
    _, _, abstained, notices = _gate(verified, citations=[web],
                                     claims=[claim])
    assert abstained is False
    assert not any(n["code"] == "wiki_only_support_capped" for n in notices)


def test_wiki_only_cap_still_notices():
    wiki = _wiki()
    claim = _claim([wiki], [0])
    verified = _verified(ClaimVerdict.supported)
    _, _, _, notices = _gate(verified, citations=[wiki], claims=[claim])
    assert any(n["code"] == "wiki_only_support_capped" for n in notices)


def test_wiki_web_mixed_cap_notice_wording():
    sources = [_wiki(), _web()]
    claim = _claim(sources, [0, 1])
    verified = _verified(ClaimVerdict.supported)
    _, _, _, notices = _gate(verified, citations=sources, claims=[claim])
    codes = [n["code"] for n in notices]
    assert "wiki_web_support_capped" in codes
    assert "wiki_only_support_capped" not in codes
