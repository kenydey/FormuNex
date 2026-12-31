import { Card, Descriptions, Space, Tag, Typography } from "antd";
import { useTranslation } from "react-i18next";
import { StructureSvg } from "@/shared/StructureSvg";
import { toolCardView } from "./logic";
import type { ToolCardData } from "./types";

/** Chinese defaults for the dynamic ``chat.tool.*`` keys (English in locales/en/chat.ts). */
const ZH_TOOL_NAMES: Record<string, string> = {
  name_to_smiles: "名称→SMILES", name_to_cas: "名称→CAS", func_groups: "官能团分析",
  mol_descriptors: "分子描述符", mol_similarity: "结构相似度",
  synthetic_accessibility: "合成可及性", patent_check: "专利预筛",
  explosive_check: "爆炸物/GHS 筛查", safety_flags: "安全标记",
  chemical_profile: "化学档案", validate_smiles: "SMILES 校验",
  substructure_search: "子结构检索", scaffold_substitutes: "骨架替代",
  surechembl_lookup: "SureChEMBL 鉴定", surechembl_similar: "SureChEMBL 相似结构",
  surechembl_search: "SureChEMBL 文献检索", recognize_structure: "结构识别",
  hsp_compatibility: "HSP 溶剂相容性", name_to_structure: "OPSIN 名→结构",
  sds_consistency_check: "SDS 一致性校验",
};
const ZH_PROP_NAMES: Record<string, string> = {
  mol_wt: "分子量", logp: "LogP", tpsa: "TPSA", hbd: "氢键供体", hba: "氢键受体",
  arom_rings: "芳香环", similarity: "相似度", cas: "CAS", patented: "专利命中",
  explosive: "爆炸物标记", valid: "结构有效", roundtrip_ok: "往返校验",
  atom_count: "原子数", ring_count: "环数", sa_score: "SA 评分", tier: "等级",
  inchikey: "InChIKey", validated: "RDKit 校验",
  errors: "错误", warnings: "警告",
};
const ZH_SOURCE_NAMES: Record<string, string> = {
  rdkit: "RDKit 本地计算", pubchem: "PubChem", surechembl: "SureChEMBL",
  materials: "材料库", ocsr: "结构识别", molbloom: "MolBloom 专利预筛",
  hsp: "Hansen RED 计算（δ 值调用方提供）",
  opsin: "EBI OPSIN API（英文系统名解析，名称出境）",
  sds_consistency: "GB 30000 确定性规则校验",
};

/**
 * Tool-result cards (形态 B 批 1): structure depiction via the existing
 * structure-svg endpoint, the key numeric rows verbatim from the tool
 * return, and a source label — replacing the plain-text summary where the
 * data allows, degrading to that summary where it does not (see
 * ``toolCardView``). Rendered for every tool call, not only chem mode:
 * the tools already run in ordinary chat.
 */
export function ToolCards({ cards }: { cards?: ToolCardData[] }) {
  const { t } = useTranslation();
  if (!cards?.length) return null;
  return (
    <Space direction="vertical" size={8} style={{ display: "flex", margin: "8px 0" }} data-testid="chat-tool-cards">
      {cards.map((card) => {
        const view = toolCardView(card);
        const title = t(`chat.tool.${card.name}`, ZH_TOOL_NAMES[card.name] || card.label || card.name);
        const status = card.ok === undefined
          ? <Tag color="processing">{t("chat.tool.running", "运行中")}</Tag>
          : card.ok
            ? <Tag color="success">{t("chat.tool.done", "完成")}</Tag>
            : <Tag color="error">{t("chat.tool.failed", "失败")}</Tag>;
        return (
          <Card key={card.id} size="small" data-testid={`chat-tool-card-${card.name}`}
            title={<Space size={6}><span>{title}</span>{status}</Space>}>
            {view.smiles.length > 0 && (
              <Space size={12} wrap align="start">
                {view.smiles.map((s) => (
                  <div key={s} style={{ width: 240, maxWidth: "100%" }}><StructureSvg smiles={s} /></div>
                ))}
              </Space>
            )}
            {view.rows.length > 0 && (
              <Descriptions size="small" bordered column={{ xs: 1, sm: 2, md: 3 }} style={{ marginTop: view.smiles.length ? 8 : 0 }}
                items={view.rows.map((r) => ({
                  key: r.key,
                  label: t(`chat.tool.prop.${r.key}`, ZH_PROP_NAMES[r.key] || r.key),
                  children: r.value === "true" ? t("chat.tool.yes", "是")
                    : r.value === "false" ? t("chat.tool.no", "否") : r.value,
                }))} />
            )}
            {view.groups.length > 0 && (
              <Space size={[4, 4]} wrap style={{ marginTop: view.smiles.length || view.rows.length ? 8 : 0 }}>
                {view.groups.map((g) => <Tag key={g}>{g}</Tag>)}
              </Space>
            )}
            {view.hits.length > 0 && (
              <div style={{ marginTop: view.smiles.length || view.rows.length ? 8 : 0 }}>
                {view.hits.map((h, i) => (
                  <div key={`${h.name}-${i}`}>
                    <Typography.Text>{h.name}</Typography.Text>
                    {h.similarity != null && (
                      <Typography.Text type="secondary"> · {Math.round(h.similarity * 100)}%</Typography.Text>
                    )}
                    {h.smiles && <> <Typography.Text code>{h.smiles}</Typography.Text></>}
                  </div>
                ))}
              </div>
            )}
            {view.warnings.length > 0 && (
              <Space size={[4, 4]} wrap style={{ marginTop: 8 }}>
                {view.warnings.map((w) => <Tag key={w} color="warning">{w}</Tag>)}
              </Space>
            )}
            {view.showSummary && (
              <Typography.Paragraph type={card.ok === false ? "danger" : "secondary"}
                style={{ margin: "4px 0 0", whiteSpace: "pre-wrap" }}>
                {card.summary}
              </Typography.Paragraph>
            )}
            {view.source && (
              <div style={{ marginTop: 6 }}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t("chat.tool.source", "来源：{{source}}", {
                    source: t(`chat.tool.source.${view.source}`, ZH_SOURCE_NAMES[view.source] || view.source),
                  })}
                </Typography.Text>
              </div>
            )}
          </Card>
        );
      })}
    </Space>
  );
}
