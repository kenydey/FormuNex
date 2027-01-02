import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App as AntApp } from "antd";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import "@/app/i18n";

const call = vi.fn();
const download = vi.fn();
vi.mock("@/api/client", () => ({
  call: (...a: unknown[]) => call(...a),
  download: (...a: unknown[]) => download(...a),
  ApiError: class extends Error {},
}));
vi.mock("@/app/session", () => ({ useSession: () => ({ can: () => true }) }));

import { BatchExportModal } from "./BatchExportModal";

const EXPORT_ID = "12345678-aaaa-bbbb-cccc-dddddddddddd";

function renderModal() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AntApp>
        <BatchExportModal open onClose={() => undefined} />
      </AntApp>
    </QueryClientProvider>,
  );
}

async function runExport() {
  renderModal();
  expect(await screen.findByText("批量导出文档")).toBeInTheDocument();
  // Pick the only product in the multiple Select (portal on document.body).
  const selector = document.querySelector(".ant-select-selector")!;
  fireEvent.mouseDown(selector);
  fireEvent.click(await screen.findByText("P1 产品一",
    { selector: ".ant-select-item-option-content" }, { timeout: 10000 }));
  fireEvent.click(screen.getByRole("button", { name: /导\s?出/ }));
  return screen.findByRole("button", { name: /下\s?载 ZIP/ }, { timeout: 10000 });
}

beforeEach(() => {
  call.mockReset();
  download.mockReset();
  download.mockResolvedValue(undefined);
  call.mockImplementation(async (method: string, path: string) => {
    if (method === "GET" && path.startsWith("/api/plm/products")) {
      return [{ id: "prod-1", code: "P1", name_zh: "产品一" }];
    }
    if (method === "POST" && path === "/api/plm/documents/batch-export") {
      return { id: EXPORT_ID, status: "done", file_count: 2, missing: [] };
    }
    return [];
  });
});

describe("BatchExportModal download (audit P-01)", () => {
  it("downloads via authenticated download(), not a bare href", async () => {
    const btn = await runExport();
    // A bare href would render an <a> pointing at /api/… with no Bearer
    // token; the sensitive-read endpoint then 401s for logged-in users.
    expect(btn.tagName).toBe("BUTTON");
    expect(document.querySelector(`a[href*="batch-export"]`)).toBeNull();
    fireEvent.click(btn);
    await waitFor(() => expect(download).toHaveBeenCalledWith(
      `/api/plm/documents/batch-export/${EXPORT_ID}/download`,
      "batch-export-12345678.zip",
    ));
  });

  it("surfaces a download failure as an error toast", async () => {
    download.mockRejectedValue(new Error("批量导出文件尚未生成"));
    const btn = await runExport();
    fireEvent.click(btn);
    expect(await screen.findByText(/批量导出文件尚未生成/)).toBeInTheDocument();
  });
});
