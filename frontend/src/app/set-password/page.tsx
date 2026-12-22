"use client";

/**
 * Opened from a one-time link: `/set-password#<token>`.
 *
 * The token is behind the `#`, which browsers never send, so it reaches no
 * server or proxy log; only the form's request carries it, in its body.
 */

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { type SubmitEvent, useState, useSyncExternalStore } from "react";

import { Button } from "@/components/ui";
import { extractApiError, setPassword } from "@/lib/api";
import { FIELD_LABEL, INPUT_CLASS } from "@/lib/ui-constants";

/** Shown and checked here for convenience; the API decides. */
const MIN_LENGTH = 15;
const MAX_LENGTH = 256;

function onHashChange(listener: () => void): () => void {
  window.addEventListener("hashchange", listener);
  return () => window.removeEventListener("hashchange", listener);
}

export default function SetPasswordPage() {
  const token = useSyncExternalStore(
    onHashChange,
    () => window.location.hash.slice(1),
    () => null, // the server never sees it
  );
  const queryClient = useQueryClient();
  const [password, setPasswordText] = useState("");
  const [repeated, setRepeated] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [username, setUsername] = useState<string | null>(null);

  async function handleSubmit(event: SubmitEvent) {
    event.preventDefault();
    if (password !== repeated) {
      setProblem("The two passwords are different.");
      return;
    }
    setPending(true);
    setProblem(null);
    try {
      const done = await setPassword({ token: token ?? "", password });
      setUsername(done.username);
      // The used token leaves the address bar and the history.
      window.history.replaceState(null, "", "/set-password");
    } catch (err) {
      setProblem(extractApiError(err).message);
    } finally {
      setPending(false);
    }
  }

  if (username !== null) {
    return (
      <div className="mx-auto mt-16 max-w-md space-y-4 text-center text-sm text-fg-muted">
        <h1 className="text-2xl font-semibold tracking-tight text-fg">Password set</h1>
        <p>
          Your username is <strong className="text-fg">{username}</strong>.
        </p>
        {/* Setting the password ended the account's sessions: ask again. */}
        <Link href="/" onClick={() => queryClient.clear()} className="text-accent underline">
          Go to sign-in
        </Link>
      </div>
    );
  }
  if (token === "") {
    return (
      <p className="mx-auto mt-16 max-w-md text-center text-sm text-fg-muted">
        This address needs the complete link you were sent.
      </p>
    );
  }
  return (
    <form
      onSubmit={handleSubmit}
      className="mx-auto mt-16 max-w-md space-y-5 rounded-2xl border border-hairline bg-card/80 p-8 shadow-2xl"
    >
      <h1 className="text-2xl font-semibold tracking-tight text-fg">Set your password</h1>
      <p className="text-sm text-fg-muted">
        At least {MIN_LENGTH} characters, for example a few unrelated words.
      </p>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>New password</span>
        <input
          type="password"
          required
          minLength={MIN_LENGTH}
          maxLength={MAX_LENGTH}
          autoComplete="new-password"
          value={password}
          onChange={(event) => setPasswordText(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Repeat the password</span>
        <input
          type="password"
          required
          autoComplete="new-password"
          value={repeated}
          onChange={(event) => setRepeated(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      {problem && (
        <p role="alert" className="text-sm text-neg">
          {problem}
        </p>
      )}
      <Button type="submit" size="lg" className="w-full" loading={pending} disabled={token === null}>
        Set password
      </Button>
    </form>
  );
}
