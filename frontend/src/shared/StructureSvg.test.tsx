import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { authFetch } from "@/api/auth";
import { StructureSvg } from "./StructureSvg";

vi.mock("@/api/auth", () => ({ authFetch: vi.fn() }));

const mockedFetch = vi.mocked(authFetch);

const ASPIRIN_SVG =
  "<?xml version='1.0' encoding='iso-8859-1'?>\n<svg version='1.1' xmlns='http://www.w3.org/2000/svg' " +
  "width='480px' height='360px' viewBox='0 0 480 360'><path d='M 1,2 L 3,4' /></svg>";

function okResponse(text: string): Response {
  return new Response(text, { status: 200, headers: { "content-type": "image/svg+xml" } });
}

describe("StructureSvg", () => {
  it("fetches the server SVG and scales it to the container (width/height 100%, viewBox kept)", async () => {
    mockedFetch.mockResolvedValue(okResponse(ASPIRIN_SVG));
    const { container } = render(<StructureSvg smiles="CC(=O)Oc1ccccc1C(=O)O" />);
    await waitFor(() => expect(container.querySelector("[role='img']")).not.toBeNull());
    expect(mockedFetch).toHaveBeenCalledWith(
      "/api/chemistry/structure-svg?smiles=CC(%3DO)Oc1ccccc1C(%3DO)O",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    const img = container.querySelector("[role='img']")!;
    expect(img.innerHTML).toContain('width="100%" height="100%"');
    expect(img.innerHTML).toContain('viewBox="0 0 480 360"');
    expect(img.innerHTML).toContain("<path");
    // The SMILES text stays visible under the depiction.
    expect(screen.getByText("CC(=O)Oc1ccccc1C(=O)O")).toBeInTheDocument();
  });

  it("skips the request for an empty SMILES", () => {
    mockedFetch.mockClear();
    const { container } = render(<StructureSvg smiles="   " />);
    expect(mockedFetch).not.toHaveBeenCalled();
    expect(container).toBeEmptyDOMElement();
  });

  it("renders only the SMILES text when the server rejects an invalid SMILES (4xx)", async () => {
    mockedFetch.mockResolvedValue(new Response(JSON.stringify({ detail: "无效 SMILES" }), { status: 400 }));
    const { container } = render(<StructureSvg smiles="not-a-molecule" />);
    await waitFor(() => expect(screen.getByText("not-a-molecule")).toBeInTheDocument());
    expect(container.querySelector("[role='img']")).toBeNull();
  });
});
