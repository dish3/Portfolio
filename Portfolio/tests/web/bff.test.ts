// @vitest-environment node
/**
 * Server-Side Authenticated /api/admin/* BFF Authorization Tests (C2-E.5-C).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

import { GET as getPendingRoute } from "../../apps/web/app/api/admin/pending/route";
import { POST as postReviewRoute } from "../../apps/web/app/api/admin/pending/[changeId]/review/route";
import { GET as getConnectorsRoute } from "../../apps/web/app/api/admin/connectors/route";
import { middleware } from "../../apps/web/middleware";
import { handleAdminBffRequest } from "../../apps/web/lib/admin-bff";
import { ApiClient } from "../../apps/web/lib/api-client";
import { ADMIN_COOKIE_NAME, createAdminSessionToken } from "../../apps/web/lib/auth";

const TEST_SIGNING_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef";
const TEST_BACKEND_ADMIN_KEY = "server_only_admin_api_key_value_987654321";
const VALID_CHANGE_UUID = "11111111-2222-4333-8444-555555555555";

function buildBffRequest(
  pathname: string,
  options?: {
    method?: string;
    cookieValue?: string;
    headers?: Record<string, string>;
    body?: unknown;
  }
): NextRequest {
  const headers = new Headers(options?.headers);
  if (options?.cookieValue !== undefined) {
    headers.set("cookie", `${ADMIN_COOKIE_NAME}=${options.cookieValue}`);
  }
  const init: RequestInit = {
    method: options?.method ?? "GET",
    headers,
  };
  if (options?.body !== undefined) {
    headers.set("content-type", "application/json");
    init.body = typeof options.body === "string" ? options.body : JSON.stringify(options.body);
  }
  return new NextRequest(`https://portfolio.example.test${pathname}`, init);
}

describe("Authenticated /api/admin/* BFF Authorization", () => {
  const mutableEnv = process.env as Record<string, string | undefined>;
  const originalSessionSecret = mutableEnv.ADMIN_SESSION_SECRET;
  const originalAdminApiKey = mutableEnv.ADMIN_API_KEY;
  const originalNodeEnv = mutableEnv.NODE_ENV;
  const originalVercelEnv = mutableEnv.VERCEL_ENV;
  const originalBackendUrl = mutableEnv.BACKEND_API_URL;
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    mutableEnv.ADMIN_SESSION_SECRET = TEST_SIGNING_SECRET;
    mutableEnv.ADMIN_API_KEY = TEST_BACKEND_ADMIN_KEY;
    mutableEnv.NODE_ENV = "test";
    mutableEnv.BACKEND_API_URL = "http://127.0.0.1:8000";
    delete mutableEnv.VERCEL_ENV;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    const restore = (k: string, v: string | undefined) => {
      if (v === undefined) {
        delete mutableEnv[k];
      } else {
        mutableEnv[k] = v;
      }
    };
    restore("ADMIN_SESSION_SECRET", originalSessionSecret);
    restore("ADMIN_API_KEY", originalAdminApiKey);
    restore("NODE_ENV", originalNodeEnv);
    restore("VERCEL_ENV", originalVercelEnv);
    restore("BACKEND_API_URL", originalBackendUrl);
  });

  it("rejects unauthenticated, forged, and expired requests before calling backend", async () => {
    const fetchMock = vi.fn();
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    // 1. Middleware enforces 401 JSON (never 307) on unauthenticated /api/admin/*
    const mwUnauth = await middleware(buildBffRequest("/api/admin/pending"));
    expect(mwUnauth.status).toBe(401);

    // 2. Route handlers independently enforce 401 without calling backend
    expect((await getPendingRoute(buildBffRequest("/api/admin/pending"))).status).toBe(401);
    expect((await getConnectorsRoute(buildBffRequest("/api/admin/connectors"))).status).toBe(401);
    expect(
      (
        await postReviewRoute(
          buildBffRequest(`/api/admin/pending/${VALID_CHANGE_UUID}/review`, {
            method: "POST",
            body: { decision: "approved" },
          }),
          { params: Promise.resolve({ changeId: VALID_CHANGE_UUID }) }
        )
      ).status
    ).toBe(401);

    // 3. Forged session cookie rejected
    const forgedRes = await getPendingRoute(
      buildBffRequest("/api/admin/pending", { cookieValue: "forged.cookie" })
    );
    expect(forgedRes.status).toBe(401);

    // 4. Expired session cookie rejected
    const issuedAtMs = 1_700_000_000_000;
    const expiredToken = await createAdminSessionToken(
      { id: "admin-1", email: "admin@example.com", role: "admin" },
      { ttlSeconds: 30, nowMs: issuedAtMs }
    );
    const expiredRes = await handleAdminBffRequest(
      buildBffRequest("/api/admin/pending", { cookieValue: expiredToken }),
      { kind: "pending_list", method: "GET" },
      { fetchFn: fetchMock as unknown as typeof fetch, nowMs: issuedAtMs + 60_000 }
    );
    expect(expiredRes.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("ignores browser-supplied credentials and identity headers; injects only server ADMIN_API_KEY", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "owner@portfolio.test",
      role: "admin",
    });

    // Unauthenticated request carrying browser-supplied admin/identity headers still fails 401
    const unauthFetchMock = vi.fn();
    globalThis.fetch = unauthFetchMock as unknown as typeof fetch;
    const spoofedUnauth = await getPendingRoute(
      buildBffRequest("/api/admin/pending", {
        headers: {
          authorization: "Bearer client_spoofed_token",
          "x-admin-api-key": "client_spoofed_key",
          "x-admin-user": "spoofed_admin",
          "x-forwarded-user": "root",
        },
      })
    );
    expect(spoofedUnauth.status).toBe(401);
    expect(unauthFetchMock).not.toHaveBeenCalled();

    const upstreamCalls: Array<[string, RequestInit]> = [];
    const authFetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (/\/api\/v1\/admin\/auth\/sessions\/[0-9a-f-]{36}$/i.test(url)) {
        return new Response(JSON.stringify({ revoked: false }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      upstreamCalls.push([url, init ?? {}]);
      return new Response(JSON.stringify([{ id: VALID_CHANGE_UUID, entity_type: "project" }]), {
        status: 200,
        headers: {
          "content-type": "application/json",
          "x-admin-api-key": "should_not_pass_through",
        },
      });
    });
    globalThis.fetch = authFetchMock as unknown as typeof fetch;

    const authReq = buildBffRequest("/api/admin/pending", {
      cookieValue: validToken,
      headers: {
        authorization: "Bearer attacker_jwt",
        "x-admin-api-key": "attacker_supplied_key",
        "x-admin-user": "impersonated-user",
      },
    });
    const okRes = await getPendingRoute(authReq);
    expect(okRes.status).toBe(200);
    expect(okRes.headers.get("cache-control")).toBe("no-store");
    expect(okRes.headers.get("x-admin-api-key")).toBeNull();

    expect(upstreamCalls).toHaveLength(1);
    const [calledUrl, calledInit] = upstreamCalls[0];
    expect(calledUrl).toBe("http://127.0.0.1:8000/api/v1/admin/pending");
    expect(calledInit.method).toBe("GET");
    expect(calledInit.redirect).toBe("manual");

    const sentHeaders = calledInit.headers as Record<string, string>;
    expect(sentHeaders["X-Admin-API-Key"]).toBe(TEST_BACKEND_ADMIN_KEY);
    expect(sentHeaders.authorization).toBeUndefined();
    expect(sentHeaders.Authorization).toBeUndefined();
    expect(sentHeaders["x-admin-user"]).toBeUndefined();
  });

  it("redacts backend credential if leaked in upstream response and forwards allowlisted review/connectors", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "owner@portfolio.test",
      role: "admin",
    });

    const upstreamCalls: Array<[string, RequestInit]> = [];
    const upstreamResponses = [
      new Response(
        JSON.stringify({ detail: `Error using key ${TEST_BACKEND_ADMIN_KEY}` }),
        { status: 500, headers: { "content-type": "application/json" } }
      ),
      new Response(JSON.stringify([{ platform: "github", enabled: true }]), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
      new Response(JSON.stringify({ id: VALID_CHANGE_UUID, decision: "approved" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    ];

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (/\/api\/v1\/admin\/auth\/sessions\/[0-9a-f-]{36}$/i.test(url)) {
        return new Response(JSON.stringify({ revoked: false }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      upstreamCalls.push([url, init ?? {}]);
      return upstreamResponses.shift() as Response;
    });

    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const leakedErrRes = await getPendingRoute(
      buildBffRequest("/api/admin/pending", { cookieValue: validToken })
    );
    expect(leakedErrRes.status).toBe(500);
    const leakedBody = JSON.stringify(await leakedErrRes.json());
    expect(leakedBody).not.toContain(TEST_BACKEND_ADMIN_KEY);
    expect(leakedBody).toContain("[REDACTED]");

    const connRes = await getConnectorsRoute(
      buildBffRequest("/api/admin/connectors", { cookieValue: validToken })
    );
    expect(connRes.status).toBe(200);
    expect(upstreamCalls[1][0]).toBe("http://127.0.0.1:8000/api/v1/admin/connectors");

    const reviewRes = await postReviewRoute(
      buildBffRequest(`/api/admin/pending/${VALID_CHANGE_UUID}/review`, {
        method: "POST",
        cookieValue: validToken,
        body: {
          decision: "approved",
          patch: { title: "Safe Title" },
          unexpected_role: "superuser",
        },
      }),
      { params: Promise.resolve({ changeId: VALID_CHANGE_UUID }) }
    );
    expect(reviewRes.status).toBe(200);
    expect(upstreamCalls[2][0]).toBe(
      `http://127.0.0.1:8000/api/v1/admin/pending/${VALID_CHANGE_UUID}/review`
    );
    const forwardedBody = JSON.parse(String(upstreamCalls[2][1].body));
    expect(forwardedBody).toEqual({
      decision: "approved",
      patch: { title: "Safe Title" },
    });
  });

  it("rejects disallowed HTTP methods, invalid UUIDs, query params, and disallowed payloads before upstream forward", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "owner@portfolio.test",
      role: "admin",
    });
    const upstreamCalls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (/\/api\/v1\/admin\/auth\/sessions\/[0-9a-f-]{36}$/i.test(url)) {
        return new Response(JSON.stringify({ revoked: false }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      upstreamCalls.push(url);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    // Disallowed method
    const wrongMethodRes = await handleAdminBffRequest(
      buildBffRequest("/api/admin/pending", { method: "DELETE", cookieValue: validToken }),
      { kind: "pending_list", method: "GET" },
      { fetchFn: fetchMock as unknown as typeof fetch }
    );
    expect(wrongMethodRes.status).toBe(405);

    // Path traversal / non-UUID changeId
    for (const badId of ["../connectors", "not-a-uuid", `${VALID_CHANGE_UUID}?admin=1`]) {
      const badIdRes = await postReviewRoute(
        buildBffRequest(`/api/admin/pending/${encodeURIComponent(badId)}/review`, {
          method: "POST",
          cookieValue: validToken,
          body: { decision: "approved" },
        }),
        { params: Promise.resolve({ changeId: badId }) }
      );
      expect(badIdRes.status).toBe(400);
    }

    // Unexpected query parameter
    const queryRes = await getPendingRoute(
      buildBffRequest("/api/admin/pending?override=true", { cookieValue: validToken })
    );
    expect(queryRes.status).toBe(400);

    // Invalid review decision
    const badDecisionRes = await postReviewRoute(
      buildBffRequest(`/api/admin/pending/${VALID_CHANGE_UUID}/review`, {
        method: "POST",
        cookieValue: validToken,
        body: { decision: "force_publish" },
      }),
      { params: Promise.resolve({ changeId: VALID_CHANGE_UUID }) }
    );
    expect(badDecisionRes.status).toBe(400);
    expect(upstreamCalls).toHaveLength(0);
  });

  it("rejects revoked sessions with 401 and fails closed with 503 when revocation store is unavailable", async () => {
    const jti = "11111111-2222-4333-8444-555555555555";
    const validToken = await createAdminSessionToken(
      { id: "admin-1", email: "owner@portfolio.test", role: "admin" },
      { jti }
    );

    const upstreamCalls: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/v1/admin/auth/sessions/")) {
        return new Response(JSON.stringify({ jti, revoked: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      upstreamCalls.push(url);
      return new Response(JSON.stringify([]), { status: 200 });
    }) as unknown as typeof fetch;

    expect((await middleware(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status).toBe(401);
    expect((await getPendingRoute(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status).toBe(401);
    expect(upstreamCalls).toHaveLength(0);

    globalThis.fetch = vi.fn(async () => {
      return new Response(JSON.stringify({ detail: "db offline" }), { status: 503 });
    }) as unknown as typeof fetch;

    expect((await middleware(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status).toBe(503);
    expect((await getPendingRoute(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status).toBe(503);
  });

  it("fails closed in production and when ADMIN_API_KEY is missing without calling backend", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "owner@portfolio.test",
      role: "admin",
    });
    const fetchMock = vi.fn();
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    // Missing ADMIN_API_KEY -> 503
    delete mutableEnv.ADMIN_API_KEY;
    expect(
      (await getPendingRoute(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status
    ).toBe(503);

    // Production/preview keeps BFF disabled (503) even with valid cookie and key
    mutableEnv.ADMIN_API_KEY = TEST_BACKEND_ADMIN_KEY;
    mutableEnv.VERCEL_ENV = "preview";
    expect((await middleware(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status).toBe(503);
    expect(
      (await getPendingRoute(buildBffRequest("/api/admin/pending", { cookieValue: validToken }))).status
    ).toBe(503);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("routes ApiClient.getPendingChanges through same-origin /api/admin/pending without bearer tokens", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(
      new Response(JSON.stringify([]), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await ApiClient.getPendingChanges();
    expect(fetchMock).toHaveBeenCalledWith("/api/admin/pending", {
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
  });
});
