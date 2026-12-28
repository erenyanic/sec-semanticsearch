"use client";

/** The signed-in user's own account: EDGAR identity, password and sessions (D1, D2, D68). */

import { useQueryClient } from "@tanstack/react-query";
import { type SubmitEvent, useState } from "react";

import { Button, useToast } from "@/components/ui";
import { EDGAR_IDENTITY_KEY, useEdgarIdentity } from "@/hooks/useEdgarIdentity";
import { useSession, useSignOut } from "@/hooks/useSession";
import {
  changePassword,
  deleteEdgarIdentity,
  extractApiError,
  setEdgarIdentity,
  signOutEverywhere,
} from "@/lib/api";
import type { EdgarIdentityResponse } from "@/lib/types";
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
      <EdgarIdentity />
      <ChangePassword username={account.username} />
      <Sessions />
    </div>
  );
}

/** The ingest page links here. */
function EdgarIdentity() {
  const identity = useEdgarIdentity();
  return (
    <section id="edgar-identity" className={SECTION}>
      <h2 className={HEADING}>EDGAR identity</h2>
      <p className="text-sm text-fg-muted">
        The SEC wants a name and an email address with every request. Yours are sent to it when you
        ingest filings, and to nobody else. Administrators see only whether they are set.
      </p>
      {identity.isError && (
        <p role="alert" className="text-sm text-neg">
          {extractApiError(identity.error).message}
        </p>
      )}
      {/* Also after an error: what cannot be read can still be replaced. */}
      {!identity.isPending && (
        <EdgarIdentityForm
          // A new form once the stored identity has changed.
          key={JSON.stringify(identity.data)}
          stored={identity.data ?? { name: null, email: null }}
          canDelete={identity.isError || identity.data.name !== null}
        />
      )}
    </section>
  );
}

function EdgarIdentityForm({
  stored,
  canDelete,
}: {
  stored: EdgarIdentityResponse;
  canDelete: boolean;
}) {
  const queryClient = useQueryClient();
  const { addToast } = useToast();
  const [name, setName] = useState(stored.name ?? "");
  const [email, setEmail] = useState(stored.email ?? "");
  const [problem, setProblem] = useState<string | null>(null);
  const [pending, setPending] = useState<"save" | "delete" | null>(null);

  async function run(action: "save" | "delete", call: () => Promise<void>, done: string) {
    setPending(action);
    setProblem(null);
    try {
      await call();
      addToast("success", done);
      await queryClient.invalidateQueries({ queryKey: EDGAR_IDENTITY_KEY });
    } catch (err) {
      setProblem(extractApiError(err).message);
    } finally {
      setPending(null);
    }
  }

  function handleSubmit(event: SubmitEvent) {
    event.preventDefault();
    void run("save", () => setEdgarIdentity({ name, email }), "EDGAR identity saved.");
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-5">
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Full name</span>
        <input
          type="text"
          required
          autoComplete="name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Email address</span>
        <input
          type="email"
          required
          autoComplete="email"
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      {problem && (
        <p role="alert" className="text-sm text-neg">
          {problem}
        </p>
      )}
      <div className="flex gap-3">
        <Button type="submit" loading={pending === "save"} disabled={pending !== null}>
          Save identity
        </Button>
        {canDelete && (
          <Button
            type="button"
            variant="secondary"
            loading={pending === "delete"}
            disabled={pending !== null}
            onClick={() => void run("delete", deleteEdgarIdentity, "EDGAR identity deleted.")}
          >
            Delete identity
          </Button>
        )}
      </div>
    </form>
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
