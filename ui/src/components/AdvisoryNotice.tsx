import { advisoryText, type Advisory } from "../lib/advisories";
import "./AdvisoryNotice.css";

export interface AdvisoryNoticeProps {
  advisories: ReadonlyArray<Advisory>;
  /** What was written, for the copy. */
  entity: "task" | "epic";
  /** Names it in the heading, e.g. "SPEC-42". */
  subject?: string;
  /** Offer "Dismiss" (the page clears the notice). */
  onDismiss?: () => void;
}

/**
 * SPRINT-17: the advisories a successful write carried (`lib/advisories.ts`),
 * as a calm note: the write landed, nothing failed. The accent colour, never
 * the error red. Renders nothing for none.
 *
 * NOT a live region: a region inserted already filled is often not read out.
 * Each surface appends {@link advisorySpeech} to the status region it already
 * keeps mounted ("Changes saved.", the page's created line), so a screen
 * reader hears it with the write's own announcement.
 */
export function AdvisoryNotice({ advisories, entity, subject, onDismiss }: AdvisoryNoticeProps) {
  if (advisories.length === 0) return null;
  return (
    <div className="advisory-notice">
      <p className="advisory-notice__heading">
        {subject ? `Note on ${subject}` : "Note"}
      </p>
      <ul className="advisory-notice__list">
        {advisories.map((a, i) => (
          <li key={`${a.code}-${i}`}>{advisoryText(a, entity)}</li>
        ))}
      </ul>
      {onDismiss && (
        <button type="button" className="advisory-notice__dismiss" onClick={onDismiss}>
          Dismiss<span className="sr-only"> note</span>
        </button>
      )}
    </div>
  );
}

/** The advisories as one sentence run, for appending to an announcement ("" for none). */
export function advisorySpeech(advisories: ReadonlyArray<Advisory>, entity: "task" | "epic"): string {
  return advisories.map((a) => advisoryText(a, entity)).join(" ");
}
