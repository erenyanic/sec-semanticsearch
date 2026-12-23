/**
 * Global error boundary — catches unhandled errors in any route segment.
 *
 * ## Why `"use client"`?
 *
 * Next.js error boundaries **must** be Client Components. The framework
 * passes two props:
 *
 *   - `error` — the thrown Error instance (with `message` and `digest`)
 *   - `reset` — a function that re-renders the route segment, giving the
 *     page a chance to recover without a full reload
 *
 * ## What the user sees
 *
 * A generic message and a reference, never the error's own text (D14).
 * The reference is Next.js's `digest`, which the server log carries too;
 * an error thrown in the browser has none, so it gets one here, logged to
 * the browser's console with the error.
 *
 * ## Why `useEffect` for logging?
 *
 * `console.error` in the render path would fire on every re-render.
 * Logging in an effect ensures we capture the error exactly once per
 * boundary trigger, and it's the recommended Next.js pattern.
 */

"use client";

import { useEffect, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { EmptyState, Button } from "@/components/ui";

interface ErrorPageProps {
  error: Error & { digest?: string };
  reset: () => void;
}

/** Tells two reports apart; it guards nothing. */
function newReference(): string {
  return Math.random().toString(36).slice(2, 10);
}

export default function ErrorPage({ error, reset }: ErrorPageProps) {
  const [ownReference] = useState(newReference);
  const reference = error.digest ?? ownReference;

  useEffect(() => {
    console.error(`Unhandled error (reference ${reference}):`, error);
  }, [error, reference]);

  return (
    <EmptyState
      icon={AlertTriangle}
      title="Something went wrong"
      description={`Try again. If this continues, give your administrator this reference: ${reference}`}
      action={<Button onClick={reset}>Try again</Button>}
    />
  );
}