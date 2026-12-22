"use client";

/** The signed-in user's own account: password and sessions (D1, D2). */

import { type SubmitEvent, useState } from "react";

import { Button, useToast } from "@/components/ui";
import { useSession, useSignOut } from "@/hooks/useSession";
import { changePassword, extractApiError, signOutEverywhere } from "@/lib/api";
import {
  FIELD_LABEL,
  INPUT_CLASS,
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
} from "@/lib/ui-constants";

const SECTION = "space-y-5 rounded-2xl border border-hairline bg-card/80 p-8";
const HEADING = "text-lg font-semibold text-fg";

export default function AccountPage() {
  const { account } = useSession();
  if (!account) return null; // SessionGate shows the sign-in form instead
  return (
    <div className="mx-auto max-w-xl space-y-8">
      <div className="space-y-1">
        <h1 className="text-3xl font-semibold tracking-tight text-fg">Your account</h1>
        <p className="text-sm text-fg-muted">
          Signed in as <strong className="text-fg">{account.username}</strong>.
        </p>
      </div>
      <ChangePassword username={account.username} />
      <Sessions />
    </div>
  );
}

function ChangePassword({ username }: { username: string }) {
  const { addToast } = useToast();
  const [current, setCurrent] = useState("");
  const [password, setPassword] = useState("");
  const [repeated, setRepeated] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function handleSubmit(event: SubmitEvent) {
    event.preventDefault();
    if (password !== repeated) {
      setProblem("The two new passwords are different.");
      return;
    }
    setPending(true);
    setProblem(null);
    try {
      await changePassword({ current_password: current, new_password: password });
      setCurrent("");
      setPassword("");
      setRepeated("");
      addToast("success", "Password changed. Your other browsers are signed out.");
    } catch (err) {
      setProblem(extractApiError(err).message);
    } finally {
      setPending(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className={SECTION}>
      <h2 className={HEADING}>Change password</h2>
      <p className="text-sm text-fg-muted">
        At least {PASSWORD_MIN_LENGTH} characters. You stay signed in here and are signed out
        everywhere else.
      </p>
      {/* Tells a password manager which account the new password is for. */}
      <input type="text" autoComplete="username" value={username} readOnly hidden />
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Current password</span>
        <input
          type="password"
          required
          autoComplete="current-password"
          value={current}
          onChange={(event) => setCurrent(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>New password</span>
        <input
          type="password"
          required
          minLength={PASSWORD_MIN_LENGTH}
          maxLength={PASSWORD_MAX_LENGTH}
          autoComplete="new-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Repeat the new password</span>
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
      <Button type="submit" loading={pending}>
        Change password
      </Button>
    </form>
  );
}

function Sessions() {
  const signOut = useSignOut(signOutEverywhere);
  const [problem, setProblem] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function handleClick() {
    setPending(true);
    setProblem(null);
    try {
      await signOut();
    } catch (err) {
      setProblem(`You are still signed in. ${extractApiError(err).message}`);
      setPending(false);
    }
  }

  return (
    <section className={SECTION}>
      <h2 className={HEADING}>Sessions</h2>
      <p className="text-sm text-fg-muted">
        End your sessions on every browser, this one included, for example after losing a device.
      </p>
      {problem && (
        <p role="alert" className="text-sm text-neg">
          {problem}
        </p>
      )}
      <Button variant="secondary" loading={pending} onClick={() => void handleClick()}>
        Sign out everywhere
      </Button>
    </section>
  );
}
