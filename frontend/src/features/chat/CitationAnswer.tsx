import { Card, Space, Tag, Typography, theme } from "antd";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { Markdown } from "@/shared/Markdown";
import { safeUrl } from "@/shared/safeUrl";
import { evidenceToAnchors, maskCitationMarkers, parseFootnotes, rehypeCitationRefs, splitCitationMarkdown } from "./logic";
import type { Evidence } from "./types";

/** Source page of a KB citation (opens the document detail at the page). */
export const sourceHref = (sourceId: string, page?: number | null) =>
  `/knowledge/sources/${encodeURIComponent(sourceId)}${page != null ? `?page=${page}` : ""}`;

/**
 * Chat answer with ``[^n]`` citations: the full Markdown pipeline (GFM / KaTeX / SMILES / mermaid) renders the body,
 * markers become superscript links that scroll to the footnote card (title, snippet, page badge → source page).
 */
export function CitationAnswer({ content, citations }: { content: string; citations?: Evidence[] | null }) {
  const { t } = useTranslation();
  const { token } = theme.useToken();
  const [hl, setHl] = useState<string | null>(null);
  const split = useMemo(() => splitCitationMarkdown(content), [content]);
  const masked = useMemo(() => (split ? maskCitationMarkers(split.answer) : null), [split]);
  const plugins = useMemo(() => (masked ? [rehypeCitationRefs(masked.ids)] : []), [masked]);
  if (!split || !masked) return <Markdown content={content} mermaid />;
  const anchors = evidenceToAnchors(citations);
  const footnotes = parseFootnotes(split.footnotes, anchors);
  const scrollTo = (id: string) => {
    const el = document.getElementById(`fn-${id}`);
    if (!el) return;
    el.scrollIntoView?.({ behavior: "smooth", block: "center" });
    setHl(id);
    window.setTimeout(() => setHl((cur) => (cur === id ? null : cur)), 2000);
  };
  return (
    <div>
      <div onClick={(e) => {
        const a = (e.target as HTMLElement).closest?.("a.fx-cite-link");
        if (!a) return;
        e.preventDefault();
        scrollTo((a.getAttribute("href") || "").replace(/^#fn-/, ""));
      }}>
        <Markdown content={masked.text} rehypePlugins={plugins} mermaid />
      </div>
      {footnotes.length > 0 && (
        <Space direction="vertical" size={6} style={{ width: "100%", marginTop: 8 }} data-testid="citation-footnotes">
          <Typography.Text type="secondary">{t("chat.footnotes", "引用脚注")}</Typography.Text>
          {footnotes.map((f) => (
            <Card key={f.id} id={`fn-${f.id}`} size="small" data-testid={`citation-card-${f.id}`}
              style={{ background: hl === f.id ? token.colorPrimaryBg : undefined, transition: "background .3s" }}
              onMouseEnter={() => setHl(f.id)} onMouseLeave={() => setHl(null)}>
              <Space size={6} wrap>
                <Tag color="blue">[{f.id}]</Tag>
                {f.anchor?.web
                  ? <Tag color="geekblue" data-testid={`citation-web-tag-${f.id}`}>
                      {t("chat.web_search.tag", "网页")}{f.anchor.source ? ` · ${f.anchor.source}` : ""}
                    </Tag>
                  : f.anchor?.source && (
                    <Tag color={f.anchor.source === "kb" || f.anchor.source === "kb_pageindex" || f.anchor.source === "wiki" ? "green" : undefined}>
                      {f.anchor.source === "kb" || f.anchor.source === "kb_pageindex"
                        ? t("chat.web_search.kb_tag", "知识库")
                        : f.anchor.source === "wiki" ? "Wiki" : f.anchor.source}
                    </Tag>
                  )}
                {f.anchor && (f.anchor.web && safeUrl(f.anchor.url)
                  ? <Typography.Link strong href={safeUrl(f.anchor.url)!} target="_blank" rel="noopener noreferrer">{f.anchor.title}</Typography.Link>
                  : <Typography.Text strong>{f.anchor.title}</Typography.Text>)}
                {f.anchor?.web && f.anchor.domain && (
                  <Typography.Text type="secondary" data-testid={`citation-web-domain-${f.id}`}>{f.anchor.domain}</Typography.Text>
                )}
                {f.anchor?.web && (f.anchor.pubDate
                  ? <Tag color="cyan" data-testid={`citation-web-date-${f.id}`}>{f.anchor.pubDate}</Tag>
                  : <Tag data-testid={`citation-web-date-${f.id}`}>{t("chat.web_search.date_unknown", "日期未知")}</Tag>)}
                {f.anchor?.page != null && (f.anchor.sourceId
                  ? <Link to={sourceHref(f.anchor.sourceId, f.anchor.page)} data-testid={`citation-page-jump-${f.id}`}>
                      <Tag color="processing">p.{f.anchor.page}</Tag>
                    </Link>
                  : <Tag>p.{f.anchor.page}</Tag>)}
              </Space>
              {f.anchor?.snippet && <Typography.Paragraph type="secondary" ellipsis={{ rows: 3, expandable: true }} style={{ margin: "4px 0 0" }}>
                {f.anchor.snippet}
              </Typography.Paragraph>}
              {f.anchor?.url && (safeUrl(f.anchor.url)
                ? <Typography.Link href={safeUrl(f.anchor.url)!} target="_blank" rel="noopener noreferrer">{f.anchor.url}</Typography.Link>
                : <Typography.Text type="secondary">{f.anchor.url}</Typography.Text>)}
              {f.content && <Markdown content={f.content} />}
            </Card>
          ))}
        </Space>
      )}
    </div>
  );
}
