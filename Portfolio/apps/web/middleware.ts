import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import {
  getAdminSessionWithStatus,
  isAdminSessionConfigured,
  isProductionAdminDisabled,
} from "./lib/auth";
import { isProductionLikeEnvironment } from "./lib/env";

function isAdminUnavailable(): boolean {
  return (
    isProductionAdminDisabled() ||
    (isProductionLikeEnvironment() && !isAdminSessionConfigured())
  );
}

export async function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;

  if (pathname === "/api/admin" || pathname.startsWith("/api/admin/")) {
    if (isAdminUnavailable()) {
      return NextResponse.json(
        {
          message:
            "Admin access is disabled in production until authentication login infrastructure is configured.",
        },
        { status: 503 }
      );
    }

    const sessionCheck = await getAdminSessionWithStatus(request);
    if (sessionCheck.status === "unavailable") {
      return NextResponse.json(
        { message: "Administrative session verification is temporarily unavailable." },
        { status: 503 }
      );
    }
    if (sessionCheck.status !== "authenticated") {
      return NextResponse.json(
        { message: "Administrative authentication required." },
        { status: 401 }
      );
    }

    return NextResponse.next();
  }

  if (pathname === "/admin" || pathname.startsWith("/admin/")) {
    // Keep production-like admin portals disabled until a real credential/IdP login flow exists,
    // and fail closed if the signing secret is missing or placeholder in production-like runtimes.
    if (isAdminUnavailable()) {
      return NextResponse.json(
        {
          message:
            "Admin access is disabled in production until authentication login infrastructure is configured.",
        },
        { status: 503 }
      );
    }

    if (pathname === "/admin/login" || pathname === "/admin/login/") {
      const requestHeaders = new Headers(request.headers);
      requestHeaders.set("x-nova-public-login", "1");
      return NextResponse.next({
        request: {
          headers: requestHeaders,
        },
      });
    }

    const sessionCheck = await getAdminSessionWithStatus(request);
    if (sessionCheck.status === "unavailable") {
      return NextResponse.json(
        { message: "Administrative session verification is temporarily unavailable." },
        { status: 503 }
      );
    }
    if (sessionCheck.status !== "authenticated") {
      const loginUrl = new URL("/admin/login", request.url);
      loginUrl.searchParams.set("from", pathname);
      return NextResponse.redirect(loginUrl);
    }

    const requestHeaders = new Headers(request.headers);
    requestHeaders.delete("x-nova-public-login");
    return NextResponse.next({
      request: {
        headers: requestHeaders,
      },
    });
  }

  return NextResponse.next();
}

export const config = {
  matcher: ["/admin", "/admin/:path*", "/api/admin", "/api/admin/:path*"],
};
