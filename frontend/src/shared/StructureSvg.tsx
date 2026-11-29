import { useEffect, useState } from "react";
import { authFetch } from "@/api/auth";

/**
 * Server-rendered 2D structure depiction (dshchem A3): fetches
 * GET /api/chemistry/structure-svg for a SMILES and renders the RDKit SVG.
 *
 * Reuses the dshchem client.js fetchDepiction discipline: a 15 s timeout,
 * RDKit's fixed 480x360 width/height swapped for 100% + viewBox scaling so
 * the picture never overflows its container, and no request at all for an
 * empty SMILES. An invalid SMILES (server 4xx) or a timeout/network failure
 * renders nothing but the SMILES text — never a broken image.
 */
export function StructureSvg({ smiles }: { smiles: string }) {
  const [svg, setSvg] = useState<string | null>(null);
  const trimmed = smiles.trim();
  useEffect(() => {
    if (!trimmed) return;
    let cancelled = false;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 15000);
    void (async () => {
      try {
        const res = await authFetch(`/api/chemistry/structure-svg?smiles=${encodeURIComponent(trimmed)}`, { signal: ctrl.signal });
        if (!res.ok) return;
        const text = await res.text();
        if (!cancelled) {
          setSvg(text.replace(/width='[^']*' height='[^']*'/, "width='100%' height='100%'"));
        }
      } catch {
        // Timeout / network: no depiction; the SMILES text below stays.
      } finally {
        clearTimeout(timer);
      }
    })();
    return () => {
      cancelled = true;
      ctrl.abort();
      clearTimeout(timer);
    };
  }, [trimmed]);
  if (!trimmed) return null;
  return (
    <span className="fx-structure-svg">
      {svg && (
        <span
          role="img"
          aria-label={trimmed}
          style={{ display: "block", maxWidth: 480 }}
          dangerouslySetInnerHTML={{ __html: svg }}
        />
      )}
      <code>{trimmed}</code>
    </span>
  );
}
