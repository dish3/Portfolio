import React from "react";
import { AdminHeader } from "@/components/admin/admin-header";
import { AdminDisabledState } from "@/components/admin/admin-disabled-state";
import { EmptyState } from "@/components/ui/empty-state";
import { requireServerAdminUser } from "@/lib/admin-server-auth";
import { Award } from "lucide-react";

export default async function AdminCertificatesPage() {
  const user = await requireServerAdminUser();
  if (!user) {
    return <AdminDisabledState />;
  }

  return (
    <div className="space-y-6">
      <AdminHeader
        title="Certificates & Credentials"
        description="Verified certificates extracted from external platforms and manual submissions."
      />

      <EmptyState
        title="No certificates"
        description="No certificates have been ingested yet. You can submit credential links or LinkedIn posts for Content Agent processing."
        icon={<Award className="w-8 h-8 opacity-80" />}
      />
    </div>
  );
}
