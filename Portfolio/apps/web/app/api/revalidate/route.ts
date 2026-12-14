import { createHash, timingSafeEqual } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { revalidatePath } from "next/cache";

const PLACEHOLDER_SECRETS = new Set([
  "",
  "development_revalidation_secret",
  "generate_a_secure_revalidation_token_here",
  "not_configured",
  "changeme",
  "placeholder",
]);

function isValidConfiguredSecret(secret: string | undefined): secret is string {
  if (!secret) {
    return false;
  }
  const trimmed = secret.trim();
  const lowered = trimmed.toLowerCase();
  if (PLACEHOLDER_SECRETS.has(lowered)) {
    return false;
  }
  return !lowered.startsWith("your_") && !lowered.startsWith("generate_");
}

function constantTimeSecretMatch(provided: string, expected: string): boolean {
  const providedDigest = createHash("sha256").update(provided, "utf8").digest();
  const expectedDigest = createHash("sha256").update(expected, "utf8").digest();
  return timingSafeEqual(providedDigest, expectedDigest);
}

/**
 * On-Demand ISR Revalidation Endpoint.
 * Sourced from NOVA_05_Frontend_Development_Prompt.md §9 and NOVA_08_Deployment_Prompt.md §4.
 * Triggered by the FastAPI ApprovalService upon human approval of a pending change.
 */
export async function POST(request: NextRequest) {
  const secret = request.headers.get("x-revalidation-secret");
  const path = request.nextUrl.searchParams.get("path");
  const expectedSecret = process.env.REVALIDATION_SECRET?.trim();

  if (!isValidConfiguredSecret(expectedSecret)) {
    return NextResponse.json(
      { message: "Revalidation authentication is not configured" },
      { status: 503 }
    );
  }

  if (!secret || !constantTimeSecretMatch(secret, expectedSecret)) {
    return NextResponse.json(
      { message: "Invalid revalidation secret" },
      { status: 401 }
    );
  }

  if (!path || !path.startsWith("/") || path.startsWith("//")) {
    return NextResponse.json(
      { message: "Invalid or missing 'path' query parameter" },
      { status: 400 }
    );
  }

  try {
    revalidatePath(path);
    return NextResponse.json({
      revalidated: true,
      path,
      timestamp: new Date().toISOString(),
    });
  } catch {
    return NextResponse.json(
      { message: "Error revalidating path" },
      { status: 500 }
    );
  }
}
