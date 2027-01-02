import { describe, expect, it } from "vitest";
import { firstSafeUrl, safeInternalPath, safeMediaUrl, safeUrl } from "./safeUrl";

describe("safeUrl (F10-01 href scheme whitelist)", () => {
  it("allows http/https/mailto/tel and relative references", () => {
    expect(safeUrl("https://patents.google.com/patent/CN1")).toBe("https://patents.google.com/patent/CN1");
    expect(safeUrl("http://example.com/a?b=1#c")).toBe("http://example.com/a?b=1#c");
    expect(safeUrl("HTTPS://EXAMPLE.COM")).toBe("HTTPS://EXAMPLE.COM");
    expect(safeUrl("mailto:lab@example.com")).toBe("mailto:lab@example.com");
    expect(safeUrl("tel:+86-21-0000")).toBe("tel:+86-21-0000");
    expect(safeUrl("/knowledge/sources/abc?page=2")).toBe("/knowledge/sources/abc?page=2");
    expect(safeUrl("#fn-1")).toBe("#fn-1");
    expect(safeUrl("?tab=deep")).toBe("?tab=deep");
    expect(safeUrl("./sibling")).toBe("./sibling");
    expect(safeUrl("../up")).toBe("../up");
    expect(safeUrl("relative/path")).toBe("relative/path");
  });

  it("rejects script-bearing and unknown schemes", () => {
    for (const u of [
      "javascript:alert(1)",
      "JaVaScRiPt:alert(1)",
      "data:text/html,<script>alert(1)</script>",
      "data:image/svg+xml,<svg onload=alert(1)>",
      "vbscript:msgbox(1)",
      "file:///etc/passwd",
      "blob:https://example.com/1234",
      "ftp://example.com/x",
      "formunex://plm/products/1",
    ]) expect(safeUrl(u), u).toBeNull();
  });

  it("rejects obfuscated schemes the browser would re-interpret", () => {
    for (const u of [
      "  javascript:alert(1)",
      "\u0001javascript:alert(1)",
      "\u0000 javascript:alert(1)",
      "java\tscript:alert(1)",
      "java\nscript:alert(1)",
      "java\r\nscript:alert(1)",
      "\t javascript:alert(1)",
    ]) expect(safeUrl(u), JSON.stringify(u)).toBeNull();
  });

  it("rejects protocol-relative and backslash host spellings", () => {
    for (const u of ["//evil.example/x", "/\\evil.example/x", "\\/evil.example/x", "\\\\evil.example\\x"]) {
      expect(safeUrl(u), u).toBeNull();
    }
  });

  it("trims surrounding whitespace/control chars from allowed URLs", () => {
    expect(safeUrl("  https://example.com/a  ")).toBe("https://example.com/a");
    expect(safeUrl("\u0001https://example.com")).toBe("https://example.com");
  });

  it("rejects empty and non-string input", () => {
    expect(safeUrl(null)).toBeNull();
    expect(safeUrl(undefined)).toBeNull();
    expect(safeUrl("")).toBeNull();
    expect(safeUrl("   ")).toBeNull();
  });
});

describe("safeMediaUrl (img/iframe src)", () => {
  it("allows http(s), relative, blob: and raster data:image", () => {
    expect(safeMediaUrl("https://cdn.example/a.png")).toBe("https://cdn.example/a.png");
    expect(safeMediaUrl("/ghs/GHS01.svg")).toBe("/ghs/GHS01.svg");
    expect(safeMediaUrl("blob:https://app.example/9f2c")).toBe("blob:https://app.example/9f2c");
    expect(safeMediaUrl("data:image/png;base64,iVBORw0KGgo=")).toBe("data:image/png;base64,iVBORw0KGgo=");
    expect(safeMediaUrl("data:image/jpeg;base64,/9j/")).toBe("data:image/jpeg;base64,/9j/");
  });

  it("rejects script-bearing media URLs", () => {
    for (const u of [
      "javascript:alert(1)",
      "data:text/html,<script>alert(1)</script>",
      "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
      "//evil.example/a.png",
      "mailto:lab@example.com",
    ]) expect(safeMediaUrl(u), u).toBeNull();
  });
});

describe("safeInternalPath (router Link/navigate targets)", () => {
  it("allows in-app absolute paths only", () => {
    expect(safeInternalPath("/knowledge/sources/s1")).toBe("/knowledge/sources/s1");
    expect(safeInternalPath("/lab/tasks?plan=1")).toBe("/lab/tasks?plan=1");
    for (const u of [
      "//evil.example/x", "/\\evil.example", "https://evil.example", "javascript:alert(1)",
      "relative/path", "#anchor", "", null, undefined,
    ]) expect(safeInternalPath(u), String(u)).toBeNull();
  });
});

describe("firstSafeUrl", () => {
  it("skips unsafe candidates instead of being shadowed by them", () => {
    expect(firstSafeUrl("javascript:alert(1)", "https://example.com/paper")).toBe("https://example.com/paper");
    expect(firstSafeUrl(null, undefined, "data:text/html,x")).toBeNull();
    expect(firstSafeUrl("https://oa.example/1.pdf", "https://example.com")).toBe("https://oa.example/1.pdf");
  });
});
