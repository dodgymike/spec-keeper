/**
 * Who wrote a note, as the dashboard shows it (L8, ACCESS-7).
 *
 * Under Cognito the server stores the VERIFIED caller as a note's `author`
 * and keeps the name the request sent as `author_label`. A read-only gate's
 * verdict is posted by its caller under the gate's name, so the label is what
 * a reader recognises ("reviewer"); the verified poster follows it when the
 * two differ. On the deployed pool the verified value is the caller's Cognito
 * sub, an opaque uuid, so it is shortened inline and given in full in the
 * tooltip. The label is unverified display text, never an identity.
 *
 * (Events keep their asserted `agent` unchanged; their verified `agent_sub`
 * is per-person time and is not shown here.)
 */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** A verified id for inline display: a uuid is shortened to its first 8. */
export function shortActor(verified: string): string {
  return UUID_RE.test(verified) ? `${verified.slice(0, 8)}…` : verified;
}

export interface ActorParts {
  /** The name to lead with (label, else verified, else an em dash). */
  primary: string;
  /** The verified poster, shortened, when it differs from the label. */
  via: string | null;
}

export function actorParts(verified: string | null | undefined, label: string | null | undefined): ActorParts {
  const v = verified || null;
  const l = label || null;
  if (l && v && l !== v) return { primary: l, via: shortActor(v) };
  if (l) return { primary: l, via: null };
  return { primary: v ? shortActor(v) : "—", via: null };
}

/** Plain text (tests, filters): "reviewer (via 3f2a1b2c…)". */
export function actorText(verified: string | null | undefined, label: string | null | undefined): string {
  const { primary, via } = actorParts(verified, label);
  return via ? `${primary} (via ${via})` : primary;
}

/** The `title` tooltip: the full verified poster, and that the label is unverified. */
export function actorTitle(verified: string | null | undefined, label: string | null | undefined): string | undefined {
  if (verified && label && verified !== label) return `Verified poster: ${verified}. Label "${label}" is unverified.`;
  if (verified && !label && UUID_RE.test(verified)) return `Verified poster: ${verified}.`;
  return undefined;
}
