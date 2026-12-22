import React from "react";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { AdminSidebar } from "@/components/admin/admin-sidebar";
import { AdminDisabledState } from "@/components/admin/admin-disabled-state";
import { getServerAdminSession } from "@/lib/admin-server-auth";

export const dynamic = "force-dynamic";

export default async function AdminLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const session = await getServerAdminSession();

  if (session.status === "disabled") {
    return <AdminDisabledState />;
  }

  if (session.status === "unauthenticated") {
    const requestHeaders = await headers();
    const isPublicLoginPage = requestHeaders.get("x-nova-public-login") === "1";
    if (!isPublicLoginPage) {
      redirect("/admin/login");
    }
    // Render public login page without protected sidebar chrome or redirect loop.
    return <>{children}</>;
  }

  return (
    <div className="flex min-h-screen bg-background text-foreground font-sans">
      <AdminSidebar />
      <div className="flex-1 flex flex-col min-w-0">
        <main className="flex-1 p-6 md:p-8 max-w-7xl w-full mx-auto">
          {children}
        </main>
      </div>
    </div>
  );
}
