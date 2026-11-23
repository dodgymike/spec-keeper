import { actorParts, actorTitle } from "../lib/authorship";
import "./Actor.css";

/**
 * A note's author (L8): the label (unverified) first, then the verified poster
 * in a muted "(via …)". Both parts are bidi-isolated so a label carrying
 * direction controls cannot reorder the verified part, and the verified part
 * is its own element, so a label that merely LOOKS like "x (via y)" still
 * shows the real poster after it, styled differently.
 */
export function Actor({
  verified,
  label,
  className,
}: {
  verified: string | null | undefined;
  label: string | null | undefined;
  className?: string;
}) {
  const { primary, via } = actorParts(verified, label);
  return (
    <span className={className} title={actorTitle(verified, label)}>
      <bdi>{primary}</bdi>
      {via && (
        <span className="actor__via">
          {" "}(via <bdi>{via}</bdi>)<span className="actor__sr-only">; label unverified</span>
        </span>
      )}
    </span>
  );
}
