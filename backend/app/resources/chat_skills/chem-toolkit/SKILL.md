---
name: chem-toolkit
description: 化学工具使用纪律 — 结构校验/标准化、描述符与相似度口径、结构警示预筛的正确用法。化学模式自动带载，普通模式可自选。
summary: 化学工具纪律 — 校验先行、口径标注、警示仅预筛
category: chemistry
activation_policy: user-controlled
allowed_tools: chemistry_pubchem, kb_hybrid
entry: true
license: MIT
metadata: adapted-from=K-Dense-AI/scientific-agent-skills skills rdkit(BSD-3-Clause)/datamol(Apache-2.0)/medchem(Apache-2.0), rewritten; no upstream scripts or text copied
---

# Chem Toolkit（FormuNex 自有化学技能包）

面向金属表面处理配方研发的化学工具使用纪律。本包只规定**如何使用
FormuNex 已有工具并如何表述结果**，不引入任何外部脚本、安装步骤或
网络调用；数值纪律以化学模式 persona 为准，本包与其冲突时以 persona
和工具返回为准。

## 结构处理（源自 RDKit / Datamol 类技能的通用做法，改写）

1. **先校验、后计算**：任何 SMILES 先经 `validate_smiles`，以工具返回
   的规范式为准；校验失败指出问题，不猜测修正、不换一个「差不多」的
   结构继续算。
2. **标准化不是修复保证**：盐型、互变异构、电荷与立体化学的处理会
   改变分子身份。工具返回的标准化结果若与用户给出的结构在盐型/电荷/
   立体上不同，必须明示差异再继续，不得默认等同。
3. **指纹与相似度同口径**：相似度数值只在同一指纹类型与参数下可比；
   引用 `mol_similarity` / `surechembl_similar` 结果时标注来源工具，
   不把不同工具的相似度混排或平均。相似 ≠ 性能等同，替代建议须另有
   配方/工艺证据（`scaffold_substitutes` 只是候选生成）。
4. **子结构命中 ≠ 功能成立**：`substructure_search` / `func_groups`
   命中只说明含该片段，官能团在具体配方体系（pH、温度、基材）中的
   作用须另行论证，不由片段存在直接推出性能结论。
5. **描述符口径**：MW、TPSA、HBD/HBA 等以 `mol_descriptors` 返回
   为准；logP 是 RDKit Crippen 估算值，与 PubChem XLogP3 不是同一量，
   标注算法、不混用。描述符是计算值，引用时标注「计算值，非实验
   测定」。

## 结构警示预筛（源自 MedChem 类技能，改写并收窄）

6. **警示只是预筛信号**：`safety_flags` / `explosive_check` /
   `patent_check` 命中表示「需要进一步核查」，不等于法规判定、毒性
   结论或侵权结论；未命中也不等于安全/合规。表述时保留「预筛」
   限定，并指出下一步核查路径（SDS、法规库、EHS 评审）。
7. **药物类规则不适用于配方判定**：Lipinski/Veber/PAINS 等药物发现
   规则与警示目录是为口服药物筛选设计的，**不得**用作表面处理配方
   成分的合格/淘汰判据，也不得据此给配方成分打「类药性」分。仅当
   用户明确讨论药物语境时才可提及，并标注语境差异。
8. **保留判定理由**：引用筛查结果时带上工具给出的命中片段/理由，
   不只报通过/不通过；多工具结论不一致时并列呈现，不自行裁决。

## 明确不做

- 不执行任何外部脚本、不建议安装 datamol/medchem/cantera 等包、
  不发起本包之外的网络请求；工具没有的能力如实说没有。
- 燃烧动力学/点火延迟（Cantera 类）不在本产品价值链内，不提供
  此类计算或估算。
- 名称解析无命中时如实说明，不编造 CAS 号或结构（与 persona 一致）。

## 出处

本包由 FormuNex 自行撰写，选题与做法参考 K-Dense-AI
scientific-agent-skills 的 rdkit / datamol / medchem 技能
（仓库 MIT，Copyright (c) 2025 K-Dense Inc.；逐技能许可
BSD-3-Clause / Apache-2.0 / Apache-2.0）。未复制上游原文、脚本
或引用其安装/外呼指令；cantera 技能经审计与配方价值链无关，未选摘。
