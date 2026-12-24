import type { NextRequest } from "next/server";
import { handleLogoutRequest } from "@/lib/auth-routes";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest) {
  return handleLogoutRequest(request);
}
