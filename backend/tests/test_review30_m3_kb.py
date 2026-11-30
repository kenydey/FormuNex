"""M3 批 1（2026-11-30 全面审查修复）：KB-01 / KB-02 / KB-03 回归测试。

KB-01：真实中文 chunk 的通用材料类名（环氧树脂/硅烷/铬酸盐/聚酰胺/
固化剂）此前在任何提及来源里都不存在，关系抽取提及饥饿、边恒为 0。
KB-02：主题预筛把 diffusion 当 fusion 子串误拦。
KB-03：chunk 上限截断发生在质量门与去重之前，尾部好 chunk 永久丢失。
"""
from __future__ import annotations

import pytest

from app.config import get_settings
from app.db.chunk_store import ChunkStore
from app.db.database import Base, make_engine, make_session_factory
from app.db.entity_store import EntityStore
from app.db.models import KGEntity, KGMention
from app.db.source_store import SourceStore
from app.domain.kg_schemas import RelationType
from app.services import kb_index
from app.services.kg.entity_linker import link_source

# 模块报告 §KB-01 的真实 chunk。
REPORT_CHUNK = (
    "本发明涉及一种磷酸锌防腐涂层，环氧树脂为成膜物质，磷酸锌替代铬酸盐，"
    "添加硅烷偶联剂，固化剂为聚酰胺，CAS 1333-41-1。"
)
REPORT_CHUNK_2 = (
    "锌含量增加，耐腐蚀性提高；磷酸锌与硅烷协同。"
    "该涂层用于镁合金表面处理，喷涂施工后常温固化成膜，性能测试全部通过。"
)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    monkeypatch.setenv("FORMUNEX_KG_ENABLED", "true")
    monkeypatch.setenv("FORMUNEX_KB_V2_ENABLED", "true")
    monkeypatch.setenv("FORMUNEX_KG_RELATION_EXTRACT_ENABLED", "true")
    monkeypatch.setenv("FORMUNEX_KG_RELATIONS_ON_INGEST", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def stores(tmp_path, monkeypatch):
    import app.db.chunk_store as chunk_store_mod
    import app.db.entity_store as entity_store_mod
    import app.db.source_store as source_store_mod

    engine = make_engine(f"sqlite:///{tmp_path}/m3_kb.db")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    src = SourceStore(factory)
    chk = ChunkStore(factory)
    ent = EntityStore(factory)
    monkeypatch.setattr(source_store_mod, "_store", src)
    monkeypatch.setattr(chunk_store_mod, "_store", chk)
    monkeypatch.setattr(entity_store_mod, "_store", ent)
    return src, chk, ent


def _index(src, text: str, name: str) -> str:
    sid = src.create(
        filename=name, title=name, source_kind="local",
        full_text=text, content_hash=f"m3-{name}",
    )
    assert kb_index.index_source(sid, text, embed=False) >= 1
    return sid


# ── KB-02 ──────────────────────────────────────────────────────────────────


def test_kb02_diffusion_not_blocked_as_fusion():
    """diffusion(扩散)不再被 fusion 子串误拦；中英混合句同样放行。"""
    from app.services.kb_ingest import _topic_hits, topic_gate

    assert _topic_hits("the diffusion of zinc ions in the coating layer") == (1, 1, 0)
    assert topic_gate(
        "The diffusion of zinc ions in the coating layer was studied",
        kind="literature",
    ) is True
    assert topic_gate(
        "研究锌离子在涂层中的扩散行为，diffusion of zinc ions",
        kind="literature",
    ) is True


def test_kb02_real_fusion_still_blocked():
    """真 fusion 词仍被拦：nuclear fusion / fusion welding（高判别词 <2）。"""
    from app.services.kb_ingest import topic_gate

    assert topic_gate("nuclear fusion reactor coating study", kind="literature") is False
    assert topic_gate("fusion welding of coating steel", kind="literature") is False


def test_kb02_confusion_not_blocked():
    """confusion 含 fusion 子串但不是 fusion 词，不应误拦。"""
    from app.services.kb_ingest import topic_gate

    assert topic_gate("confusion about coating performance", kind="literature") is True


# ── KB-03 ──────────────────────────────────────────────────────────────────


def test_kb03_cap_after_gate_keeps_tail_good_chunks(monkeypatch):
    """上限截断发生在质量门与去重之后：3 垃圾 + 3 好、cap=5 时 3 个好 chunk
    全保留，且不产生截断计数/警告（门后总量 3 < 上限 5）。旧顺序只剩 2 行。"""
    from app.services.kb_retrieval_gate import gate_ingest_rows

    monkeypatch.setenv("FORMUNEX_KB_MAX_CHUNKS_PER_SOURCE", "5")
    get_settings.cache_clear()
    kb_index.reset_chunk_cap_truncation_stats()

    garbage = "#" * 60 + "!" * 10 + "?" * 10
    good = [
        "第0段：环氧树脂防腐底漆的耐盐雾性能与磷酸锌含量密切相关，附着力划格法零级，"
        "固化剂异佛尔酮二胺用量二十四份，喷涂固化后测试。",
        "第1段：硅烷偶联剂改性环氧树脂涂层对镁合金防腐蚀性能显著提升，铬酸盐颜料"
        "逐步被磷酸锌替代，盐雾试验超过七百二十小时。",
        "第2段：聚酰胺固化剂与环氧树脂配比影响涂层交联密度，锌含量增加耐腐蚀性提高，"
        "附着力与耐水性能均达到技术要求。",
    ]
    sections = [f"# 垃圾{i}节\n\n{garbage}\n" for i in range(3)]
    sections += [f"# 第{i}节\n\n{good[i]}\n" for i in range(3)]
    rows = kb_index.prepare_chunk_rows(
        "\n".join(sections), "src-kb03", embed=False, gate_fn=gate_ingest_rows
    )

    assert rows is not None
    assert len(rows) == 3, "门后 3 个好 chunk 应全部保留"
    assert all("环氧树脂" in r["text"] for r in rows)
    assert kb_index.chunk_cap_truncation_stats()["truncated_chunks"] == 0
    assert kb_index.last_chunk_cap_warning() is None


# ── KB-01 ──────────────────────────────────────────────────────────────────


def test_kb01_report_chunk_produces_generic_mentions_and_substitutes_edge(stores):
    src, _, ent = stores
    sid = _index(src, REPORT_CHUNK, "kb01.md")
    report = link_source(sid)
    # CAS + 目录磷酸锌 + 通用类名（环氧树脂/铬酸盐/硅烷偶联剂/聚酰胺/固化剂）
    assert report.mentions_upserted >= 7, report
    for term in ("环氧树脂", "铬酸盐", "硅烷偶联剂", "聚酰胺", "固化剂"):
        assert ent.get_entity(f"chem:material:{term}") is not None, term
    assert report.relations_upserted >= 1, report
    assert ent.stats()["links_by_type"].get("substitutes", 0) >= 1


def test_kb01_report_chunk_2_synergizes(stores):
    src, _, ent = stores
    sid = _index(src, REPORT_CHUNK_2, "kb01b.md")
    report = link_source(sid)
    assert report.mentions_upserted >= 2, report
    assert ent.get_entity("chem:material:硅烷") is not None
    assert report.relations_upserted >= 1, report
    assert ent.stats()["links_by_type"].get("synergizes", 0) >= 1


def _mention(entity_id: str, chunk_id: str, surface: str) -> KGMention:
    return KGMention(
        id=f"m-{entity_id}-{surface[:8]}",
        entity_id=entity_id,
        source_id="s1",
        chunk_id=chunk_id,
        surface_form=surface,
    )


def _entity(eid: str, name: str, *, zh: str = "") -> KGEntity:
    return KGEntity(
        id=eid, kind="chemical", canonical_name=name,
        zh_name=zh, composition_status="resolved",
    )


def test_kb01_single_mention_can_still_yield_relation_when_other_side_known():
    """提及不足 2 个时不再直接返空：另一端在 entities 里可解析即可产边。"""
    from app.services.kg.relation_extractor import extract_relations_from_chunk

    zinc = "chem:catalog:zinc_phosphate"
    chrome = "chem:catalog:chromate"
    rels = extract_relations_from_chunk(
        "磷酸锌可替代铬酸盐颜料。",
        [_mention(zinc, "c1", "磷酸锌")],
        {
            zinc: _entity(zinc, "Zinc phosphate", zh="磷酸锌"),
            chrome: _entity(chrome, "Chromate pigment", zh="铬酸盐颜料"),
        },
        source_id="s1",
        chunk_id="c1",
    )
    assert [r.relation_type for r in rels] == [RelationType.SUBSTITUTES]
    assert rels[0].source_entity_id == zinc
    assert rels[0].target_entity_id == chrome


def test_kb01_zero_mentions_still_empty():
    from app.services.kg.relation_extractor import extract_relations_from_chunk

    assert extract_relations_from_chunk(
        "磷酸锌替代铬酸盐，可用于防腐涂层。",
        [], {},
        source_id="s1", chunk_id="c1",
    ) == []


def test_kb01_generic_term_inside_catalog_name_not_double_linked(stores):
    """类名落在目录物质中文名内部时不再另建类实体（同一跨度双提及）。"""
    from app.services.kg.entity_linker import _catalog_entity_id

    src, _, ent = stores
    sid = _index(
        src,
        "双酚A型环氧树脂为成膜物质，固化剂为聚酰胺。"
        "该体系用于镁合金表面处理，喷涂施工后常温固化成膜，性能测试全部通过。",
        "kb01c.md",
    )
    link_source(sid)
    assert ent.get_entity(_catalog_entity_id("Bisphenol-A epoxy (DGEBA)")) is not None
    assert ent.get_entity("chem:material:环氧树脂") is None
    assert ent.get_entity("chem:material:固化剂") is not None
