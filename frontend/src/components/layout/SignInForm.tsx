"use client";

import { type SubmitEvent, useState } from "react";

import { Button } from "@/components/ui";
import { useSignIn } from "@/hooks/useSession";
import { extractApiError } from "@/lib/api";
import { FIELD_LABEL, INPUT_CLASS } from "@/lib/ui-constants";

export function SignInForm() {
  const signIn = useSignIn();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function handleSubmit(event: SubmitEvent) {
    event.preventDefault();
    setPending(true);
    setProblem(null);
    try {
      await signIn({ username, password });
    } catch (err) {
      setProblem(extractApiError(err).message);
      setPassword("");
      setPending(false);
    }
  }

  return (
    <form
      onSubmit={handleSubmit}
      className="mx-auto mt-16 max-w-md space-y-5 rounded-2xl border border-hairline bg-card/80 p-8 shadow-2xl"
    >
      <h1 className="text-2xl font-semibold tracking-tight text-fg">Sign in</h1>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Username</span>
        <input
          type="text"
          required
          autoComplete="username"
          autoCapitalize="none"
          spellCheck={false}
          value={username}
          onChange={(event) => setUsername(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      <label className="block space-y-2">
        <span className={FIELD_LABEL}>Password</span>
        <input
          type="password"
          required
          autoComplete="current-password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      {problem && (
        <p role="alert" className="text-sm text-neg">
          {problem}
        </p>
      )}
      <Button type="submit" size="lg" className="w-full" loading={pending}>
        Sign in
      </Button>
      <p className="text-xs text-fg-subtle">
        New here, or forgot your password? An admin can send you a link to set one.
      </p>
    </form>
  );
}
