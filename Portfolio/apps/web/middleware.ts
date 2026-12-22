import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";
import {
  isAdminSessionConfigured,
  isProductionAdminDisabled,
  verifyAdminSession,
} from "./lib/auth";

export async function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;

  if (pathname === "/admin" || pathname.startsWith("/admin/")) {
    // Keep production admin portal disabled until a real credential/IdP login flow exists,
    // and fail closed if the signing secret is missing or placeholder in production.
    if (
      isProductionAdminDisabled() ||
      (process.env.NODE_ENV === "production" && !isAdminSessionConfigured())
    ) {
      return NextResponse.json(
        {
          message:
            "Admin access is disabled in production until authentication login infrastructure is configured.",
        },
        { status: 503 }
      );
    }

    if (pathname === "/admin/login" || pathname.startsWith("/admin/login/")) {
      return NextResponse.next();
    }

    const isAuthenticated = await verifyAdminSession(request);
    if (!isAuthenticated) {
      const loginUrl = new URL("/admin/login", request.url);
      loginUrl.searchParams.set("from", pathname);
      return NextResponse.redirect(loginUrl);
    }
  }

  return NextResponse.next();
}

export const config = {
  matcher: ["/admin", "/admin/:path*"],
};
