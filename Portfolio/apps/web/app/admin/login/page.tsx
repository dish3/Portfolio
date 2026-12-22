import React from "react";
import Link from "next/link";
import { Lock, ArrowLeft, Shield } from "lucide-react";
import { Card, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";

export default function AdminLoginPage() {
  return (
    <div className="min-h-screen flex items-center justify-center p-6 bg-background">
      <div className="max-w-md w-full">
        <Card accent="amber">
          <CardHeader className="text-center space-y-2">
            <div className="w-12 h-12 rounded-xl bg-accent-amber/10 border border-accent-amber/30 text-accent-amber mx-auto flex items-center justify-center mb-2">
              <Lock className="w-6 h-6" />
            </div>
            <CardTitle className="text-xl font-mono">NOVA OS Authentication</CardTitle>
            <CardDescription className="text-xs">
              Administrative authentication required. Production admin access remains disabled until identity login is configured.
            </CardDescription>
          </CardHeader>

          <div className="space-y-4 pt-4 border-t border-border">
            <div className="p-3 rounded-lg bg-surface-subtle border border-border-subtle text-xs text-foreground-secondary space-y-1">
              <div className="flex items-center gap-1.5 text-accent-amber font-semibold font-mono">
                <Shield className="w-3.5 h-3.5" />
                <span>Login Flow Pending Identity Provider</span>
              </div>
              <p>
                Signed HMAC-SHA256 session verification is enforced on all admin routes. Interactive sign-in (Supabase Auth / NextAuth) is not yet enabled.
              </p>
            </div>

            <Link href="/" className="inline-flex items-center gap-1.5 text-xs font-mono text-foreground-muted hover:text-foreground">
              <ArrowLeft className="w-3.5 h-3.5" />
              <span>Return to Public Site</span>
            </Link>
          </div>
        </Card>
      </div>
    </div>
  );
}
