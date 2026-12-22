import { NextRequest } from "next/server";
import { handleAdminBffRequest } from "@/lib/admin-bff";

export async function GET(request: NextRequest) {
  return handleAdminBffRequest(request, {
    kind: "connectors_list",
    method: "GET",
  });
}
