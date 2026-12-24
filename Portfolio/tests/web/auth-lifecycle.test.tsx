// @vitest-environment node
/**
 * Complete C2-E.5-D Admin Authentication Lifecycle Tests:
 * CSRF double-submit + Origin validation, Login, Rate Limiting (429),
 * Persistent Revocation + Idempotent Logout, Fail-Closed 503, and Login UI.
 */

import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

import { GET as getCsrfRoute } from "../../apps/web/app/api/auth/csrf/route";
import { POST as postLoginRoute } from "../../apps/web/app/api/auth/login/route";
import { POST as postLogoutRoute } from "../../apps/web/app/api/auth/logout/route";
import { GET as getPendingRoute } from "../../apps/web/app/api/admin/pending/route";
import AdminLoginPage from "../../apps/web/app/admin/login/page";
import {
  ADMIN_COOKIE_NAME,
  DEFAULT_ADMIN_SESSION_TTL_SECONDS,
  createAdminSessionToken,
  verifyAdminSessionDetails,
} from "../../apps/web/lib/auth";
import {
  ADMIN_CSRF_COOKIE_NAME,
  ADMIN_CSRF_HEADER_NAME,
  CSRF_TOKEN_TTL_SECONDS,
  createCsrfToken,
  verifyCsrfToken,
} from "../../apps/web/lib/csrf";

const TEST_SIGNING_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef";
const TEST_BACKEND_ADMIN_KEY = "server_only_admin_api_key_value_987654321";
const APP_ORIGIN = "https://portfolio.example.test";

function buildAuthRequest(
  pathname: string,
  options?: {
    method?: string;
    origin?: string | null;
    csrfCookie?: string;
    csrfHeader?: string;
    sessionCookie?: string;
    body?: unknown;
  }
): NextRequest {
  const headers = new Headers();
  if (options?.origin !== null) {
    headers.set("origin", options?.origin ?? APP_ORIGIN);
  }
  const cookiesList: string[] = [];
  if (options?.csrfCookie !== undefined) {
    cookiesList.push(`${ADMIN_CSRF_COOKIE_NAME}=${options.csrfCookie}`);
  }
  if (options?.sessionCookie !== undefined) {
    cookiesList.push(`${ADMIN_COOKIE_NAME}=${options.sessionCookie}`);
  }
  if (cookiesList.length > 0) {
    headers.set("cookie", cookiesList.join("; "));
  }
  if (options?.csrfHeader !== undefined) {
    headers.set(ADMIN_CSRF_HEADER_NAME, options.csrfHeader);
  }

  const init: RequestInit = {
    method: options?.method ?? "POST",
    headers,
  };
  if (options?.body !== undefined) {
    headers.set("content-type", "application/json");
    init.body = typeof options.body === "string" ? options.body : JSON.stringify(options.body);
  }
  return new NextRequest(`${APP_ORIGIN}${pathname}`, init);
}

describe("C2-E.5-D Admin Authentication Lifecycle", () => {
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
    const restore = (key: string, value: string | undefined) => {
      if (value === undefined) {
        delete mutableEnv[key];
      } else {
        mutableEnv[key] = value;
      }
    };
    restore("ADMIN_SESSION_SECRET", originalSessionSecret);
    restore("ADMIN_API_KEY", originalAdminApiKey);
    restore("NODE_ENV", originalNodeEnv);
    restore("VERCEL_ENV", originalVercelEnv);
    restore("BACKEND_API_URL", originalBackendUrl);
  });

  it("issues CSRF token with secure cookie attributes and rejects production access", async () => {
    const res = await getCsrfRoute(
      new NextRequest(`${APP_ORIGIN}/api/auth/csrf`, { method: "GET" })
    );
    expect(res.status).toBe(200);
    expect(res.headers.get("cache-control")).toContain("no-store");

    const data = (await res.json()) as { csrfToken: string };
    expect(typeof data.csrfToken).toBe("string");
    expect(data.csrfToken).toMatch(/^[0-9a-f]{32}\.\d+\.[A-Za-z0-9_-]{43}$/);
    expect(await verifyCsrfToken(data.csrfToken)).toBe(true);
    expect(await verifyCsrfToken(`csrf:v1.${data.csrfToken}`)).toBe(false);

    const csrfCookie = res.cookies.get(ADMIN_CSRF_COOKIE_NAME);
    expect(csrfCookie?.value).toBe(data.csrfToken);
    expect(csrfCookie?.httpOnly).toBe(true);
    expect(csrfCookie?.sameSite).toBe("lax");
    expect(csrfCookie?.path).toBe("/");
    expect(csrfCookie?.maxAge).toBe(CSRF_TOKEN_TTL_SECONDS);

    // Production/preview keeps auth disabled (503)
    mutableEnv.VERCEL_ENV = "preview";
    const prodRes = await getCsrfRoute(
      new NextRequest(`${APP_ORIGIN}/api/auth/csrf`, { method: "GET" })
    );
    expect(prodRes.status).toBe(503);
  });

  it("rejects login and logout requests with missing/cross-origin Origin or invalid CSRF", async () => {
    const validCsrf = await createCsrfToken();
    const fetchMock = vi.fn();
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const badLoginCases = [
      buildAuthRequest("/api/auth/login", {
        origin: null,
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "secret" },
      }),
      buildAuthRequest("/api/auth/login", {
        origin: "https://attacker.example",
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "secret" },
      }),
      buildAuthRequest("/api/auth/login", {
        origin: APP_ORIGIN,
        csrfCookie: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "secret" },
      }),
      buildAuthRequest("/api/auth/login", {
        origin: APP_ORIGIN,
        csrfCookie: validCsrf,
        csrfHeader: await createCsrfToken(),
        body: { email: "owner@nova-portfolio.test", password: "secret" },
      }),
      buildAuthRequest("/api/auth/login", {
        origin: APP_ORIGIN,
        csrfCookie: "tampered.token",
        csrfHeader: "tampered.token",
        body: { email: "owner@nova-portfolio.test", password: "secret" },
      }),
    ];

    for (const req of badLoginCases) {
      const res = await postLoginRoute(req);
      expect(res.status).toBe(403);
    }

    // Expired CSRF token rejected on logout
    const oldMs = Date.now() - (CSRF_TOKEN_TTL_SECONDS + 120) * 1000;
    const expiredCsrf = await createCsrfToken({ nowMs: oldMs });
    const badLogout = await postLogoutRoute(
      buildAuthRequest("/api/auth/logout", {
        origin: APP_ORIGIN,
        csrfCookie: expiredCsrf,
        csrfHeader: expiredCsrf,
      })
    );
    expect(badLogout.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("handles 401, 429 rate-limit, and 503 fail-closed login responses without issuing session cookies", async () => {
    const validCsrf = await createCsrfToken();

    // 1. Invalid credentials -> 401, no cookie
    globalThis.fetch = vi.fn(async () => {
      return new Response(JSON.stringify({ detail: "Invalid credentials." }), {
        status: 401,
        headers: { "content-type": "application/json" },
      });
    }) as unknown as typeof fetch;

    const badCredsRes = await postLoginRoute(
      buildAuthRequest("/api/auth/login", {
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "wrong" },
      })
    );
    expect(badCredsRes.status).toBe(401);
    expect(badCredsRes.cookies.get(ADMIN_COOKIE_NAME)).toBeUndefined();

    // 2. Rate limit -> 429 + Retry-After, no cookie
    globalThis.fetch = vi.fn(async () => {
      return new Response(JSON.stringify({ detail: "Too many attempts." }), {
        status: 429,
        headers: { "content-type": "application/json", "Retry-After": "900" },
      });
    }) as unknown as typeof fetch;

    const limitedRes = await postLoginRoute(
      buildAuthRequest("/api/auth/login", {
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "wrong" },
      })
    );
    expect(limitedRes.status).toBe(429);
    expect(limitedRes.headers.get("retry-after")).toBe("900");
    expect(limitedRes.cookies.get(ADMIN_COOKIE_NAME)).toBeUndefined();

    // 3. Backend unreachable -> 503, no cookie
    globalThis.fetch = vi.fn(async () => {
      throw new Error("ECONNREFUSED");
    }) as unknown as typeof fetch;

    const downRes = await postLoginRoute(
      buildAuthRequest("/api/auth/login", {
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "valid" },
      })
    );
    expect(downRes.status).toBe(503);
    expect(downRes.cookies.get(ADMIN_COOKIE_NAME)).toBeUndefined();
  });

  it("completes full login -> BFF access -> logout jti revocation -> replay rejection", async () => {
    const validCsrf = await createCsrfToken();
    const revokedJtis = new Set<string>();

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/api/v1/admin/auth/login")) {
        return new Response(
          JSON.stringify({
            authenticated: true,
            user: { id: "admin-owner", email: "owner@nova-portfolio.test", role: "admin" },
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/api/v1/admin/auth/sessions/revoke")) {
        const parsed = JSON.parse(String(init?.body)) as { jti: string };
        revokedJtis.add(parsed.jti.toLowerCase());
        return new Response(JSON.stringify({ jti: parsed.jti, revoked: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      const match = /\/api\/v1\/admin\/auth\/sessions\/([0-9a-f-]{36})$/i.exec(url);
      if (match) {
        const jti = match[1].toLowerCase();
        return new Response(JSON.stringify({ jti, revoked: revokedJtis.has(jti) }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.endsWith("/api/v1/admin/pending")) {
        return new Response(JSON.stringify([]), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "Unexpected route" }), { status: 404 });
    }) as unknown as typeof fetch;

    // 1. Login
    const loginRes = await postLoginRoute(
      buildAuthRequest("/api/auth/login", {
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        body: { email: "owner@nova-portfolio.test", password: "ValidPassword!123" },
      })
    );
    expect(loginRes.status).toBe(200);
    const loginJson = (await loginRes.json()) as Record<string, unknown>;
    expect(loginJson).toEqual({
      authenticated: true,
      user: { id: "admin-owner", email: "owner@nova-portfolio.test", role: "admin" },
    });
    expect(JSON.stringify(loginJson)).not.toContain(TEST_SIGNING_SECRET);

    const sessionCookie = loginRes.cookies.get(ADMIN_COOKIE_NAME);
    const rotatedCsrfCookie = loginRes.cookies.get(ADMIN_CSRF_COOKIE_NAME);
    expect(sessionCookie?.httpOnly).toBe(true);
    expect(sessionCookie?.sameSite).toBe("lax");
    expect(sessionCookie?.path).toBe("/");
    expect(sessionCookie?.maxAge).toBe(DEFAULT_ADMIN_SESSION_TTL_SECONDS);
    expect(rotatedCsrfCookie?.value).toBeTruthy();

    const details = await verifyAdminSessionDetails(sessionCookie?.value);
    expect(details?.jti).toMatch(/^[0-9a-f-]{36}$/);

    // 2. Access protected BFF route before logout
    const bffOk = await getPendingRoute(
      new NextRequest(`${APP_ORIGIN}/api/admin/pending`, {
        headers: { cookie: `${ADMIN_COOKIE_NAME}=${sessionCookie!.value}` },
      })
    );
    expect(bffOk.status).toBe(200);

    // 3. Logout persists jti revocation and clears both session & csrf cookies
    const logoutRes = await postLogoutRoute(
      buildAuthRequest("/api/auth/logout", {
        csrfCookie: rotatedCsrfCookie!.value,
        csrfHeader: rotatedCsrfCookie!.value,
        sessionCookie: sessionCookie!.value,
      })
    );
    expect(logoutRes.status).toBe(200);
    expect(revokedJtis.has(details!.jti)).toBe(true);
    expect(logoutRes.cookies.get(ADMIN_COOKIE_NAME)?.value).toBe("");
    expect(logoutRes.cookies.get(ADMIN_COOKIE_NAME)?.maxAge).toBe(0);
    expect(logoutRes.cookies.get(ADMIN_CSRF_COOKIE_NAME)?.maxAge).toBe(0);

    // 4. Replay of old cookie is rejected even before expiration
    const bffReplay = await getPendingRoute(
      new NextRequest(`${APP_ORIGIN}/api/admin/pending`, {
        headers: { cookie: `${ADMIN_COOKIE_NAME}=${sessionCookie!.value}` },
      })
    );
    expect(bffReplay.status).toBe(401);

    // 5. Idempotent second logout without session cookie succeeds cleanly
    const secondCsrf = await createCsrfToken();
    const secondLogout = await postLogoutRoute(
      buildAuthRequest("/api/auth/logout", {
        csrfCookie: secondCsrf,
        csrfHeader: secondCsrf,
      })
    );
    expect(secondLogout.status).toBe(200);
  });

  it("fails closed (503) on logout without clearing cookies if revocation store is unreachable and supports expired token revocation", async () => {
    const validCsrf = await createCsrfToken();
    const issuedAtMs = Date.now() - 120_000;
    const expiredToken = await createAdminSessionToken(
      { id: "admin-owner", email: "owner@nova-portfolio.test", role: "admin" },
      { ttlSeconds: 30, nowMs: issuedAtMs }
    );

    // Revocation DB offline -> 503 fail closed, do not clear cookies
    globalThis.fetch = vi.fn(async () => {
      return new Response(JSON.stringify({ detail: "db down" }), { status: 503 });
    }) as unknown as typeof fetch;

    const failedLogout = await postLogoutRoute(
      buildAuthRequest("/api/auth/logout", {
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        sessionCookie: expiredToken,
      })
    );
    expect(failedLogout.status).toBe(503);
    expect(failedLogout.cookies.get(ADMIN_COOKIE_NAME)).toBeUndefined();

    // Revocation DB reachable -> expired but validly signed session still records revocation and clears cookies
    const revokePayloads: Array<{ jti: string }> = [];
    globalThis.fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      revokePayloads.push(JSON.parse(String(init?.body)) as { jti: string });
      return new Response(JSON.stringify({ revoked: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }) as unknown as typeof fetch;

    const expiredLogout = await postLogoutRoute(
      buildAuthRequest("/api/auth/logout", {
        csrfCookie: validCsrf,
        csrfHeader: validCsrf,
        sessionCookie: expiredToken,
      })
    );
    expect(expiredLogout.status).toBe(200);
    expect(revokePayloads).toHaveLength(1);
    expect(expiredLogout.cookies.get(ADMIN_COOKIE_NAME)?.maxAge).toBe(0);
  });

  it("renders AdminLoginForm in test/dev and AdminDisabledState in production/preview", () => {
    const devHtml = renderToStaticMarkup(React.createElement(AdminLoginPage));
    expect(devHtml).toContain("NOVA OS Authentication");
    expect(devHtml).toContain("Admin Email");
    expect(devHtml).toContain("Sign In");
    expect(devHtml).not.toContain(TEST_SIGNING_SECRET);

    mutableEnv.VERCEL_ENV = "preview";
    const previewHtml = renderToStaticMarkup(React.createElement(AdminLoginPage));
    expect(previewHtml).toContain("Admin Portal Disabled");
    expect(previewHtml).not.toContain("Sign In");
  });
});
