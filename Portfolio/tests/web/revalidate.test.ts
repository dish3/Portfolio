/**
 * Tests for On-Demand ISR Revalidation Route (/api/revalidate).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { revalidatePathMock } = vi.hoisted(() => ({
  revalidatePathMock: vi.fn(),
}));

vi.mock("next/cache", () => ({
  revalidatePath: revalidatePathMock,
}));

import { POST } from "../../apps/web/app/api/revalidate/route";

function makeRequest(secret: string | null, pathParam: string | null) {
  const url = new URL("https://portfolio.example.test/api/revalidate");
  if (pathParam !== null) {
    url.searchParams.set("path", pathParam);
  }
  const headers = new Headers();
  if (secret !== null) {
    headers.set("x-revalidation-secret", secret);
  }
  return {
    headers,
    nextUrl: url,
  } as any;
}

describe("POST /api/revalidate", () => {
  const originalSecret = process.env.REVALIDATION_SECRET;

  beforeEach(() => {
    revalidatePathMock.mockReset();
  });

  afterEach(() => {
    if (originalSecret === undefined) {
      delete process.env.REVALIDATION_SECRET;
    } else {
      process.env.REVALIDATION_SECRET = originalSecret;
    }
  });

  it("fails closed with 503 when REVALIDATION_SECRET is missing or placeholder", async () => {
    delete process.env.REVALIDATION_SECRET;
    const missingRes = await POST(makeRequest("development_revalidation_secret", "/projects"));
    expect(missingRes.status).toBe(503);
    expect(revalidatePathMock).not.toHaveBeenCalled();

    process.env.REVALIDATION_SECRET = "development_revalidation_secret";
    const placeholderRes = await POST(makeRequest("development_revalidation_secret", "/projects"));
    expect(placeholderRes.status).toBe(503);
    expect(revalidatePathMock).not.toHaveBeenCalled();
  });

  it("rejects missing or invalid X-Revalidation-Secret header with 401", async () => {
    process.env.REVALIDATION_SECRET = "real_secret_token_value_12345";
    const res = await POST(makeRequest("wrong_secret", "/projects"));
    expect(res.status).toBe(401);
    expect(revalidatePathMock).not.toHaveBeenCalled();
  });

  it("rejects missing or non-relative path query parameter with 400", async () => {
    process.env.REVALIDATION_SECRET = "real_secret_token_value_12345";
    const badPathRes = await POST(makeRequest("real_secret_token_value_12345", "https://evil.test"));
    expect(badPathRes.status).toBe(400);

    const protocolRelativeRes = await POST(makeRequest("real_secret_token_value_12345", "//evil.test"));
    expect(protocolRelativeRes.status).toBe(400);
    expect(revalidatePathMock).not.toHaveBeenCalled();
  });

  it("revalidates valid path when secret matches and omits raw error details on failure", async () => {
    process.env.REVALIDATION_SECRET = "real_secret_token_value_12345";
    const okRes = await POST(makeRequest("real_secret_token_value_12345", "/projects"));
    expect(okRes.status).toBe(200);
    expect(revalidatePathMock).toHaveBeenCalledWith("/projects");

    revalidatePathMock.mockImplementationOnce(() => {
      throw new Error("internal cache path /secret/fs error");
    });
    const errRes = await POST(makeRequest("real_secret_token_value_12345", "/projects"));
    expect(errRes.status).toBe(500);
    const body = await errRes.json();
    expect(body.error).toBeUndefined();
    expect(JSON.stringify(body)).not.toContain("/secret/fs");
  });
});
