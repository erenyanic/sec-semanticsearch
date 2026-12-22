import { NextRequest, NextResponse } from "next/server";

import {
  buildBackendAuthHeaders,
  getBackendBaseUrl,
  hasValidAdminSession,
  isOwnOrigin,
} from "@/lib/adminAuth";

export async function POST(request: NextRequest): Promise<NextResponse> {
  if (!isOwnOrigin(request)) {
    return NextResponse.json(
      { error: "origin_refused", message: "Request from another origin." },
      { status: 403 },
    );
  }
  if (!hasValidAdminSession(request)) {
    return NextResponse.json(
      { error: "admin_required", message: "Admin access required." },
      { status: 403 },
    );
  }

  const body = await request.text();
  const response = await fetch(`${getBackendBaseUrl()}/api/filings/bulk-delete`, {
    method: "POST",
    headers: buildBackendAuthHeaders(request),
    body,
    cache: "no-store",
  });
  const data = await response.json();
  return NextResponse.json(data, { status: response.status });
}