"use client";

import React, { useEffect, useState } from "react";
import { AlertCircle, Loader2, LogIn } from "lucide-react";
import { Button } from "@/components/ui/button";

function sanitizeRedirectTarget(rawTarget?: string): string {
  if (!rawTarget || typeof rawTarget !== "string") {
    return "/admin";
  }
  const trimmed = rawTarget.trim();
  if (
    !trimmed.startsWith("/admin") ||
    trimmed.startsWith("//") ||
    trimmed.startsWith("/admin/login") ||
    trimmed.includes("://")
  ) {
    return "/admin";
  }
  return trimmed;
}

export function AdminLoginForm({ redirectTo }: { redirectTo?: string }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [csrfToken, setCsrfToken] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [isLoadingCsrf, setIsLoadingCsrf] = useState(true);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const loadCsrfToken = async (): Promise<string | null> => {
    setIsLoadingCsrf(true);
    try {
      const response = await fetch("/api/auth/csrf", {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as { message?: string } | null;
        setErrorMessage(body?.message ?? "Authentication is unavailable.");
        return null;
      }
      const data = (await response.json()) as { csrfToken?: unknown };
      if (typeof data?.csrfToken === "string" && data.csrfToken.length > 0) {
        setCsrfToken(data.csrfToken);
        return data.csrfToken;
      }
      setErrorMessage("Unable to initialize CSRF protection.");
      return null;
    } catch {
      setErrorMessage("Unable to reach authentication service.");
      return null;
    } finally {
      setIsLoadingCsrf(false);
    }
  };

  useEffect(() => {
    let cancelled = false;

    async function initializeCsrfToken() {
      try {
        const response = await fetch("/api/auth/csrf", {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
        });
        if (cancelled) {
          return;
        }
        if (!response.ok) {
          const body = (await response.json().catch(() => null)) as { message?: string } | null;
          setErrorMessage(body?.message ?? "Authentication is unavailable.");
          return;
        }
        const data = (await response.json()) as { csrfToken?: unknown };
        if (typeof data?.csrfToken === "string" && data.csrfToken.length > 0) {
          setCsrfToken(data.csrfToken);
        } else {
          setErrorMessage("Unable to initialize CSRF protection.");
        }
      } catch {
        if (!cancelled) {
          setErrorMessage("Unable to reach authentication service.");
        }
      } finally {
        if (!cancelled) {
          setIsLoadingCsrf(false);
        }
      }
    }

    void initializeCsrfToken();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setErrorMessage(null);
    setIsSubmitting(true);

    try {
      const token = csrfToken ?? (await loadCsrfToken());
      if (!token) {
        return;
      }

      const response = await fetch("/api/auth/login", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": token,
        },
        body: JSON.stringify({
          email: email.trim(),
          password,
        }),
      });

      setPassword("");

      if (response.ok) {
        const fromParam =
          typeof window !== "undefined"
            ? new URLSearchParams(window.location.search).get("from") ?? undefined
            : undefined;
        window.location.assign(sanitizeRedirectTarget(redirectTo ?? fromParam));
        return;
      }

      const data = (await response.json().catch(() => null)) as { message?: string } | null;
      if (response.status === 403) {
        await loadCsrfToken();
        setErrorMessage(
          data?.message ?? "Security token expired. Please submit again."
        );
        return;
      }

      setErrorMessage(data?.message ?? "Authentication failed.");
    } catch {
      setPassword("");
      setErrorMessage("Unable to reach authentication service.");
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      {errorMessage ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-red-800/70 bg-red-950/40 p-3 text-xs text-red-200"
        >
          <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-red-300" />
          <span>{errorMessage}</span>
        </div>
      ) : null}

      <div className="space-y-1.5">
        <label
          htmlFor="admin-email"
          className="block text-xs font-mono text-foreground-secondary uppercase tracking-wider"
        >
          Admin Email
        </label>
        <input
          id="admin-email"
          name="email"
          type="email"
          autoComplete="username"
          required
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          disabled={isSubmitting}
          placeholder="admin@example.com"
          className="w-full h-10 px-3 rounded-lg bg-surface-subtle border border-border text-sm text-foreground placeholder:text-foreground-muted focus:outline-none focus:ring-2 focus:ring-accent-amber/50"
        />
      </div>

      <div className="space-y-1.5">
        <label
          htmlFor="admin-password"
          className="block text-xs font-mono text-foreground-secondary uppercase tracking-wider"
        >
          Password
        </label>
        <input
          id="admin-password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          disabled={isSubmitting}
          placeholder="••••••••••••"
          className="w-full h-10 px-3 rounded-lg bg-surface-subtle border border-border text-sm text-foreground placeholder:text-foreground-muted focus:outline-none focus:ring-2 focus:ring-accent-amber/50"
        />
      </div>

      <Button
        type="submit"
        variant="primary"
        size="md"
        disabled={isSubmitting || isLoadingCsrf}
        className="w-full gap-2"
      >
        {isSubmitting ? (
          <>
            <Loader2 className="w-4 h-4 animate-spin" />
            <span>Signing in...</span>
          </>
        ) : (
          <>
            <LogIn className="w-4 h-4" />
            <span>Sign In</span>
          </>
        )}
      </Button>
    </form>
  );
}
