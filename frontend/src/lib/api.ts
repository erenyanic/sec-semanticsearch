/**
 * Centralised API client for the SEC Semantic Search backend.
 *
 * All HTTP communication with the FastAPI backend flows through this
 * module.  It provides:
 *   1. A pre-configured Axios instance with the base URL and error
 *      interceptor.
 *   2. One function per API endpoint, fully typed with the interfaces
 *      from `types.ts`.
 *
 * Components never call `axios.get()` directly — they use these
 * functions, which keeps API details (URLs, method, body shape) in
 * one place.
 */

import axios, { AxiosError } from "axios";
import type {
  AdminSessionResponse,
  ApiError,
  ChangePasswordRequest,
  ClearAllResponse,
  CreateTokenRequest,
  DeleteByIdsRequest,
  DeleteByIdsResponse,
  DeleteResponse,
  FilingListParams,
  FilingListResponse,
  IngestRequest,
  InviteRequest,
  LinkResponse,
  NewTokenResponse,
  ParentSegment,
  Role,
  SearchRequest,
  SearchResponse,
  SearchResponseWire,
  SessionResponse,
  SetPasswordRequest,
  SetPasswordResponse,
  SignInRequest,
  StatusResponse,
  TaskListResponse,
  TaskResponse,
  TokenListResponse,
  UserListResponse,
} from "./types";

// ---------------------------------------------------------------------------
// Axios instance
// ---------------------------------------------------------------------------

/**
 * Pre-configured Axios instance.
 *
 * `baseURL` is empty because the Next.js dev server proxies `/api/*`
 * to the FastAPI backend (see `next.config.ts` rewrites).  In
 * production, the same relative paths work when FastAPI serves the
 * frontend or both sit behind a reverse proxy.
 */
const client = axios.create({
  headers: {
    "Content-Type": "application/json",
    ...(process.env.NEXT_PUBLIC_API_KEY
      ? { "X-API-Key": process.env.NEXT_PUBLIC_API_KEY }
      : {}),
  },
});

// ---------------------------------------------------------------------------
// EDGAR session credential interceptor
// ---------------------------------------------------------------------------

/**
 * Attach `X-Edgar-Name` and `X-Edgar-Email` headers from sessionStorage
 * to every outgoing request.  The backend uses these for EDGAR API calls
 * (ingest routes only), but attaching them globally is harmless — the
 * backend ignores them on non-ingest endpoints.
 *
 * Reading from `sessionStorage` directly (rather than importing the hook)
 * keeps this module free of React dependencies.
 */
client.interceptors.request.use((config) => {
  if (typeof window !== "undefined") {
    const name = sessionStorage.getItem("edgar_name");
    const email = sessionStorage.getItem("edgar_email");
    if (name && email) {
      config.headers["X-Edgar-Name"] = name;
      config.headers["X-Edgar-Email"] = email;
    }
  }
  return config;
});

// ---------------------------------------------------------------------------
// Error interceptor
// ---------------------------------------------------------------------------

/**
 * The API's error envelope, `{ error, message, details, hint }` (D27).
 *
 * Every API error has that body. Anything else (no answer, or a proxy's
 * own error page) becomes a `NetworkError` with Axios's message.
 */
export function extractApiError(err: unknown): ApiError {
  const data: unknown = err instanceof AxiosError ? err.response?.data : undefined;
  if (typeof data === "object" && data !== null && "error" in data && "message" in data) {
    return data as ApiError;
  }
  const message = err instanceof Error ? err.message : "An unexpected error occurred";
  return { error: "NetworkError", message, details: null, hint: null };
}

// ---------------------------------------------------------------------------
// Session (D2)
// ---------------------------------------------------------------------------

const SESSION_URL = "/api/auth/session";

/** Answers that mean this browser is not signed in (any more). */
export function isSignedOut(error: ApiError): boolean {
  return error.error === "not_signed_in" || error.error === "setup_required";
}

const sessionEndedListeners = new Set<() => void>();

/** Call `listener` when a request finds the session gone; returns the undo. */
export function onSessionEnded(listener: () => void): () => void {
  sessionEndedListeners.add(listener);
  return () => sessionEndedListeners.delete(listener);
}

client.interceptors.response.use(undefined, (err: unknown) => {
  if (
    err instanceof AxiosError &&
    err.config?.url !== SESSION_URL &&
    isSignedOut(extractApiError(err))
  ) {
    sessionEndedListeners.forEach((listener) => listener());
  }
  return Promise.reject(err);
});

/** Who is signed in. The cookie itself is out of the page's reach (HttpOnly). */
export async function getSession(): Promise<SessionResponse> {
  const { data } = await client.get<SessionResponse>(SESSION_URL);
  return data;
}

export async function signIn(body: SignInRequest): Promise<SessionResponse> {
  const { data } = await client.post<SessionResponse>("/api/auth/sign-in", body);
  return data;
}

export async function signOut(): Promise<void> {
  await client.post("/api/auth/sign-out");
}

/** End every session of the signed-in user, on every browser. */
export async function signOutEverywhere(): Promise<void> {
  await client.post("/api/auth/sign-out-everywhere");
}

/** Replace the own password; this browser stays signed in, the others do not. */
export async function changePassword(body: ChangePasswordRequest): Promise<void> {
  await client.post("/api/auth/change-password", body);
}

/** Use a one-time link's token to set the password. */
export async function setPassword(
  body: SetPasswordRequest,
): Promise<SetPasswordResponse> {
  const { data } = await client.post<SetPasswordResponse>(
    "/api/auth/set-password",
    body,
  );
  return data;
}

// ---------------------------------------------------------------------------
// User administration (admins only, D1)
// ---------------------------------------------------------------------------

export async function getUsers(): Promise<UserListResponse> {
  const { data } = await client.get<UserListResponse>("/api/users/");
  return data;
}

export async function inviteUser(body: InviteRequest): Promise<LinkResponse> {
  const { data } = await client.post<LinkResponse>("/api/users/", body);
  return data;
}

/** A new link to set the password; earlier unused ones stop working. */
export async function renewUserLink(id: number): Promise<LinkResponse> {
  const { data } = await client.post<LinkResponse>(`/api/users/${id}/link`);
  return data;
}

export async function setUserRole(id: number, role: Role): Promise<void> {
  await client.post(`/api/users/${id}/role`, { role });
}

export async function disableUser(id: number): Promise<void> {
  await client.post(`/api/users/${id}/disable`);
}

export async function enableUser(id: number): Promise<void> {
  await client.post(`/api/users/${id}/enable`);
}

export async function deleteUser(id: number): Promise<void> {
  await client.delete(`/api/users/${id}`);
}

// ---------------------------------------------------------------------------
// Tokens for programs (admins only, D45)
// ---------------------------------------------------------------------------

/** Every token, without the token itself, and the permissions one can have. */
export async function getTokens(): Promise<TokenListResponse> {
  const { data } = await client.get<TokenListResponse>("/api/tokens/");
  return data;
}

/** Create a token; the answer is the only time it is sent. */
export async function createToken(body: CreateTokenRequest): Promise<NewTokenResponse> {
  const { data } = await client.post<NewTokenResponse>("/api/tokens/", body);
  return data;
}

/** Refuse a token from now on, for good. */
export async function revokeToken(id: number): Promise<void> {
  await client.post(`/api/tokens/${id}/revoke`);
}

// ---------------------------------------------------------------------------
// Status
// ---------------------------------------------------------------------------

/** Fetch database overview. */
export async function getStatus(): Promise<StatusResponse> {
  const { data } = await client.get<StatusResponse>("/api/status/");
  return data;
}

// ---------------------------------------------------------------------------
// Filings
// ---------------------------------------------------------------------------

/** List one page of filings; `total` counts every match across pages. */
export async function getFilings(
  params?: FilingListParams,
): Promise<FilingListResponse> {
  const { data } = await client.get<FilingListResponse>("/api/filings/", {
    params,
  });
  return data;
}

/** Delete a single filing. */
export async function deleteFiling(
  accessionNumber: string,
): Promise<DeleteResponse> {
  const { data } = await client.delete<DeleteResponse>(
    `/api/filings/${encodeURIComponent(accessionNumber)}`,
  );
  return data;
}

/** Delete specific filings by accession numbers in a single request. */
export async function deleteFilingsByIds(
  accessionNumbers: string[],
): Promise<DeleteByIdsResponse> {
  const { data } = await client.post<DeleteByIdsResponse>(
    "/api/filings/delete-by-ids",
    { accession_numbers: accessionNumbers } satisfies DeleteByIdsRequest,
  );
  return data;
}

/** Clear all filings (requires confirm=true). */
export async function clearAllFilings(): Promise<ClearAllResponse> {
  const { data } = await client.delete<ClearAllResponse>("/api/admin/filings", {
    params: { confirm: true },
  });
  return data;
}

// ---------------------------------------------------------------------------
// Admin session
// ---------------------------------------------------------------------------

/** Check whether the current browser has an active admin session. */
export async function getAdminSession(): Promise<AdminSessionResponse> {
  const { data } = await client.get<AdminSessionResponse>("/api/admin/session");
  return data;
}

/** Start an admin session using the server-side admin key validator. */
export async function loginAdminSession(adminKey: string): Promise<void> {
  await client.post("/api/admin/session", { admin_key: adminKey });
}

/** Clear the current admin session cookie. */
export async function logoutAdminSession(): Promise<void> {
  await client.delete("/api/admin/session");
}

// ---------------------------------------------------------------------------
// Search
// ---------------------------------------------------------------------------

/**
 * Resolve each result's parent segment.
 *
 * The API sends a parent once, on the first result that cites it, and
 * only `parent_key` on later ones. Components read `parent_content`
 * per result, so the lookup happens here, once, at the API boundary.
 */
export function hydrateSearchResponse(wire: SearchResponseWire): SearchResponse {
  const parents = new Map<string, ParentSegment>();
  const results = wire.results.map(({ parent_key, parent, ...rest }) => {
    if (parent_key && parent) parents.set(parent_key, parent);
    const resolved = parent_key ? parents.get(parent_key) : undefined;
    return {
      ...rest,
      parent_content: resolved?.content ?? null,
      parent_truncated_start: resolved?.truncated_start ?? false,
      parent_truncated_end: resolved?.truncated_end ?? false,
    };
  });
  return {
    results,
    total_results: wire.total_results,
    search_time_ms: wire.search_time_ms,
  };
}

/** Execute a semantic search query. */
export async function search(body: SearchRequest): Promise<SearchResponse> {
  const { data } = await client.post<SearchResponseWire>("/api/search/", body);
  return hydrateSearchResponse(data);
}

// ---------------------------------------------------------------------------
// Ingest
// ---------------------------------------------------------------------------

/** Start a single-ticker ingestion task. */
export async function ingestAdd(body: IngestRequest): Promise<TaskResponse> {
  const { data } = await client.post<TaskResponse>("/api/ingest/add", body);
  return data;
}

/** Start a multi-ticker batch ingestion task. */
export async function ingestBatch(body: IngestRequest): Promise<TaskResponse> {
  const { data } = await client.post<TaskResponse>("/api/ingest/batch", body);
  return data;
}

/** List all ingestion tasks (active + recent). */
export async function getTasks(): Promise<TaskListResponse> {
  const { data } = await client.get<TaskListResponse>("/api/ingest/tasks");
  return data;
}

/** Cancel a running task. */
export async function cancelTask(taskId: string): Promise<void> {
  await client.delete(`/api/ingest/tasks/${encodeURIComponent(taskId)}`);
}
