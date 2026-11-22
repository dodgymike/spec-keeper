/** BOARDUI-13: the epic form's pure logic. */
import { describe, expect, it } from "vitest";

import type { Epic } from "../api/types";
import {
  EPIC_KEY_RE,
  buildEpicCreate,
  buildEpicPatch,
  describeEpicChanges,
  draftFromEpic,
  joinDescription,
  conflictingFields,
  rebaseEpicDraft,
  splitDescription,
  staleFields,
  tldrPreview,
  validateEpic,
} from "./epicForm";
import { epicWriteFailure, movedParts } from "./epicWriteFailure";
import { EpicCheckError, EpicStaleError } from "../api/epicsWrite";
import { ApiError } from "../api/client";
import { TaskConflictError, TaskForbiddenError, TaskNetworkError } from "../api/tasksWrite";

const epic = (over: Partial<Epic> = {}): Epic => ({
  public_id: "e1",
  key: "BRAND",
  title: "Brand refresh",
  description: "New logo and type. Then the site.\n\nDetails line one.\nLine two.",
  section: "backlog",
  position: 0,
  ...over,
});

describe("splitDescription / joinDescription", () => {
  it("splits at the first blank line and joins with one", () => {
    expect(splitDescription(epic().description)).toEqual({ tldr: "New logo and type. Then the site.", details: "Details line one.\nLine two." });
    expect(joinDescription("A.", "B")).toBe("A.\n\nB");
  });
  it("handles none, one paragraph, CRLF and leading blank lines", () => {
    expect(splitDescription(null)).toEqual({ tldr: "", details: "" });
    expect(splitDescription("Only.")).toEqual({ tldr: "Only.", details: "" });
    expect(splitDescription("\r\n\r\nA.\r\n\r\nB")).toEqual({ tldr: "A.", details: "B" });
    expect(joinDescription(" ", " ")).toBeNull();
    expect(joinDescription("", "B")).toBe("B");
  });
  it("previews what the card shows: the first sentence of the first paragraph", () => {
    expect(tldrPreview({ tldr: "New logo and type. Then the site.", details: "x" })).toBe("New logo and type.");
    expect(tldrPreview({ tldr: "", details: "" })).toBe("");
  });
});

describe("validateEpic", () => {
  it("needs a well-formed, unused key on create, and a title", () => {
    expect(validateEpic({ key: "", title: "", tldr: "", details: "" }, true, []).key).toMatch(/Enter a key/);
    expect(validateEpic({ key: "brand", title: "t", tldr: "", details: "" }, true, []).key).toMatch(/capital letters/);
    expect(validateEpic({ key: "BRAND", title: "t", tldr: "", details: "" }, true, ["BRAND"]).key).toMatch(/already exists/);
    expect(validateEpic({ key: "WEB-2", title: " ", tldr: "", details: "" }, true, []).title).toBe("Enter a title.");
    expect(validateEpic({ key: "", title: "t", tldr: "", details: "" }, false, [])).toEqual({});
  });
  it("matches every real key shape and refuses path-unsafe ones", () => {
    for (const k of ["ACCESS", "BOARDS-PRE", "SEC_X", "A1"]) expect(EPIC_KEY_RE.test(k)).toBe(true);
    for (const k of ["a", "1A", "A/B", "A B", "..", "A".repeat(33)]) expect(EPIC_KEY_RE.test(k)).toBe(false);
  });
});

describe("buildEpicCreate / buildEpicPatch", () => {
  it("creates with the key, title and joined description only", () => {
    expect(buildEpicCreate({ key: " BRAND ", title: " Brand ", tldr: "A.", details: "" })).toEqual({ key: "BRAND", title: "Brand", description: "A." });
    expect(buildEpicCreate({ key: "X", title: "t", tldr: "", details: "" })).toEqual({ key: "X", title: "t" });
  });
  it("patches only what changed; an untouched description is never rewritten", () => {
    const base = epic({ description: "\n\nA.\r\n\r\n\nB  " });
    expect(buildEpicPatch(base, draftFromEpic(base))).toEqual({});
    expect(buildEpicPatch(base, { ...draftFromEpic(base), title: "New" })).toEqual({ title: "New" });
    expect(buildEpicPatch(base, { ...draftFromEpic(base), tldr: "" , details: "" })).toEqual({ description: null });
  });
});

describe("staleFields and rebaseEpicDraft", () => {
  it("refuses only when a field the patch writes moved", () => {
    const seen = epic();
    expect(staleFields(seen, { ...seen, title: "Other" }, { description: "x" })).toEqual([]);
    expect(staleFields(seen, { ...seen, title: "Other" }, { title: "x" })).toEqual(["title"]);
    expect(staleFields(seen, { ...seen, description: "moved" }, { title: "x", description: "y" })).toEqual(["description"]);
  });
  it("keeps the user's own edits on top of the fresh epic", () => {
    const seen = epic();
    const fresh = epic({ title: "Renamed elsewhere" });
    const draft = { ...draftFromEpic(seen), tldr: "Mine." };
    expect(rebaseEpicDraft(draft, seen, fresh)).toEqual({ ...draftFromEpic(fresh), tldr: "Mine." });
  });
  it("lists the review lines", () => {
    const seen = epic();
    expect(describeEpicChanges(seen, { ...draftFromEpic(seen), title: "X", details: "" })).toEqual([
      { label: "Title", from: "Brand refresh", to: "X" },
      { label: "Details", from: "27 characters", to: "None (cleared)" },
    ]);
  });
});

describe("epicWriteFailure", () => {
  it("explains a stale refusal, a duplicate key and a missing epic, never in server words", () => {
    expect(epicWriteFailure(new EpicStaleError(["title"], epic(), epic({ title: "X" })), "saved", "BRAND").message).toBe(
      "Not saved: someone changed this epic's title since you opened it. Their version is shown under each field you edited. Compare, then review and save again.",
    );
    const dup = epicWriteFailure(new TaskConflictError("Epic 'BRAND' already exists.", {}, null), "created", "BRAND");
    expect(dup.fields.key).toBe("Epic BRAND already exists.");
    expect(epicWriteFailure(new ApiError(404, "Epic not found.", {}), "saved", "BRAND").message).toBe("Epic BRAND no longer exists, or you can't see it. Nothing was saved.");
  });
  it("words the edge block and an unknown outcome for epics", () => {
    expect(epicWriteFailure(new TaskForbiddenError("x", undefined, true), "created", "X").message).toMatch(/Edit the title, TL;DR or details and retry/);
    const lost = epicWriteFailure(new TaskNetworkError(new TypeError("x")), "created", "X");
    expect(lost.message).toBe("No response from the Spec Server. The epic may have been created. The epics have been reloaded: check before trying again.");
    expect(lost.recovery).toBe("reload_epics");
    expect(epicWriteFailure(new TaskForbiddenError("nope", {}, false), "saved", "X").recovery).toBe("read_only");
  });
});

describe("after a stale refusal (BOARDUI-13 gate fixes)", () => {
  it("names what moved in the form's words: title, TL;DR, details", () => {
    const seen = epic();
    expect(movedParts({ seen, current: epic({ description: "New logo and type. Then the site.\n\nOther details." }) })).toBe("details");
    expect(movedParts({ seen, current: epic({ title: "T", description: "Changed. \n\nOther." }) })).toBe("title, TL;DR and details");
  });
  it("shows the other writer's value only for fields both changed", () => {
    const seen = epic();
    const fresh = epic({ title: "Theirs", description: "New logo and type. Then the site.\n\nTheir details." });
    const draft = { ...draftFromEpic(seen), details: "My details.", tldr: "Mine." };
    expect(conflictingFields(draft, seen, fresh)).toEqual({ details: "Their details." });
  });
  it("a failed re-read says nothing was saved (the PATCH was never sent)", () => {
    expect(epicWriteFailure(new EpicCheckError(new ApiError(503, "x", {})), "saved", "B").message).toBe(
      "Couldn't check the epic before saving (HTTP 503), so nothing was saved. Try again.",
    );
  });
  it("an edit to Details' leading indentation is a change; untouched indentation survives the join", () => {
    const base = epic({ description: "A.\n\n    code()" });
    expect(buildEpicPatch(base, draftFromEpic(base))).toEqual({});
    expect(buildEpicPatch(base, { ...draftFromEpic(base), details: "code()" })).toEqual({ description: "A.\n\ncode()" });
    expect(joinDescription("A.", "    code()")).toBe("A.\n\n    code()");
  });
  it("a create whose answer was lost is kind unknown (the dialog then checks the key)", () => {
    expect(epicWriteFailure(new TaskNetworkError(new TypeError("x")), "created", "X").kind).toBe("unknown");
  });
});
