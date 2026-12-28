/**
 * The frontend's API types.
 *
 * Request and response types are names for the types generated from the
 * API's OpenAPI schema (`api-schema.ts`, D34). Never write their fields
 * here: change `sec_semantic_search/api/schemas.py`, run
 * `python scripts/export_openapi.py`, then `npm run types:generate`. The
 * build fails while either generated file is stale.
 *
 * Written by hand are only the shapes the OpenAPI schema does not contain:
 * the Next.js admin session, the search response after
 * `hydrateSearchResponse()`, and the WebSocket messages.
 */

import type { components, operations } from "./api-schema";

type Schemas = components["schemas"];

// ---------------------------------------------------------------------------
// Generated from the API's OpenAPI schema
// ---------------------------------------------------------------------------

/** Structured error returned by all 4xx/5xx API responses. */
export type ApiError = Schemas["ErrorResponse"];

export type TickerBreakdown = Schemas["TickerBreakdown"];
export type StatusResponse = Schemas["StatusResponse"];

export type Filing = Schemas["FilingSchema"];
export type FilingListResponse = Schemas["FilingListResponse"];
/** Query parameters of `GET /api/filings/`. */
export type FilingListParams = NonNullable<
  operations["list_filings_api_filings__get"]["parameters"]["query"]
>;
export type DeleteResponse = Schemas["DeleteResponse"];
export type BulkDeleteRequest = Schemas["BulkDeleteRequest"];
export type BulkDeleteResponse = Schemas["BulkDeleteResponse"];
export type DeleteByIdsRequest = Schemas["DeleteByIdsRequest"];
export type DeleteByIdsResponse = Schemas["DeleteByIdsResponse"];
export type ClearAllResponse = Schemas["ClearAllResponse"];

export type SearchRequest = Schemas["SearchRequest"];
export type ParentSegment = Schemas["ParentSegmentSchema"];
/** A search result as sent: the parent segment only on the first result citing it. */
export type SearchResultWire = Schemas["SearchResultSchema"];
/** `POST /api/search/` as sent. */
export type SearchResponseWire = Schemas["SearchResponse"];

export type TaskProgress = Schemas["TaskProgress"];
export type IngestResult = Schemas["IngestResultSchema"];
export type TaskStatus = Schemas["TaskStatus"];
export type TaskState = TaskStatus["status"];
export type IngestRequest = Schemas["IngestRequest"];
export type TaskResponse = Schemas["TaskResponse"];
export type TaskListResponse = Schemas["TaskListResponse"];

export type SessionResponse = Schemas["SessionResponse"];
export type Role = SessionResponse["role"];
export type SignInRequest = Schemas["SignInRequest"];
export type ChangePasswordRequest = Schemas["ChangePasswordRequest"];
export type SetPasswordRequest = Schemas["SetPasswordRequest"];
export type SetPasswordResponse = Schemas["SetPasswordResponse"];
export type EdgarIdentityRequest = Schemas["EdgarIdentityRequest"];
export type EdgarIdentityResponse = Schemas["EdgarIdentityResponse"];
export type User = Schemas["UserSchema"];
export type UserListResponse = Schemas["UserListResponse"];
export type InviteRequest = Schemas["InviteRequest"];
export type LinkResponse = Schemas["LinkResponse"];

export type Token = Schemas["TokenSchema"];
export type TokenListResponse = Schemas["TokenListResponse"];
export type CreateTokenRequest = Schemas["CreateTokenRequest"];
export type NewTokenResponse = Schemas["NewTokenResponse"];

export type GPUStatusResponse = Schemas["GPUStatusResponse"];
export type GPUUnloadResponse = Schemas["GPUUnloadResponse"];

// ---------------------------------------------------------------------------
// Next.js admin session (not an API route)
// ---------------------------------------------------------------------------

/** GET /api/admin/session, answered by the Next.js route handler. */
export interface AdminSessionResponse {
  admin_required: boolean;
  is_admin: boolean;
}

// ---------------------------------------------------------------------------
// Search results after hydrateSearchResponse()
// ---------------------------------------------------------------------------

/** A single search result, with its parent segment resolved.
 *
 * `content` is the small chunk that scored against the query vector.
 * `parent_content` is the broader segment that chunk came from — use
 * it as the display body and highlight `content` inside it. Falls back
 * to `content` when `parent_content` is null (single-chunk segment or
 * legacy data). The truncation flags are set when the parent is an
 * excerpt of a longer segment.
 */
export interface SearchResult extends Omit<SearchResultWire, "parent_key" | "parent"> {
  parent_content?: string | null;
  parent_truncated_start?: boolean;
  parent_truncated_end?: boolean;
}

/** `POST /api/search/` after `hydrateSearchResponse()`. */
export interface SearchResponse extends Omit<SearchResponseWire, "results"> {
  results: SearchResult[];
}

// ---------------------------------------------------------------------------
// WebSocket message types (server → client)
// ---------------------------------------------------------------------------

/**
 * Sent on connect — current state snapshot for reconnection.
 *
 * `seq` is the sequence number of the last message the snapshot already
 * reflects. Messages queued while no client was connected follow it; any
 * with `seq <= snapshot.seq` must not be counted again.
 */
export interface WsSnapshot {
  type: "snapshot";
  task_id: string;
  status: string;
  seq?: number;
  progress: TaskProgress;
  results: WsFilingResult[];
}

/** Per-task sequence number carried by every streamed message. */
interface WsSequenced {
  seq?: number;
}

/**
 * Pipeline step progress. `step_number` is the 0-based index into the
 * five stepper steps (0 Fetching, 1 Parsing, 2 Chunking, 3 Embedding,
 * 4 Storing), the same scale as `TaskProgress.step_index`.
 */
export interface WsStep extends WsSequenced {
  type: "step";
  step: string;
  step_number: number;
  total_steps: number;
  ticker?: string;
  form_type?: string;
}

/** Filing successfully ingested. */
export interface WsFilingDone extends WsSequenced {
  type: "filing_done";
  ticker: string;
  form_type: string;
  filing_date: string;
  accession_number: string;
  segments: number;
  chunks: number;
  time: number;
}

/** Filing skipped (duplicate). */
export interface WsFilingSkipped extends WsSequenced {
  type: "filing_skipped";
  ticker: string;
  form_type: string;
  accession_number?: string;
  reason: string;
}

/** Filing processing failed. */
export interface WsFilingFailed extends WsSequenced {
  type: "filing_failed";
  ticker: string;
  form_type: string;
  accession_number?: string;
  error: string;
}

/** Task completed successfully. */
export interface WsCompleted {
  type: "completed";
  results: WsFilingResult[];
  summary: {
    total: number;
    succeeded: number;
    skipped: number;
    failed: number;
  };
}

/** Task failed. */
export interface WsFailed {
  type: "failed";
  error: string;
  details?: string;
}

/** Task cancelled. */
export interface WsCancelled {
  type: "cancelled";
}

/** FIFO eviction occurred during demo mode ingest. */
export interface WsEviction extends WsSequenced {
  type: "eviction";
  filings_evicted: number;
  chunks_evicted: number;
  tickers_affected: string[];
}

/** WebSocket error (e.g., task not found). */
export interface WsError {
  type: "error";
  error: string;
}

/** Filing result as sent via WebSocket snapshot/completed messages. */
export interface WsFilingResult {
  ticker: string;
  form_type: string;
  filing_date: string;
  accession_number: string;
  segments: number;
  chunks: number;
  time: number;
}

/** Union of all possible WebSocket messages. */
export type WsMessage =
  | WsSnapshot
  | WsStep
  | WsFilingDone
  | WsFilingSkipped
  | WsFilingFailed
  | WsEviction
  | WsCompleted
  | WsFailed
  | WsCancelled
  | WsError;
