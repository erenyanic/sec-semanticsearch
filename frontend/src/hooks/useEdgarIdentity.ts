import { useQuery } from "@tanstack/react-query";

import { getEdgarIdentity } from "@/lib/api";
import type { EdgarIdentityResponse } from "@/lib/types";

export const EDGAR_IDENTITY_KEY = ["edgar-identity"] as const;

/**
 * The signed-in user's EDGAR identity, from their profile (D68).
 *
 * Held in memory only, like every query; never put it in browser storage.
 */
export function useEdgarIdentity() {
  return useQuery<EdgarIdentityResponse>({
    queryKey: EDGAR_IDENTITY_KEY,
    queryFn: getEdgarIdentity,
  });
}
