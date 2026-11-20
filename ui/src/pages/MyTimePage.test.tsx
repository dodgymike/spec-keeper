/** TIME-7 My time render tests (SSR): the calm "not switched on" notices and one entry in each mode. */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { TimeRequestError, type TimeEntry } from "../api/timers";
import { EntryItem, TimeOffNotice, entryFailure, type EntryItemProps } from "./MyTimePage";

const entry = (over: Partial<TimeEntry> = {}): TimeEntry => ({
  id: "e1", project: "alpha", task_id: "t1", principal_sub: "me", principal_label: "Sam",
  started_at: "2026-11-19T09:00:00Z", ended_at: "2026-11-19T10:30:00Z", source: "manual", note: "Kick-off",
  locked: false, version: 2, created_at: "", updated_at: "", ...over,
});
const NOW = Date.parse("2026-11-19T12:00:00Z");

function item(over: Partial<EntryItemProps> = {}) {
  const props: EntryItemProps = {
    slug: "alpha", entry: entry(), title: "Draw the logo", person: null, mine: true, now: NOW,
    onSaved: () => {}, onDeleted: () => {}, onReload: () => {}, ...over,
  };
  return renderToStaticMarkup(
    <MemoryRouter>
      <ol>
        <EntryItem {...props} />
      </ol>
    </MemoryRouter>,
  );
}

describe("TimeOffNotice", () => {
  it("explains a not-yet-marked account calmly, with nothing alarming", () => {
    const html = renderToStaticMarkup(<TimeOffNotice reason="not_person" />);
    expect(html).toContain("Time tracking isn’t on for your account yet");
    expect(html).toContain("An administrator switches time tracking on for each person.");
    expect(html).toContain("sign out and sign back in");
    expect(html).not.toMatch(/error|denied|forbidden|403|agent|spec-humans|person yet/i);
    expect(html).not.toContain('role="alert"');
  });

  it("covers auth-off and a server without timers", () => {
    expect(renderToStaticMarkup(<TimeOffNotice reason="no_person" />)).toContain("Sign in to track time");
    expect(renderToStaticMarkup(<TimeOffNotice reason="unavailable" />)).toContain("isn’t available here");
  });
});

describe("EntryItem", () => {
  it("shows the task as a link to its board, the times, duration, source and note", () => {
    const html = item();
    expect(html).toContain('href="/boards/alpha?task=t1"');
    expect(html).toContain(">Draw the logo</a>");
    expect(html).toContain("1 h 30 min");
    expect(html).toContain("Timer");
    expect(html).toContain("Kick-off");
    // Each button is named with the task: "Edit Draw the logo".
    const titleId = html.match(/<p class="my-time__entry-task" id="([^"]+)"/)![1];
    for (const label of ["Edit", "Delete"]) {
      const btn = html.match(new RegExp(`<button[^>]*id="([^"]+)"[^>]*aria-labelledby="([^"]+)"[^>]*>${label}</button>`));
      expect(btn, label).not.toBeNull();
      expect(btn![2]).toBe(`${btn![1]} ${titleId}`);
    }
    expect(html).not.toContain("style=");
  });

  it("a deleted task still shows its time", () => {
    const html = item({ title: null });
    expect(html).toContain("Task not available");
    expect(html).not.toContain("href=");
  });

  it("an invoiced entry has no Edit or Delete", () => {
    const html = item({ entry: entry({ locked: true }) });
    expect(html).toContain(">Invoiced<");
    expect(html).not.toContain(">Edit<");
    expect(html).not.toContain(">Delete<");
  });

  it("a running entry offers only Stop timer, and only to its owner", () => {
    const running = entry({ ended_at: null });
    const mine = item({ entry: running });
    expect(mine).toContain(">Running<");
    expect(mine).toContain(">Stop timer</button>");
    expect(mine).not.toContain(">Edit<");
    expect(item({ entry: running, mine: false, person: "Sam" })).not.toContain("Stop timer");
  });

  it("names the person when the list shows everyone", () => {
    expect(item({ person: "Sam", mine: false })).toContain('class="my-time__entry-person">By Sam<');
    expect(item({ person: "you" })).toContain(">By you<");
    expect(item()).not.toContain("my-time__entry-person");
  });

  it("the edit form has labelled start, end and note fields", () => {
    const html = item({ initialMode: "edit" });
    for (const label of ["Start", "End", "Note (optional)"]) {
      const m = html.match(new RegExp(`<label for="([^"]+)">${label.replace(/[()]/g, "\\$&")}</label>`));
      expect(m, label).not.toBeNull();
      expect(html).toContain(`id="${m![1]}"`);
    }
    expect(html).toContain('type="datetime-local"');
    expect(html).toContain('maxLength="4000"');
    expect(html).toMatch(/<button type="submit"[^>]*>Save<\/button>/);
  });

  it("delete asks first, with Keep it before Delete entry", () => {
    const html = item({ initialMode: "confirm-delete" });
    expect(html).toContain("Delete this entry? This can’t be undone.");
    expect(html.indexOf("Keep it")).toBeLessThan(html.indexOf("Delete entry"));
  });
});

describe("entryFailure", () => {
  const e = (status: number, kind: TimeRequestError["kind"]) => new TimeRequestError(status, "m", undefined, kind);

  it("a 412 reloads and asks to redo, never retries", () => {
    expect(entryFailure(e(412, "stale"), "save", true)).toEqual({
      reload: "This entry was changed somewhere else, so the list has been reloaded. Make your change again.",
    });
  });

  it("someone else's entry you may see but not change is said plainly, not 'no longer exists' (reviewer P2)", () => {
    expect(entryFailure(e(404, "not_found"), "save", false)).toEqual({ problem: "You can see this person’s time but not change it." });
    expect(entryFailure(e(404, "not_found"), "delete", true)).toEqual({ reload: "This entry no longer exists. The list has been reloaded." });
  });

  it("maps the other failures to plain copy", () => {
    expect(entryFailure(e(409, "conflict"), "save", true)).toEqual({ problem: "This entry can’t be changed. It may have been invoiced, or it is still running." });
    expect(entryFailure(e(422, "invalid"), "save", true)).toMatchObject({ problem: expect.stringContaining("weren’t accepted") });
    expect(entryFailure(e(0, "network"), "delete", true)).toEqual({ problem: "Couldn’t delete this entry. Check your connection and try again." });
  });
});
