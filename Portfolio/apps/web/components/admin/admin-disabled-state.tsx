import React from "react";
import Link from "next/link";
import { ShieldAlert, ArrowLeft } from "lucide-react";
import { Card, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";

export function AdminDisabledState() {
  return (
    <div className="min-h-screen flex items-center justify-center p-6 bg-background">
      <div className="max-w-md w-full">
        <Card accent="amber">
          <CardHeader className="text-center space-y-2">
            <div className="w-12 h-12 rounded-xl bg-accent-amber/10 border border-accent-amber/30 text-accent-amber mx-auto flex items-center justify-center mb-2">
              <ShieldAlert className="w-6 h-6" />
            </div>
            <CardTitle className="text-xl font-mono">Admin Portal Disabled</CardTitle>
            <CardDescription className="text-xs">
              Admin access is disabled in production-like environments until identity login is configured.
            </CardDescription>
          </CardHeader>

          <div className="pt-4 border-t border-border flex justify-center">
            <Link
              href="/"
              className="inline-flex items-center gap-1.5 text-xs font-mono text-foreground-muted hover:text-foreground"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              <span>Return to Public Site</span>
            </Link>
          </div>
        </Card>
      </div>
    </div>
  );
}
