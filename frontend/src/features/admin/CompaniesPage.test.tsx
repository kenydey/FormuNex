import { render, screen } from "@testing-library/react";
import { App as AntApp } from "antd";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import "@/app/i18n";

const call = vi.fn();
const fetchBlobUrl = vi.fn();
vi.mock("@/api/client", () => ({
  call: (...a: unknown[]) => call(...a),
  download: vi.fn(),
  fetchBlobUrl: (...a: unknown[]) => fetchBlobUrl(...a),
  ApiError: class extends Error {},
}));
let perms: string[] = ["admin.companies"];
vi.mock("@/app/session", () => ({ useSession: () => ({ can: (p: string) => perms.includes(p) }) }));

import CompaniesPage from "./CompaniesPage";

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AntApp>
        <CompaniesPage />
      </AntApp>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  perms = ["admin.companies"];
  call.mockReset();
  fetchBlobUrl.mockReset();
  fetchBlobUrl.mockResolvedValue("blob:logo");
  URL.revokeObjectURL = vi.fn();  // jsdom lacks it; CompanyLogo revokes on unmount
  call.mockImplementation(async (_m: string, path: string) => {
    if (path === "/api/plm/companies") return [];
    if (path === "/api/plm/regulations") return [];
    return [];
  });
});

describe("CompaniesPage Excel import gate (X-P3-2)", () => {
  it("disables Excel import for an admin.companies-only user (sys_admin has no plm.document.write)", async () => {
    renderPage();
    const btn = await screen.findByRole("button", { name: "Excel 导入" });
    expect(btn).toBeDisabled();
  });

  it("loads the company logo via authenticated fetchBlobUrl, not a bare /api img src (audit P-01 class)", async () => {
    call.mockImplementation(async (_m: string, path: string) => {
      if (path === "/api/plm/companies") return [{
        id: "co-1", name: "公司一", name_en: "", address: "", phone: "", email: "",
        emergency_phone: "", unified_credit_code: "", has_logo: true, is_default: true,
        applicable_regulations: [], coding_rules: { categories: [], code_digits: null },
        updated_at: "2027-01-02T00:00:00",
      }];
      return [];
    });
    renderPage();
    const img = await screen.findByAltText("logo");
    expect(fetchBlobUrl).toHaveBeenCalledWith("/api/plm/companies/co-1/logo");
    expect(img.getAttribute("src")).toBe("blob:logo");
  });

  it("enables Excel import with plm.document.write", async () => {
    perms = ["admin.companies", "plm.document.write"];
    renderPage();
    const btn = await screen.findByRole("button", { name: "Excel 导入" });
    expect(btn).toBeEnabled();
  });
});
