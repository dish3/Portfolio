import type { NextRequest } from "next/server";
import { handleLoginRequest } from "@/lib/auth-routes";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest) {
  return handleLoginRequest(request);
}
