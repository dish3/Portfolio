import React from "react";
import { AdminHeader } from "@/components/admin/admin-header";
import { AdminDisabledState } from "@/components/admin/admin-disabled-state";
import { EmptyState } from "@/components/ui/empty-state";
import { requireServerAdminUser } from "@/lib/admin-server-auth";
import { Milestone } from "lucide-react";

export default async function AdminTimelinePage() {
  const user = await requireServerAdminUser();
  if (!user) {
    return <AdminDisabledState />;
  }

  return (
    <div className="space-y-6">
      <AdminHeader
        title="Experience & Timeline"
        description="Unified chronological feed of hackathons, internships, project launches, and achievements."
      />

      <EmptyState
        title="No timeline events"
        description="The timeline will automatically populate as projects and milestones are approved into the system."
        icon={<Milestone className="w-8 h-8 opacity-80" />}
      />
    </div>
  );
}
