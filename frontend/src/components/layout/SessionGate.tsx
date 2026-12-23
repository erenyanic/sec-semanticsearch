"use client";

/**
 * Shows the page only to a signed-in user (D1); otherwise the sign-in form
 * in its place, at the same address, so the page appears after signing in.
 *
 * This decides what is shown, not what is allowed: the API refuses every
 * request without a session by itself. The navbar and footer sit outside.
 */

import { usePathname } from "next/navigation";
import type { ReactNode } from "react";

import { Button, Spinner } from "@/components/ui";
import { useSession, useSessionEnd } from "@/hooks/useSession";
import { SignInForm } from "./SignInForm";

/** Opened from a one-time link, by someone who cannot sign in yet. */
const OPEN_PAGE = /^\/set-password\/?$/;

export function SessionGate({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  useSessionEnd();
  return OPEN_PAGE.test(pathname) ? <>{children}</> : <SignedInOnly>{children}</SignedInOnly>;
}

function SignedInOnly({ children }: { children: ReactNode }) {
  const { account, error, refetch } = useSession();

  if (account) return <>{children}</>;
  if (error === null) {
    return (
      <div role="status" aria-label="Loading" className="flex justify-center py-24">
        <Spinner />
      </div>
    );
  }
  if (error.error === "not_signed_in") return <SignInForm />;
  if (error.error === "setup_required") {
    return (
      <Notice title="Set up this installation">
        <p>No admin exists yet. Create the first one on the server:</p>
        <code className="block rounded-lg border border-hairline bg-card p-3 text-left text-xs text-fg">
          docker compose exec api sec-search account create-first-admin &lt;username&gt;
        </code>
        <p>The command prints a link to set the password.</p>
      </Notice>
    );
  }
  // An outage is not a reason to ask for the password again (D74).
  return (
    <Notice title="The application is unavailable">
      <p>It could not check who is signed in. Try again shortly.</p>
      <Button onClick={() => void refetch()}>Try again</Button>
    </Notice>
  );
}

function Notice({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="mx-auto max-w-lg space-y-4 py-24 text-center text-sm text-fg-muted">
      <h1 className="text-2xl font-semibold tracking-tight text-fg">{title}</h1>
      {children}
    </div>
  );
}
