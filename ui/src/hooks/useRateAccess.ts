import { useEffect, useState } from "react";

import { probeRateAccess, type RateAccess } from "../api/rates";

/**
 * Whether the caller holds billing on `slug` (BILLING-7), asked once per slug.
 * `null` while asking. The rates entry is offered only on `"billing"`: a caller
 * without billing gets the server's missing-project 404, and is shown nothing.
 */
export function useRateAccess(slug: string): RateAccess | null {
  const [access, setAccess] = useState<{ slug: string; value: RateAccess } | null>(null);
  useEffect(() => {
    let cancelled = false;
    probeRateAccess(slug).then((value) => {
      if (!cancelled) setAccess({ slug, value });
    });
    return () => {
      cancelled = true;
    };
  }, [slug]);
  return access && access.slug === slug ? access.value : null;
}
