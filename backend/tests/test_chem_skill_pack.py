"""形态 B 批 4：K-Dense 选摘自有化学技能包（chem-toolkit）。

审计口径：只借选题/做法，内容自有改写；无上游脚本、安装或外呼
指令；cantera 与配方价值链无关未选摘。化学模式自动带载，开关随
模式总闸；技能包可经 Skills 设置单独禁用。
"""
from __future__ import annotations

from types import SimpleNamespace

from app.services import chat_chem_tools as cct
from app.services.chat_skills import get_chat_skill, list_chat_skills


def test_chem_toolkit_bundled_and_parseable():
    skill = get_chat_skill("chem-toolkit")
    assert skill is not None
    assert skill["origin"] == "bundled"
    assert skill["category"] == "chemistry"
    # allowed_tools 经白名单过滤，无上游 Read/Write/Edit/Bash
    assert set(skill["allowed_tools"]) <= {"chemistry_pubchem", "kb_hybrid"}
    assert "chem-toolkit" in {s["id"] for s in list_chat_skills()}


def test_skill_body_no_upstream_scripts_or_install_or_network():
    body = get_chat_skill("chem-toolkit")["body"]
    for banned in ("uv pip", "pip install", "mamba", "Bash", "scripts/",
                   "arxiv.org", "npx skills"):
        assert banned not in body, banned
    # 出处与许可标注保留
    assert "K-Dense" in body and "BSD-3-Clause" in body
    assert "Apache-2.0" in body
    # cantera 明确未选摘
    assert "cantera" in body.lower()


def test_skill_body_consistent_with_numeric_discipline():
    body = get_chat_skill("chem-toolkit")["body"]
    # 药物规则不得作配方判据；警示仅预筛；logP 口径
    assert "不得" in body and "Lipinski" in body
    assert "预筛" in body
    assert "Crippen" in body and "XLogP3" in body
    assert "validate_smiles" in body


def test_chem_mode_block_carries_skill_after_persona():
    block = cct.chem_mode_system_block()
    assert block.startswith(cct.CHEM_MODE_PERSONA)
    assert "Skill: chem-toolkit" in block


def test_chem_mode_block_skill_separately_disableable(monkeypatch):
    from app.services import skills_store

    monkeypatch.setattr(
        skills_store, "load_prefs",
        lambda: {"disabled_ids": ["chem-toolkit"]},
    )
    assert cct.chem_mode_system_block() == cct.CHEM_MODE_PERSONA


def test_gate_off_chem_falls_back_no_skill_injection():
    settings = SimpleNamespace(chat_chem_mode_enabled=False)
    assert cct.effective_chat_mode("chem", settings) == "chat"
    ctx = cct.build_tool_context(structure=None, attachment_source_ids=[],
                                 settings=settings)
    msgs = cct.build_chat_messages(prompt="q", ctx=ctx, mode="chat")
    assert "chem-toolkit" not in msgs[0]["content"]
    assert cct.CHEM_MODE_PERSONA not in msgs[0]["content"]


def test_gate_on_chem_messages_carry_skill():
    settings = SimpleNamespace(chat_chem_mode_enabled=True)
    ctx = cct.build_tool_context(structure=None, attachment_source_ids=[],
                                 settings=settings)
    msgs = cct.build_chat_messages(prompt="q", ctx=ctx, mode="chem")
    assert cct.CHEM_MODE_PERSONA in msgs[0]["content"]
    assert "Skill: chem-toolkit" in msgs[0]["content"]
