"use client";

/**
 * User administration: invite, promote, demote, reset, disable, delete (D1).
 *
 * Admins never learn a password: inviting and resetting give a one-time
 * link, shown here once, which the user opens to set their own.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type SubmitEvent, useState } from "react";

import { Badge, Button, Modal, useToast } from "@/components/ui";
import { useSession } from "@/hooks/useSession";
import {
  deleteUser,
  disableUser,
  enableUser,
  extractApiError,
  getUsers,
  inviteUser,
  renewUserLink,
  setUserRole,
} from "@/lib/api";
import type { LinkResponse, Role, User } from "@/lib/types";
import { FIELD_LABEL, INPUT_CLASS } from "@/lib/ui-constants";

const USERS_KEY = ["users"] as const;

/** An action that asks first, because it ends the user's access. */
interface Confirmation {
  user: User;
  action: "disable" | "delete";
}

export default function UsersPage() {
  const { account } = useSession();
  if (account?.role !== "admin") {
    return <p className="py-24 text-center text-sm text-fg-muted">Only an admin can see this page.</p>;
  }
  return <Users own={account.username} />;
}

function Users({ own }: { own: string }) {
  const queryClient = useQueryClient();
  const { addToast } = useToast();
  const users = useQuery({ queryKey: USERS_KEY, queryFn: getUsers });
  const [username, setUsername] = useState("");
  const [role, setRole] = useState<Role>("user");
  const [link, setLink] = useState<LinkResponse | null>(null);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);

  // One mutation for every action: they differ only in the call.
  const change = useMutation({
    mutationFn: async (call: () => Promise<LinkResponse | void>) => call(),
    onSuccess: (result) => {
      if (result) setLink(result);
      setConfirmation(null);
    },
    onError: (err) => {
      addToast("error", extractApiError(err).message);
      setConfirmation(null);
    },
    onSettled: async () => {
      await queryClient.invalidateQueries({ queryKey: USERS_KEY });
      // An admin can demote themselves.
      await queryClient.invalidateQueries({ queryKey: ["session"] });
    },
  });

  function handleInvite(event: SubmitEvent) {
    event.preventDefault();
    change.mutate(async () => {
      const invited = await inviteUser({ username, role });
      setUsername("");
      setRole("user");
      return invited;
    });
  }

  function confirm() {
    if (!confirmation) return;
    const { action, user } = confirmation;
    change.mutate(() => (action === "delete" ? deleteUser(user.id) : disableUser(user.id)));
  }

  return (
    <div className="space-y-8">
      <h1 className="text-3xl font-semibold tracking-tight text-fg">Users</h1>

      <form onSubmit={handleInvite} className="flex flex-wrap items-end gap-4">
        <label className="space-y-2">
          <span className={FIELD_LABEL}>Username</span>
          <input
            type="text"
            required
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            className={INPUT_CLASS}
          />
        </label>
        <label className="space-y-2">
          <span className={FIELD_LABEL}>Role</span>
          <select
            value={role}
            onChange={(event) => setRole(event.target.value as Role)}
            className={INPUT_CLASS}
          >
            <option value="user">User</option>
            <option value="admin">Admin</option>
          </select>
        </label>
        <Button type="submit" loading={change.isPending}>
          Invite
        </Button>
      </form>

      {link && <LinkPanel link={link} onClose={() => setLink(null)} />}

      {users.isError && (
        <p role="alert" className="text-sm text-neg">
          {extractApiError(users.error).message}
        </p>
      )}
      <div className="overflow-x-auto rounded-xl border border-hairline">
        <table className="w-full text-left text-sm">
          <thead className="text-fg-muted">
            <tr>
              <th className="px-4 py-3 font-medium">Username</th>
              <th className="px-4 py-3 font-medium">Role</th>
              <th className="px-4 py-3 font-medium">Status</th>
              <th className="px-4 py-3 font-medium">EDGAR identity</th>
              <th className="px-4 py-3 font-medium">Actions</th>
            </tr>
          </thead>
          <tbody>
            {users.data?.users.map((user) => (
              <tr key={user.id} className="border-t border-hairline">
                <td className="px-4 py-3 text-fg">
                  {user.username}
                  {user.username === own && <span className="text-fg-subtle"> (you)</span>}
                </td>
                <td className="px-4 py-3">
                  <Badge>{user.role}</Badge>
                </td>
                <td className="px-4 py-3 text-fg-muted">{describe(user)}</td>
                <td className="px-4 py-3 text-fg-muted">
                  {user.edgar_identity_set ? "Set" : "Not set"}
                </td>
                <td className="flex flex-wrap gap-2 px-4 py-3">
                  <Actions user={user} busy={change.isPending} run={change.mutate} ask={setConfirmation} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <Modal
        open={confirmation !== null}
        onClose={() => setConfirmation(null)}
        onConfirm={confirm}
        title={confirmation?.action === "delete" ? "Delete user" : "Disable user"}
        confirmLabel={confirmation?.action === "delete" ? "Delete" : "Disable"}
        confirmVariant="destructive"
        confirmLoading={change.isPending}
      >
        <p>
          <strong>{confirmation?.user.username}</strong> is signed out everywhere at once. Running
          and waiting ingests are cancelled, and the filings a running one has stored so far are
          removed again.{" "}
          {confirmation?.action === "delete"
            ? "The account and its EDGAR identity are deleted for good."
            : "You can enable the account again later."}
        </p>
      </Modal>
    </div>
  );
}

function describe(user: User): string {
  if (user.status === "disabled") return "Disabled";
  if (user.link_expires_at !== null) {
    const until = new Date(user.link_expires_at).toLocaleString();
    return `${user.enrolled ? "Active, reset" : "Invited,"} link valid until ${until}`;
  }
  return user.enrolled ? "Active" : "Invited, link expired";
}

interface ActionsProps {
  user: User;
  busy: boolean;
  run: (call: () => Promise<LinkResponse | void>) => void;
  ask: (confirmation: Confirmation) => void;
}

function Actions({ user, busy, run, ask }: ActionsProps) {
  const button = { size: "sm", variant: "secondary", disabled: busy } as const;
  if (user.status === "disabled") {
    return (
      <>
        <Button {...button} onClick={() => run(() => enableUser(user.id))}>
          Enable
        </Button>
        <Button {...button} variant="destructive" onClick={() => ask({ user, action: "delete" })}>
          Delete
        </Button>
      </>
    );
  }
  const other: Role = user.role === "admin" ? "user" : "admin";
  return (
    <>
      <Button {...button} onClick={() => run(() => setUserRole(user.id, other))}>
        {other === "admin" ? "Make admin" : "Make user"}
      </Button>
      <Button {...button} onClick={() => run(() => renewUserLink(user.id))}>
        {user.enrolled ? "Reset password" : "New link"}
      </Button>
      <Button {...button} onClick={() => ask({ user, action: "disable" })}>
        Disable
      </Button>
      <Button {...button} variant="destructive" onClick={() => ask({ user, action: "delete" })}>
        Delete
      </Button>
    </>
  );
}

function LinkPanel({ link, onClose }: { link: LinkResponse; onClose: () => void }) {
  const url = `${window.location.origin}/set-password#${link.token}`;
  return (
    <section
      aria-label="One-time link"
      className="space-y-3 rounded-xl border border-accent/40 bg-accent/5 p-5 text-sm text-fg-muted"
    >
      <p>
        Send this link to <strong className="text-fg">{link.username}</strong>. It works once, until{" "}
        {new Date(link.expires_at).toLocaleString()}, and is not shown again.
      </p>
      <input readOnly value={url} aria-label="Link" className={INPUT_CLASS} onFocus={(event) => event.target.select()} />
      <Button size="sm" variant="secondary" onClick={onClose}>
        Done
      </Button>
    </section>
  );
}
