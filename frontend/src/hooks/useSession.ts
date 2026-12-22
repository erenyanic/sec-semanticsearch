import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { extractApiError, getSession, isSignedOut, onSessionEnded, signIn } from "@/lib/api";
import type { ApiError, SessionResponse, SignInRequest } from "@/lib/types";

const SESSION_KEY = ["session"] as const;

/** The previous user's EDGAR identity must not reach the next one's requests. */
function forgetEdgarIdentity(): void {
  sessionStorage.removeItem("edgar_name");
  sessionStorage.removeItem("edgar_email");
}

/** Who is signed in, shared by every component through React Query's cache. */
export function useSession() {
  const query = useQuery<SessionResponse>({
    queryKey: SESSION_KEY,
    queryFn: getSession,
    // The answer "not signed in" is final; an outage is worth another try.
    retry: (count, err) => count < 1 && !isSignedOut(extractApiError(err)),
  });
  // A failed refetch keeps the old data, so the error decides first.
  const error: ApiError | null = query.isError ? extractApiError(query.error) : null;
  return {
    account: error === null ? query.data : undefined,
    error,
    refetch: query.refetch,
  };
}

/** Ask again who is signed in when any request finds the session gone. */
export function useSessionEnd(): void {
  const queryClient = useQueryClient();
  useEffect(
    () =>
      onSessionEnded(() => {
        void queryClient.invalidateQueries({ queryKey: SESSION_KEY });
      }),
    [queryClient],
  );
}

export function useSignIn() {
  const queryClient = useQueryClient();
  return async (body: SignInRequest): Promise<void> => {
    const account = await signIn(body);
    forgetEdgarIdentity();
    // Nothing cached for the previous user is shown to this one.
    queryClient.removeQueries({ predicate: (query) => query.queryKey[0] !== SESSION_KEY[0] });
    queryClient.setQueryData(SESSION_KEY, account);
  };
}

/** Leave the page after `end` (`signOut` or `signOutEverywhere`) has succeeded. */
export function useSignOut(end: () => Promise<void>) {
  return async (): Promise<void> => {
    await end();
    forgetEdgarIdentity();
    // A full page load drops everything the page holds in memory.
    window.location.reload();
  };
}
