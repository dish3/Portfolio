// @vitest-environment node
/**
 * Admin Dashboard Route, Middleware & Cryptographic Session Tests.
 */

import { Buffer } from "node:buffer";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { NextRequest } from "next/server";

import AdminDashboardPage from "../../apps/web/app/admin/page";
import PendingApprovalsPage from "../../apps/web/app/admin/pending/page";
import AdminProjectsPage from "../../apps/web/app/admin/projects/page";
import AdminConnectorsPage from "../../apps/web/app/admin/connectors/page";
import AdminLoginPage from "../../apps/web/app/admin/login/page";
import { middleware } from "../../apps/web/middleware";
import {
  ADMIN_COOKIE_NAME,
  createAdminSessionToken,
  getAdminSession,
  getAdminSessionCookieOptions,
  isValidAdminSessionSecret,
  verifyAdminSession,
  verifyAdminSessionToken,
} from "../../apps/web/lib/auth";

const TEST_SIGNING_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef";

function buildAdminRequest(
  pathname: string,
  options?: { cookieValue?: string; bearerToken?: string }
): NextRequest {
  const headers = new Headers();
  if (options?.cookieValue !== undefined) {
    headers.set("cookie", `${ADMIN_COOKIE_NAME}=${options.cookieValue}`);
  }
  if (options?.bearerToken !== undefined) {
    headers.set("authorization", `Bearer ${options.bearerToken}`);
  }
  return new NextRequest(`https://portfolio.example.test${pathname}`, { headers });
}

describe("Admin Dashboard Pages", () => {
  it("exports valid React components for all admin routes", () => {
    expect(typeof AdminDashboardPage).toBe("function");
    expect(typeof PendingApprovalsPage).toBe("function");
    expect(typeof AdminProjectsPage).toBe("function");
    expect(typeof AdminConnectorsPage).toBe("function");
    expect(typeof AdminLoginPage).toBe("function");
  });
});

describe("Admin Session Authentication & Middleware", () => {
  const mutableEnv = process.env as Record<string, string | undefined>;
  const originalSecret = mutableEnv.ADMIN_SESSION_SECRET;
  const originalNodeEnv = mutableEnv.NODE_ENV;
  const originalBypass = mutableEnv.ADMIN_BYPASS_DEV;

  beforeEach(() => {
    mutableEnv.ADMIN_SESSION_SECRET = TEST_SIGNING_SECRET;
    mutableEnv.NODE_ENV = "test";
    delete mutableEnv.ADMIN_BYPASS_DEV;
  });

  afterEach(() => {
    if (originalSecret === undefined) {
      delete mutableEnv.ADMIN_SESSION_SECRET;
    } else {
      mutableEnv.ADMIN_SESSION_SECRET = originalSecret;
    }
    if (originalNodeEnv === undefined) {
      delete mutableEnv.NODE_ENV;
    } else {
      mutableEnv.NODE_ENV = originalNodeEnv;
    }
    if (originalBypass === undefined) {
      delete mutableEnv.ADMIN_BYPASS_DEV;
    } else {
      mutableEnv.ADMIN_BYPASS_DEV = originalBypass;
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

  it("rejects arbitrary cookie", async () => {
    for (const badCookie of ["valid_session", "admin", "eyJmb28iOiJiYXIifQ.fake", "abc.def.ghi"]) {
      const req = buildAdminRequest("/admin/pending", { cookieValue: badCookie });
      expect(await verifyAdminSession(req)).toBe(false);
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

  it("rejects invalid signature", async () => {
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

  it("rejects expired session", async () => {
    const issuedAtMs = 1_700_000_000_000;
    const token = await createAdminSessionToken(
      {
        id: "admin-1",
        email: "admin@example.com",
        role: "admin",
      },
      { ttlSeconds: 60, nowMs: issuedAtMs }
    );

    const req = buildAdminRequest("/admin/pending", { cookieValue: token });
    expect(await verifyAdminSession(req, { nowMs: issuedAtMs + 59_000 })).toBe(true);
    expect(await verifyAdminSession(req, { nowMs: issuedAtMs + 60_000 })).toBe(false);
    expect(await verifyAdminSession(req, { nowMs: issuedAtMs + 120_000 })).toBe(false);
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
        sub: "attacker-999",
        email: "attacker@evil.test",
        role: "admin",
        iat: Math.floor(Date.now() / 1000),
        exp: Math.floor(Date.now() / 1000) + 3600,
      }),
      "utf8"
    )
      .toString("base64url");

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

    mutableEnv.NODE_ENV = "production";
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
  });

  it("fails closed in production and ignores dev bypass flags", async () => {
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

    // In production, missing secret AND absence of login flow must keep /admin disabled (503)
    mutableEnv.NODE_ENV = "production";
    delete mutableEnv.ADMIN_SESSION_SECRET;
    const prodMissingSecretRes = await middleware(buildAdminRequest("/admin/pending"));
    expect(prodMissingSecretRes.status).toBe(503);

    // Even with a secret present in production, admin portal stays disabled until login flow exists
    mutableEnv.ADMIN_SESSION_SECRET = TEST_SIGNING_SECRET;
    const prodWithCookieRes = await middleware(
      buildAdminRequest("/admin/pending", { cookieValue: validToken })
    );
    expect(prodWithCookieRes.status).toBe(503);
  });

  it("configures secure HttpOnly cookie attributes", () => {
    mutableEnv.NODE_ENV = "production";
    const prodCookie = getAdminSessionCookieOptions(3600);
    expect(prodCookie).toEqual({
      name: ADMIN_COOKIE_NAME,
      httpOnly: true,
      secure: true,
      sameSite: "lax",
      path: "/admin",
      maxAge: 3600,
    });

    mutableEnv.NODE_ENV = "development";
    const devCookie = getAdminSessionCookieOptions(3600);
    expect(devCookie.httpOnly).toBe(true);
    expect(devCookie.secure).toBe(false);
    expect(devCookie.sameSite).toBe("lax");
    expect(devCookie.path).toBe("/admin");
  });
});
