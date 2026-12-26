"use client";

/**
 * Tokens for programs that call the API: create, list, revoke (D45).
 *
 * A token is shown here once, right after it was created. It has one
 * permission and cannot be changed, only revoked.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type SubmitEvent, useState } from "react";

import { Badge, type BadgeProps, Button, Modal, useToast } from "@/components/ui";
import { useSession } from "@/hooks/useSession";
import { createToken, extractApiError, getTokens, revokeToken } from "@/lib/api";
import type { NewTokenResponse, Token, TokenListResponse } from "@/lib/types";
import { FIELD_LABEL, INPUT_CLASS } from "@/lib/ui-constants";

const TOKENS_KEY = ["tokens"] as const;

/** Days until a new token expires, as the form offers them. */
const LIFETIMES = [
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
  { value: "365", label: "1 year" },
  { value: "", label: "Never" },
] as const;
const DEFAULT_LIFETIME = "90";

const STATUS_BADGE: Record<Token["status"], BadgeProps["variant"]> = {
  active: "green",
  expired: "amber",
  revoked: "gray",
};

export default function TokensPage() {
  const { account } = useSession();
  if (account?.role !== "admin") {
    return <p className="py-24 text-center text-sm text-fg-muted">Only an admin can see this page.</p>;
  }
  return <Tokens />;
}

function Tokens() {
  const queryClient = useQueryClient();
  const { addToast } = useToast();
  const tokens = useQuery({ queryKey: TOKENS_KEY, queryFn: getTokens });
  const [created, setCreated] = useState<NewTokenResponse | null>(null);
  const [revoking, setRevoking] = useState<Token | null>(null);

  const revoke = useMutation({
    mutationFn: (token: Token) => revokeToken(token.id),
    onError: (err) => addToast("error", extractApiError(err).message),
    onSettled: async () => {
      setRevoking(null);
      await queryClient.invalidateQueries({ queryKey: TOKENS_KEY });
    },
  });

  return (
    <div className="space-y-8">
      <div className="space-y-2">
        <h1 className="text-3xl font-semibold tracking-tight text-fg">Tokens</h1>
        <p className="text-sm text-fg-muted">
          A token lets a program use one part of the API. It cannot sign in here.
        </p>
      </div>

      {tokens.isError && (
        <p role="alert" className="text-sm text-neg">
          {extractApiError(tokens.error).message}
        </p>
      )}
      {tokens.data && <CreateForm permissions={tokens.data.permissions} onCreated={setCreated} />}
      {created && <NewTokenPanel created={created} onClose={() => setCreated(null)} />}

      <div className="overflow-x-auto rounded-xl border border-hairline">
        <table className="w-full text-left text-sm">
          <thead className="text-fg-muted">
            <tr>
              <th className="px-4 py-3 font-medium">Name</th>
              <th className="px-4 py-3 font-medium">Permission</th>
              <th className="px-4 py-3 font-medium">Status</th>
              <th className="px-4 py-3 font-medium">Created</th>
              <th className="px-4 py-3 font-medium">Last used</th>
              <th className="px-4 py-3 font-medium">Expires</th>
              <th className="px-4 py-3 font-medium">Actions</th>
            </tr>
          </thead>
          <tbody>
            {tokens.data?.tokens.map((token) => (
              <tr key={token.id} className="border-t border-hairline text-fg-muted">
                <td className="px-4 py-3 text-fg">{token.name}</td>
                <td className="px-4 py-3">{token.permission}</td>
                <td className="px-4 py-3">
                  <Badge variant={STATUS_BADGE[token.status]}>{token.status}</Badge>
                </td>
                <td className="px-4 py-3">
                  {formatTime(token.created_at)} by {token.created_by ?? "a deleted user"}
                </td>
                <td className="px-4 py-3">{formatTime(token.last_used_at)}</td>
                <td className="px-4 py-3">{formatTime(token.expires_at)}</td>
                <td className="px-4 py-3">
                  {token.status !== "revoked" && (
                    <Button size="sm" variant="destructive" onClick={() => setRevoking(token)}>
                      Revoke
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {tokens.data?.tokens.length === 0 && (
          <p className="border-t border-hairline px-4 py-6 text-center text-sm text-fg-muted">
            There are no tokens.
          </p>
        )}
      </div>

      <Modal
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        onConfirm={() => revoking && revoke.mutate(revoking)}
        title="Revoke token"
        confirmLabel="Revoke"
        confirmVariant="destructive"
        confirmLoading={revoke.isPending}
      >
        <p>
          Programs that use <strong>{revoking?.name}</strong> are refused at once. A revoked token
          cannot be used again.
        </p>
      </Modal>
    </div>
  );
}

/** A time, or "Never": not used yet, or without an end. */
function formatTime(time: string | null): string {
  return time === null ? "Never" : new Date(time).toLocaleString();
}

interface CreateFormProps {
  permissions: TokenListResponse["permissions"];
  onCreated: (created: NewTokenResponse) => void;
}

function CreateForm({ permissions, onCreated }: CreateFormProps) {
  const queryClient = useQueryClient();
  const { addToast } = useToast();
  const [name, setName] = useState("");
  const [permission, setPermission] = useState(permissions[0]?.name ?? "");
  const [lifetime, setLifetime] = useState<string>(DEFAULT_LIFETIME);

  const create = useMutation({
    mutationFn: createToken,
    onSuccess: async (created) => {
      onCreated(created);
      setName("");
      await queryClient.invalidateQueries({ queryKey: TOKENS_KEY });
    },
    onError: (err) => addToast("error", extractApiError(err).message),
  });

  if (permissions.length === 0) {
    return (
      <p className="text-sm text-fg-muted">
        This version has nothing that a program can use with a token yet.
      </p>
    );
  }

  function handleSubmit(event: SubmitEvent) {
    event.preventDefault();
    create.mutate({ name, permission, expires_in_days: lifetime === "" ? null : Number(lifetime) });
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-wrap items-end gap-4">
      <label className="space-y-2">
        <span className={FIELD_LABEL}>Name</span>
        <input
          type="text"
          required
          maxLength={64}
          autoComplete="off"
          spellCheck={false}
          value={name}
          onChange={(event) => setName(event.target.value)}
          className={INPUT_CLASS}
        />
      </label>
      <label className="space-y-2">
        <span className={FIELD_LABEL}>Permission</span>
        <select
          value={permission}
          onChange={(event) => setPermission(event.target.value)}
          className={INPUT_CLASS}
        >
          {permissions.map(({ name: value, description }) => (
            <option key={value} value={value}>
              {value}: {description}
            </option>
          ))}
        </select>
      </label>
      <label className="space-y-2">
        <span className={FIELD_LABEL}>Expires after</span>
        <select
          value={lifetime}
          onChange={(event) => setLifetime(event.target.value)}
          className={INPUT_CLASS}
        >
          {LIFETIMES.map(({ value, label }) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <Button type="submit" loading={create.isPending}>
        Create token
      </Button>
    </form>
  );
}

function NewTokenPanel({ created, onClose }: { created: NewTokenResponse; onClose: () => void }) {
  return (
    <section
      aria-label="New token"
      className="space-y-3 rounded-xl border border-accent/40 bg-accent/5 p-5 text-sm text-fg-muted"
    >
      <p>
        Copy the token <strong className="text-fg">{created.name}</strong> now and save it in a file
        that only the program can read. It is not shown again.
      </p>
      <input
        readOnly
        value={created.token}
        aria-label="Token"
        className={INPUT_CLASS}
        onFocus={(event) => event.target.select()}
      />
      <Button size="sm" variant="secondary" onClick={onClose}>
        Done
      </Button>
    </section>
  );
}
