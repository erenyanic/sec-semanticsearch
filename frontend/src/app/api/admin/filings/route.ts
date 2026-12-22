import { NextRequest, NextResponse } from "next/server";

import {
  buildBackendAuthHeaders,
  getBackendBaseUrl,
  hasValidAdminSession,
  isOwnOrigin,
} from "@/lib/adminAuth";

export async function DELETE(request: NextRequest): Promise<NextResponse> {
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

  const search = request.nextUrl.search || "";
  const response = await fetch(`${getBackendBaseUrl()}/api/filings/${search}`, {
    method: "DELETE",
    headers: buildBackendAuthHeaders(request),
    cache: "no-store",
  });
  const data = await response.json();
  return NextResponse.json(data, { status: response.status });
}