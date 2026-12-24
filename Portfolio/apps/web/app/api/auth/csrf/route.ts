import type { NextRequest } from "next/server";
import { handleCsrfRequest } from "@/lib/auth-routes";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  return handleCsrfRequest(request);
}
