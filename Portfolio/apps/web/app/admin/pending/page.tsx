import React from "react";
import { AdminDisabledState } from "@/components/admin/admin-disabled-state";
import { PendingApprovalsClient } from "@/components/admin/pending-approvals-client";
import { requireServerAdminUser } from "@/lib/admin-server-auth";

export default async function PendingApprovalsPage() {
  const user = await requireServerAdminUser();
  if (!user) {
    return <AdminDisabledState />;
  }

  return <PendingApprovalsClient />;
}
