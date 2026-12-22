import { NextRequest } from "next/server";
import { handleAdminBffRequest } from "@/lib/admin-bff";

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ changeId: string }> }
) {
  const { changeId } = await context.params;
  return handleAdminBffRequest(request, {
    kind: "pending_review",
    method: "POST",
    changeId,
  });
}
