/**
 * PORTAL-4: client-facing words for statuses, relations and dates. Plain,
 * studio-to-client language: no internal jargon, no raw enum values.
 */
import type { PortalRelation } from "./api";

const STATUS_LABELS: Record<string, string> = {
  todo: "Not started",
  in_progress: "In progress",
  blocked: "On hold",
  deferred: "Postponed",
  done: "Done",
  superseded: "Replaced",
  cancelled: "Cancelled",
};

/** A status the server knows gets its label; anything else is shown humanised, never raw. */
export function statusLabel(status: string | null | undefined): string {
  if (!status) return "Status not set";
  return STATUS_LABELS[status] ?? humanise(status);
}

/** True for a status with a colour token (`--color-status-<status>`). */
export function knownStatus(status: string | null | undefined): boolean {
  return Boolean(status && status in STATUS_LABELS);
}

function humanise(value: string): string {
  const words = value.replace(/[_-]+/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "Status not set";
}

/** How a linked task relates to this one, read from this task's side. */
export function relationLabel(rel: Pick<PortalRelation, "direction" | "kind">): string {
  const out = rel.direction === "outgoing";
  switch (rel.kind) {
    case "blocks":
      return out ? "Needed before" : "Waiting on";
    case "supersedes":
      return out ? "Replaces" : "Replaced by";
    case "follow_up":
      return "Follow-up";
    default:
      return "Related";
  }
}

const DATE_FMT = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
const DATE_TIME_FMT = new Intl.DateTimeFormat(undefined, {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

function parse(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** A short date in the reader's locale (e.g. "21 Nov 2026" or "Nov 21, 2026"), or null for a missing/invalid value. */
export function formatDate(iso: string | null | undefined): string | null {
  const d = parse(iso);
  return d ? DATE_FMT.format(d) : null;
}

/** A short date and time in the reader's locale, or null. */
export function formatDateTime(iso: string | null | undefined): string | null {
  const d = parse(iso);
  return d ? DATE_TIME_FMT.format(d) : null;
}
