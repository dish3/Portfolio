// @vitest-environment node
/**
 * Admin Dashboard Route, Middleware, Environment Detection, Cryptographic Session,
 * and Server Component Authorization Tests (C2-E.5-C).
 */

import { Buffer } from "node:buffer";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

const { cookiesMock, headersMock, redirectMock, usePathnameMock } = vi.hoisted(() => ({
  cookiesMock: vi.fn(),
  headersMock: vi.fn(),
  redirectMock: vi.fn((url: string) => {
    const err = new Error(`NEXT_REDIRECT:${url}`);
    (err as Error & { digest?: string }).digest = `NEXT_REDIRECT;replace;${url};307;`;
    throw err;
  }),
  usePathnameMock: vi.fn(() => "/admin"),
}));

vi.mock("next/headers", () => ({
  cookies: cookiesMock,
  headers: headersMock,
}));

vi.mock("next/navigation", () => ({
  redirect: redirectMock,
  usePathname: usePathnameMock,
}));

import AdminLayout from "../../apps/web/app/admin/layout";
import AdminDashboardPage from "../../apps/web/app/admin/page";
import PendingApprovalsPage from "../../apps/web/app/admin/pending/page";
import AdminProjectsPage from "../../apps/web/app/admin/projects/page";
import AdminConnectorsPage from "../../apps/web/app/admin/connectors/page";
import AdminLoginPage from "../../apps/web/app/admin/login/page";
import { middleware } from "../../apps/web/middleware";
import {
  ADMIN_COOKIE_NAME,
  ADMIN_LOGIN_FLOW_IMPLEMENTED,
  MAX_CLOCK_SKEW_SECONDS,
  createAdminSessionToken,
  getAdminSession,
  getAdminSessionCookieOptions,
  isProductionAdminDisabled,
  isValidAdminSessionSecret,
  verifyAdminSession,
  verifyAdminSessionToken,
} from "../../apps/web/lib/auth";
import { AdminSidebar } from "../../apps/web/components/admin/admin-sidebar";
import {
  classifyRuntimeEnvironment,
  isProductionLikeEnvironment,
} from "../../apps/web/lib/env";
import { getServerAdminSession } from "../../apps/web/lib/admin-server-auth";

const TEST_SIGNING_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef";
const TEST_BACKEND_ADMIN_KEY = "server_only_admin_api_key_value_987654321";

function mockActiveRevocationFetch(revokedSet: Set<string> = new Set()): typeof fetch {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const match = /\/api\/v1\/admin\/auth\/sessions\/([0-9a-f-]{36})$/i.exec(url);
    if (match) {
      const jti = match[1].toLowerCase();
      return new Response(JSON.stringify({ jti, revoked: revokedSet.has(jti) }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ detail: "Unexpected fetch call in admin.test.tsx" }), {
      status: 500,
      headers: { "content-type": "application/json" },
    });
  }) as unknown as typeof fetch;
}

function buildAdminRequest(
  pathname: string,
  options?: { cookieValue?: string; bearerToken?: string; extraHeaders?: Record<string, string> }
): NextRequest {
  const headers = new Headers();
  if (options?.cookieValue !== undefined) {
    headers.set("cookie", `${ADMIN_COOKIE_NAME}=${options.cookieValue}`);
  }
  if (options?.bearerToken !== undefined) {
    headers.set("authorization", `Bearer ${options.bearerToken}`);
  }
  if (options?.extraHeaders) {
    for (const [k, v] of Object.entries(options.extraHeaders)) {
      headers.set(k, v);
    }
  }
  return new NextRequest(`https://portfolio.example.test${pathname}`, { headers });
}

async function signRawSegment(payloadSegment: string, secret: string): Promise<string> {
  const key = await globalThis.crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sigBuf = await globalThis.crypto.subtle.sign(
    "HMAC",
    key,
    new TextEncoder().encode(payloadSegment)
  );
  return Buffer.from(sigBuf).toString("base64url");
}

describe("Admin Dashboard Pages", () => {
  it("exports valid React components for all admin routes", () => {
    expect(typeof AdminLayout).toBe("function");
    expect(typeof AdminDashboardPage).toBe("function");
    expect(typeof PendingApprovalsPage).toBe("function");
    expect(typeof AdminProjectsPage).toBe("function");
    expect(typeof AdminConnectorsPage).toBe("function");
    expect(typeof AdminLoginPage).toBe("function");
  });

  it("keeps ADMIN_LOGIN_FLOW_IMPLEMENTED disabled for C2-E.5-C", () => {
    expect(ADMIN_LOGIN_FLOW_IMPLEMENTED).toBe(false);
  });
});

describe("Environment Classification & Fail-Closed Precedence", () => {
  it("treats explicit development and test environments as non-production-like", () => {
    expect(classifyRuntimeEnvironment({ NODE_ENV: "development" })).toMatchObject({
      kind: "development",
      isProductionLike: false,
      isProduction: false,
    });
    expect(classifyRuntimeEnvironment({ ENVIRONMENT: "development" })).toMatchObject({
      kind: "development",
      isProductionLike: false,
    });
    expect(classifyRuntimeEnvironment({ NODE_ENV: "test" })).toMatchObject({
      kind: "test",
      isProductionLike: false,
    });
  });

  it("treats production, Vercel preview, and staging as production-like", () => {
    expect(classifyRuntimeEnvironment({ NODE_ENV: "production" })).toMatchObject({
      kind: "production",
      isProduction: true,
      isProductionLike: true,
    });
    expect(classifyRuntimeEnvironment({ VERCEL_ENV: "preview", NODE_ENV: "development" })).toMatchObject({
      kind: "preview",
      isPreviewOrStaging: true,
      isProductionLike: true,
      hasConflictingSignals: true,
    });
    expect(classifyRuntimeEnvironment({ ENVIRONMENT: "staging", NODE_ENV: "test" })).toMatchObject({
      kind: "staging",
      isPreviewOrStaging: true,
      isProductionLike: true,
      hasConflictingSignals: true,
    });
  });

  it("fails closed on missing environment variables and prevents development overrides", () => {
    expect(classifyRuntimeEnvironment({})).toMatchObject({
      kind: "unknown",
      isProductionLike: true,
    });
    expect(isProductionLikeEnvironment({})).toBe(true);
    expect(isProductionLikeEnvironment({ VERCEL: "1", NODE_ENV: "development" })).toBe(true);

    // Explicit development must never override VERCEL_ENV=production or ENVIRONMENT=production
    const overrideAttempt = classifyRuntimeEnvironment({
      NODE_ENV: "development",
      ENVIRONMENT: "development",
      VERCEL_ENV: "production",
    });
    expect(overrideAttempt.kind).toBe("production");
    expect(overrideAttempt.isProduction).toBe(true);
    expect(overrideAttempt.isProductionLike).toBe(true);
    expect(overrideAttempt.hasConflictingSignals).toBe(true);

    expect(
      isProductionAdminDisabled({
        NODE_ENV: "development",
        VERCEL_ENV: "production",
      })
    ).toBe(true);
    expect(
      isProductionAdminDisabled({
        NODE_ENV: "development",
        VERCEL_ENV: "preview",
      })
    ).toBe(true);
  });
});

describe("Admin Session Authentication, Web Crypto Verification & Middleware", () => {
  const mutableEnv = process.env as Record<string, string | undefined>;
  const originalSecret = mutableEnv.ADMIN_SESSION_SECRET;
  const originalAdminApiKey = mutableEnv.ADMIN_API_KEY;
  const originalBackendUrl = mutableEnv.BACKEND_API_URL;
  const originalNodeEnv = mutableEnv.NODE_ENV;
  const originalVercelEnv = mutableEnv.VERCEL_ENV;
  const originalVercel = mutableEnv.VERCEL;
  const originalAppEnv = mutableEnv.ENVIRONMENT;
  const originalBypass = mutableEnv.ADMIN_BYPASS_DEV;
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    mutableEnv.ADMIN_SESSION_SECRET = TEST_SIGNING_SECRET;
    mutableEnv.ADMIN_API_KEY = TEST_BACKEND_ADMIN_KEY;
    mutableEnv.BACKEND_API_URL = "http://127.0.0.1:8000";
    mutableEnv.NODE_ENV = "test";
    delete mutableEnv.VERCEL_ENV;
    delete mutableEnv.VERCEL;
    delete mutableEnv.ENVIRONMENT;
    delete mutableEnv.ADMIN_BYPASS_DEV;

    globalThis.fetch = mockActiveRevocationFetch();
    cookiesMock.mockReset();
    headersMock.mockReset();
    redirectMock.mockClear();
    usePathnameMock.mockReturnValue("/admin");
    cookiesMock.mockResolvedValue({ get: () => undefined });
    headersMock.mockResolvedValue(new Headers());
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
    restore("ADMIN_SESSION_SECRET", originalSecret);
    restore("ADMIN_API_KEY", originalAdminApiKey);
    restore("BACKEND_API_URL", originalBackendUrl);
    restore("NODE_ENV", originalNodeEnv);
    restore("VERCEL_ENV", originalVercelEnv);
    restore("VERCEL", originalVercel);
    restore("ENVIRONMENT", originalAppEnv);
    restore("ADMIN_BYPASS_DEV", originalBypass);
  });

  it("verifies tokens via Web Crypto crypto.subtle.verify", async () => {
    const verifySpy = vi.spyOn(globalThis.crypto.subtle, "verify");
    try {
      const token = await createAdminSessionToken({
        id: "admin-1",
        email: "admin@example.com",
        role: "admin",
      });
      const verified = await verifyAdminSessionToken(token);
      expect(verified).toEqual({
        id: "admin-1",
        email: "admin@example.com",
        role: "admin",
      });
      expect(verifySpy).toHaveBeenCalledTimes(1);
      expect(verifySpy.mock.calls[0][0]).toBe("HMAC");
    } finally {
      verifySpy.mockRestore();
    }
  });

  it("rejects missing cookie", async () => {
    const req = buildAdminRequest("/admin/pending");
    expect(await verifyAdminSession(req)).toBe(false);
    expect(await getAdminSession(req)).toBeNull();

    const res = await middleware(req);
    expect(res.status).toBe(307);
    expect(res.headers.get("location")).toContain("/admin/login");
  });

  it("rejects arbitrary cookies and malformed tokens", async () => {
    for (const badCookie of [
      "valid_session",
      "admin",
      "eyJmb28iOiJiYXIifQ",
      "eyJmb28iOiJiYXIifQ.",
      ".signatureonly",
      "eyJmb28iOiJiYXIifQ.fake",
      "abc.def.ghi",
      "a".repeat(4100) + "." + "b".repeat(43),
    ]) {
      const req = buildAdminRequest("/admin/pending", { cookieValue: badCookie });
      expect(await verifyAdminSession(req)).toBe(false);
      expect(await verifyAdminSessionToken(badCookie)).toBeNull();
    }
  });

  it("rejects arbitrary Bearer token and ignores Authorization Bearer header", async () => {
    const arbitraryBearerReq = buildAdminRequest("/admin/pending", {
      bearerToken: "arbitrary-bearer-token",
    });
    expect(await verifyAdminSession(arbitraryBearerReq)).toBe(false);

    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "admin@example.com",
      role: "admin",
    });
    const signedBearerOnlyReq = buildAdminRequest("/admin/pending", {
      bearerToken: validToken,
    });
    expect(await verifyAdminSession(signedBearerOnlyReq)).toBe(false);
  });

  it("rejects invalid and tampered signatures", async () => {
    const token = await createAdminSessionToken({
      id: "admin-1",
      email: "admin@example.com",
      role: "admin",
    });
    const [payloadSegment, signatureSegment] = token.split(".");
    const flippedChar = signatureSegment[0] === "A" ? "B" : "A";
    const invalidSigToken = `${payloadSegment}.${flippedChar}${signatureSegment.slice(1)}`;

    const req = buildAdminRequest("/admin/pending", { cookieValue: invalidSigToken });
    expect(await verifyAdminSession(req)).toBe(false);
    expect(await verifyAdminSessionToken(invalidSigToken)).toBeNull();
  });

  it("rejects missing signature, missing/invalid jti, excessive lifetime, or invalid algorithm even if signed", async () => {
    const nowSec = Math.floor(Date.now() / 1000);
    const validJti = "11111111-2222-4333-8444-555555555555";
    const badPayloads = [
      { v: 1, alg: "HS256", sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 300 },
      { v: 1, alg: "HS256", jti: "not-a-uuid", sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 300 },
      { v: 1, alg: "HS256", jti: validJti, sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 999999 },
      { v: 1, alg: "none", jti: validJti, sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 300 },
      { v: 1, alg: "HS512", jti: validJti, sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 300 },
      { v: 1, jti: validJti, sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 300 },
      { v: 2, alg: "HS256", jti: validJti, sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec + 300 },
      { v: 1, alg: "HS256", jti: validJti, sub: "user-1", email: "a@b.test", role: "viewer", iat: nowSec, exp: nowSec + 300 },
      { v: 1, alg: "HS256", jti: validJti, sub: "admin-1", email: "a@b.test", role: "admin", iat: nowSec, exp: nowSec },
    ];

    for (const payload of badPayloads) {
      const seg = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
      const sig = await signRawSegment(seg, TEST_SIGNING_SECRET);
      expect(await verifyAdminSessionToken(`${seg}.${sig}`)).toBeNull();
      expect(await verifyAdminSessionToken(seg)).toBeNull();
    }
  });

  it("rejects expired sessions and future-issued sessions beyond clock skew", async () => {
    const baseMs = 1_700_000_000_000;
    const token = await createAdminSessionToken(
      {
        id: "admin-1",
        email: "admin@example.com",
        role: "admin",
      },
      { ttlSeconds: 60, nowMs: baseMs }
    );

    const req = buildAdminRequest("/admin/pending", { cookieValue: token });
    expect(await verifyAdminSession(req, { nowMs: baseMs + 59_000 })).toBe(true);
    expect(await verifyAdminSession(req, { nowMs: baseMs + 60_000 })).toBe(false);
    expect(await verifyAdminSession(req, { nowMs: baseMs + 120_000 })).toBe(false);

    // Within allowed skew (<= 60s ahead): accepted; beyond skew (> 60s ahead): rejected
    expect(await verifyAdminSession(req, { nowMs: baseMs - MAX_CLOCK_SKEW_SECONDS * 1000 })).toBe(true);
    expect(
      await verifyAdminSession(req, { nowMs: baseMs - (MAX_CLOCK_SKEW_SECONDS + 1) * 1000 })
    ).toBe(false);
  });

  it("rejects tampered session payload", async () => {
    const token = await createAdminSessionToken({
      id: "admin-1",
      email: "admin@example.com",
      role: "admin",
    });
    const [, signatureSegment] = token.split(".");
    const tamperedPayload = Buffer.from(
      JSON.stringify({
        v: 1,
        alg: "HS256",
        sub: "attacker-999",
        email: "attacker@evil.test",
        role: "admin",
        iat: Math.floor(Date.now() / 1000),
        exp: Math.floor(Date.now() / 1000) + 3600,
      }),
      "utf8"
    ).toString("base64url");

    const tamperedToken = `${tamperedPayload}.${signatureSegment}`;
    const req = buildAdminRequest("/admin/pending", { cookieValue: tamperedToken });
    expect(await verifyAdminSession(req)).toBe(false);
  });

  it("accepts valid signed session and populates verified user", async () => {
    const nowMs = Date.now();
    const token = await createAdminSessionToken(
      {
        id: "admin-primary",
        email: "owner@portfolio.test",
        role: "admin",
      },
      { ttlSeconds: 3600, nowMs }
    );
    const req = buildAdminRequest("/admin/pending", { cookieValue: token });
    expect(await verifyAdminSession(req, { nowMs })).toBe(true);
    expect(await getAdminSession(req, { nowMs })).toEqual({
      id: "admin-primary",
      email: "owner@portfolio.test",
      role: "admin",
    });

    const middlewareRes = await middleware(req);
    expect(middlewareRes.status).toBe(200);
    expect(middlewareRes.headers.get("location")).toBeNull();
  });

  it("rejects missing or placeholder production signing secrets without leaking values", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "admin@example.com",
      role: "admin",
    });

    for (const envPatch of [
      { NODE_ENV: "production" },
      { NODE_ENV: "development", VERCEL_ENV: "preview" },
      { NODE_ENV: "test", ENVIRONMENT: "staging" },
    ]) {
      mutableEnv.NODE_ENV = envPatch.NODE_ENV;
      if (envPatch.VERCEL_ENV) {
        mutableEnv.VERCEL_ENV = envPatch.VERCEL_ENV;
      } else {
        delete mutableEnv.VERCEL_ENV;
      }
      if (envPatch.ENVIRONMENT) {
        mutableEnv.ENVIRONMENT = envPatch.ENVIRONMENT;
      } else {
        delete mutableEnv.ENVIRONMENT;
      }

      for (const badSecret of [
        undefined,
        "",
        "short_secret",
        "development_jwt_secret_key_32_characters_minimum",
        "generate_a_secure_admin_session_secret_32_chars_min",
        "your_custom_secret_value_1234567890abcdef",
      ]) {
        if (badSecret === undefined) {
          delete mutableEnv.ADMIN_SESSION_SECRET;
        } else {
          mutableEnv.ADMIN_SESSION_SECRET = badSecret;
        }

        expect(isValidAdminSessionSecret(badSecret)).toBe(false);
        await expect(
          createAdminSessionToken({ id: "admin-1", email: "admin@example.com", role: "admin" })
        ).rejects.toThrow(/missing or invalid/);

        const req = buildAdminRequest("/admin", { cookieValue: validToken });
        expect(await verifyAdminSession(req)).toBe(false);
      }
    }
  });

  it("fails closed in production and Vercel preview, ignores dev bypass flags, and strips spoofed login hints", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "admin@example.com",
      role: "admin",
    });

    // Even in non-production, ADMIN_BYPASS_DEV must not bypass authentication
    mutableEnv.NODE_ENV = "development";
    mutableEnv.ADMIN_BYPASS_DEV = "true";
    const devBypassRes = await middleware(buildAdminRequest("/admin"));
    expect(devBypassRes.status).toBe(307);
    expect(devBypassRes.headers.get("location")).toContain("/admin/login");

    // In production, preview, or staging, /admin stays disabled (503) even with valid cookie
    for (const prodPatch of [
      { NODE_ENV: "production" },
      { NODE_ENV: "development", VERCEL_ENV: "preview" },
      { NODE_ENV: "development", VERCEL_ENV: "production" },
    ]) {
      mutableEnv.NODE_ENV = prodPatch.NODE_ENV;
      if (prodPatch.VERCEL_ENV) {
        mutableEnv.VERCEL_ENV = prodPatch.VERCEL_ENV;
      } else {
        delete mutableEnv.VERCEL_ENV;
      }

      delete mutableEnv.ADMIN_SESSION_SECRET;
      expect((await middleware(buildAdminRequest("/admin/pending"))).status).toBe(503);

      mutableEnv.ADMIN_SESSION_SECRET = TEST_SIGNING_SECRET;
      expect(
        (await middleware(buildAdminRequest("/admin/pending", { cookieValue: validToken }))).status
      ).toBe(503);
    }

    // /admin/login remains accessible in non-production and middleware marks x-nova-public-login
    mutableEnv.NODE_ENV = "development";
    delete mutableEnv.VERCEL_ENV;
    const loginRes = await middleware(buildAdminRequest("/admin/login"));
    expect(loginRes.status).toBe(200);
    expect(loginRes.headers.get("x-middleware-request-x-nova-public-login")).toBe("1");

    // Authenticated non-login request strips any client-supplied x-nova-public-login header
    const authProtectedRes = await middleware(
      buildAdminRequest("/admin/pending", {
        cookieValue: validToken,
        extraHeaders: { "x-nova-public-login": "1" },
      })
    );
    expect(authProtectedRes.status).toBe(200);
    expect(authProtectedRes.headers.get("x-middleware-request-x-nova-public-login")).toBeNull();
  });

  it("configures secure HttpOnly cookie attributes covering /admin and /api/admin", () => {
    mutableEnv.NODE_ENV = "production";
    const prodCookie = getAdminSessionCookieOptions(3600);
    expect(prodCookie).toEqual({
      name: ADMIN_COOKIE_NAME,
      httpOnly: true,
      secure: true,
      sameSite: "lax",
      path: "/",
      maxAge: 3600,
    });

    mutableEnv.NODE_ENV = "development";
    mutableEnv.VERCEL_ENV = "preview";
    expect(getAdminSessionCookieOptions(3600).secure).toBe(true);

    delete mutableEnv.VERCEL_ENV;
    const devCookie = getAdminSessionCookieOptions(3600);
    expect(devCookie.httpOnly).toBe(true);
    expect(devCookie.secure).toBe(false);
    expect(devCookie.sameSite).toBe("lax");
    expect(devCookie.path).toBe("/");
  });
});

describe("Server Component Authorization (Independent of Middleware)", () => {
  const mutableEnv = process.env as Record<string, string | undefined>;
  const originalSecret = mutableEnv.ADMIN_SESSION_SECRET;
  const originalAdminApiKey = mutableEnv.ADMIN_API_KEY;
  const originalBackendUrl = mutableEnv.BACKEND_API_URL;
  const originalNodeEnv = mutableEnv.NODE_ENV;
  const originalVercelEnv = mutableEnv.VERCEL_ENV;
  const originalAppEnv = mutableEnv.ENVIRONMENT;
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    mutableEnv.ADMIN_SESSION_SECRET = TEST_SIGNING_SECRET;
    mutableEnv.ADMIN_API_KEY = TEST_BACKEND_ADMIN_KEY;
    mutableEnv.BACKEND_API_URL = "http://127.0.0.1:8000";
    mutableEnv.NODE_ENV = "test";
    delete mutableEnv.VERCEL_ENV;
    delete mutableEnv.ENVIRONMENT;

    globalThis.fetch = mockActiveRevocationFetch();
    cookiesMock.mockReset();
    headersMock.mockReset();
    redirectMock.mockClear();
    usePathnameMock.mockReturnValue("/admin");
    cookiesMock.mockResolvedValue({ get: () => undefined });
    headersMock.mockResolvedValue(new Headers());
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
    restore("ADMIN_SESSION_SECRET", originalSecret);
    restore("ADMIN_API_KEY", originalAdminApiKey);
    restore("BACKEND_API_URL", originalBackendUrl);
    restore("NODE_ENV", originalNodeEnv);
    restore("VERCEL_ENV", originalVercelEnv);
    restore("ENVIRONMENT", originalAppEnv);
  });

  it("rejects unauthenticated, invalid, and expired sessions in getServerAdminSession and protected pages", async () => {
    // 1. Missing cookie
    expect(await getServerAdminSession()).toEqual({
      status: "unauthenticated",
      authenticated: false,
      user: null,
      reason: "missing_or_invalid_session",
    });

    await expect(AdminDashboardPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
    await expect(PendingApprovalsPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
    await expect(AdminProjectsPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
    await expect(AdminConnectorsPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
    await expect(
      AdminLayout({ children: React.createElement("div", null, "Protected Child") })
    ).rejects.toThrow("NEXT_REDIRECT:/admin/login");

    // 2. Invalid/forged cookie
    cookiesMock.mockResolvedValue({
      get: (name: string) => (name === ADMIN_COOKIE_NAME ? { value: "forged.token" } : undefined),
    });
    expect((await getServerAdminSession()).status).toBe("unauthenticated");
    await expect(AdminDashboardPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");

    // 3. Expired session cookie
    const issuedAtMs = 1_700_000_000_000;
    const expiredToken = await createAdminSessionToken(
      { id: "admin-1", email: "admin@example.com", role: "admin" },
      { ttlSeconds: 30, nowMs: issuedAtMs }
    );
    cookiesMock.mockResolvedValue({
      get: (name: string) => (name === ADMIN_COOKIE_NAME ? { value: expiredToken } : undefined),
    });
    expect(
      await getServerAdminSession({ nowMs: issuedAtMs + 60_000 })
    ).toMatchObject({ status: "unauthenticated" });
    await expect(PendingApprovalsPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
  });

  it("renders AdminLayout and protected Server Components only when session is cryptographically valid", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-42",
      email: "owner@portfolio.test",
      role: "admin",
    });
    cookiesMock.mockResolvedValue({
      get: (name: string) => (name === ADMIN_COOKIE_NAME ? { value: validToken } : undefined),
    });

    const resolved = await getServerAdminSession();
    expect(resolved).toEqual({
      status: "authenticated",
      authenticated: true,
      user: { id: "admin-42", email: "owner@portfolio.test", role: "admin" },
    });

    const layoutEl = await AdminLayout({
      children: React.createElement("div", null, "Protected Body Marker"),
    });
    const layoutHtml = renderToStaticMarkup(layoutEl);
    expect(layoutHtml).toContain("Protected Body Marker");
    expect(layoutHtml).toContain("Pending Approvals");

    const dashboardHtml = renderToStaticMarkup(await AdminDashboardPage());
    expect(dashboardHtml).toContain("Admin Control Surface");
  });

  it("keeps /admin/login accessible without session and without sidebar or redirect loop", async () => {
    // Public login page renders cleanly without any cookie
    const loginHtml = renderToStaticMarkup(React.createElement(AdminLoginPage));
    expect(loginHtml).toContain("NOVA OS Authentication");
    expect(loginHtml).not.toContain("Pending Approvals");

    // AdminLayout renders public login child cleanly without AdminSidebar when middleware marks login route
    headersMock.mockResolvedValue(new Headers({ "x-nova-public-login": "1" }));
    const layoutWithLoginHtml = renderToStaticMarkup(
      await AdminLayout({ children: React.createElement(AdminLoginPage) })
    );
    expect(layoutWithLoginHtml).toContain("NOVA OS Authentication");
    expect(layoutWithLoginHtml).not.toContain("Pending Approvals");
    expect(redirectMock).not.toHaveBeenCalled();

    // Spoofing x-nova-public-login still cannot render protected Server Components without a session
    await expect(AdminDashboardPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
  });

  it("fails closed in Server Components during production or preview without rendering protected data", async () => {
    const validToken = await createAdminSessionToken({
      id: "admin-1",
      email: "owner@portfolio.test",
      role: "admin",
    });
    cookiesMock.mockResolvedValue({
      get: (name: string) => (name === ADMIN_COOKIE_NAME ? { value: validToken } : undefined),
    });

    mutableEnv.VERCEL_ENV = "preview";
    mutableEnv.NODE_ENV = "development";

    expect(await getServerAdminSession()).toEqual({
      status: "disabled",
      authenticated: false,
      user: null,
      reason: "production_admin_disabled",
    });

    const layoutHtml = renderToStaticMarkup(
      await AdminLayout({
        children: React.createElement("div", null, "Secret Dashboard"),
      })
    );
    expect(layoutHtml).toContain("Admin Portal Disabled");
    expect(layoutHtml).not.toContain("Secret Dashboard");
    expect(layoutHtml).not.toContain("Pending Approvals");

    const dashboardHtml = renderToStaticMarkup(await AdminDashboardPage());
    expect(dashboardHtml).toContain("Admin Portal Disabled");
    expect(dashboardHtml).not.toContain("Admin Control Surface");
  });

  it("rejects revoked sessions and fails closed (503/disabled) when revocation store is unavailable", async () => {
    const revokedJti = "22222222-3333-4444-8555-666666666666";
    const token = await createAdminSessionToken(
      { id: "admin-1", email: "owner@portfolio.test", role: "admin" },
      { jti: revokedJti }
    );
    cookiesMock.mockResolvedValue({
      get: (name: string) => (name === ADMIN_COOKIE_NAME ? { value: token } : undefined),
    });

    // 1. Revoked jti rejected everywhere
    globalThis.fetch = mockActiveRevocationFetch(new Set([revokedJti]));
    expect(await getServerAdminSession()).toEqual({
      status: "unauthenticated",
      authenticated: false,
      user: null,
      reason: "missing_or_invalid_session",
    });
    await expect(AdminDashboardPage()).rejects.toThrow("NEXT_REDIRECT:/admin/login");
    const mwRevoked = await middleware(buildAdminRequest("/admin/pending", { cookieValue: token }));
    expect(mwRevoked.status).toBe(307);

    // 2. Unavailable revocation store fails closed without granting access
    globalThis.fetch = vi.fn(async () => {
      throw new Error("ECONNREFUSED");
    }) as unknown as typeof fetch;
    expect(await getServerAdminSession()).toEqual({
      status: "disabled",
      authenticated: false,
      user: null,
      reason: "revocation_storage_unavailable",
    });
    const mwUnavailable = await middleware(buildAdminRequest("/admin/pending", { cookieValue: token }));
    expect(mwUnavailable.status).toBe(503);
    const unavailableHtml = renderToStaticMarkup(await AdminDashboardPage());
    expect(unavailableHtml).toContain("Admin Portal Disabled");

    // 3. AdminSidebar renders Sign Out trigger cleanly
    const sidebarHtml = renderToStaticMarkup(React.createElement(AdminSidebar));
    expect(sidebarHtml).toContain("Sign Out");
  });
});
