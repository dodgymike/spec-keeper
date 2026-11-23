/** BOARDUI-12: the task edit mode's pure logic. */
import { describe, expect, it } from "vitest";

import type { Task } from "../api/types";
import {
  buildPatch,
  describeChanges,
  draftFromTask,
  editConsequences,
  epicMoveClient,
  heldBy,
  isEmptyPatch,
  knownOwners,
  ownerError,
  rebaseDraft,
  validateEdit,
} from "./taskEdit";

const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
const EPICS = [
  { key: "WEB", title: "Website", client_id: null },
  { key: "BRAND", title: "Brand", client_id: BOLT },
  { key: "PIN", title: "Pinned to Acme", client_id: ACME },
];
const base = {
  public_id: "t1",
  title: "Brief",
  description: "Body",
  epic_key: "WEB",
  priority: "P2",
  component: "UI",
  owner: null,
  status: "todo",
  client_id: null,
  version: 4,
} as unknown as Task;
const names = { status: "ready" as const, byId: new Map([[BOLT, { name: "Bolt", archived: false }], [ACME, { name: "Acme", archived: false }]]) };

describe("buildPatch", () => {
  it("is empty when nothing changed (including whitespace-only differences in optional fields)", () => {
    expect(isEmptyPatch(buildPatch(base, draftFromTask(base)))).toBe(true);
    expect(isEmptyPatch(buildPatch({ ...base, component: null, description: null }, { ...draftFromTask(base), component: "  ", description: " " }))).toBe(true);
  });

  it("sends only the changed fields, empty optional fields as null, never agent", () => {
    const patch = buildPatch(base, { ...draftFromTask(base), title: " New ", epicKey: "", priority: "", component: "", owner: " bob " });
    expect(patch).toEqual({ title: "New", epic_key: null, priority: null, component: null, owner: "bob" });
    expect("agent" in patch).toBe(false);
  });

  it("never rewrites an untouched value the API stored padded with spaces", () => {
    const padded = { ...base, title: "T ", component: " UI ", owner: " a", description: "  " } as Task;
    expect(buildPatch(padded, draftFromTask(padded))).toEqual({});
  });

  it("clears a description with null and unassigns with null, never an empty string", () => {
    expect(buildPatch({ ...base, owner: "alice" }, { ...draftFromTask(base), description: "", owner: "" })).toEqual({ description: null, owner: null });
  });
});

describe("ownerError", () => {
  it("accepts empty (no owner) and a normal slug", () => {
    expect(ownerError("")).toBeUndefined();
    expect(ownerError("feature-runner")).toBeUndefined();
  });
  it("refuses NUL, a lone surrogate, over 200 code points and over 512 bytes", () => {
    expect(ownerError("a\u0000b")).toMatch(/plain text/);
    expect(ownerError("a\uD800b")).toMatch(/plain text/);
    expect(ownerError("x".repeat(201))).toMatch(/200/);
    expect(ownerError("\u{1F600}".repeat(129))).toMatch(/200/); // 129 code points, 516 bytes
  });
});

describe("validateEdit", () => {
  it("lets a task keep an epic the (lagging) list does not have, but not choose one", () => {
    const orphan = { ...base, epic_key: "OLD" } as Task;
    expect(validateEdit(draftFromTask(orphan), orphan, EPICS)).toEqual({});
    expect(validateEdit({ ...draftFromTask(base), epicKey: "OLD" }, base, EPICS).epicKey).toBeDefined();
  });
  it("adds the owner rule to the create rules", () => {
    expect(Object.keys(validateEdit({ ...draftFromTask(base), title: "", owner: "a\u0000" }, base, EPICS)).sort()).toEqual(["owner", "title"]);
  });
});

describe("epicMoveClient", () => {
  const project = { client_id: ACME };
  it("is the before/after client when the move changes it", () => {
    expect(epicMoveClient(base, "WEB", "BRAND", EPICS, project)).toEqual({ from: ACME, to: BOLT });
    expect(epicMoveClient(base, "BRAND", null, EPICS, project)).toEqual({ from: BOLT, to: ACME });
  });
  it("is null when the client stays: same effective client, or the task has its own override", () => {
    expect(epicMoveClient(base, "WEB", "PIN", EPICS, project)).toBeNull();
    expect(epicMoveClient(base, "WEB", null, EPICS, project)).toBeNull();
    expect(epicMoveClient({ client_id: BOLT }, "WEB", "BRAND", EPICS, project)).toBeNull();
  });
  it("names no client when neither the epic nor the project has one", () => {
    expect(epicMoveClient(base, "BRAND", "WEB", EPICS, { client_id: null })).toEqual({ from: BOLT, to: null });
  });
});

describe("describeChanges and editConsequences", () => {
  it("lists each change old → new, summarising the description", () => {
    const patch = { title: "New", description: "x".repeat(1200), epic_key: "BRAND", owner: "bob" };
    expect(describeChanges(base, patch, EPICS)).toEqual([
      { label: "Title", from: "Brief", to: "New" },
      { label: "Description", from: "4 characters", to: "Edited, 1,200 characters" },
      { label: "Epic", from: "WEB – Website", to: "BRAND – Brand" },
      { label: "Owner", from: "No owner", to: "bob" },
    ]);
  });
  it("states the client change and that it needs billing, unless the caller holds it", () => {
    const [without] = editConsequences(base, { epic_key: "BRAND" }, EPICS, { client_id: ACME }, names, false);
    expect(without).toBe(
      "Its client changes from Acme to Bolt. Time already logged on this task moves too, in reports and billing. You don't have billing access on this project, so the server will refuse this. Pick another epic or ask a manager.",
    );
    const [unknown] = editConsequences(base, { epic_key: "BRAND" }, EPICS, { client_id: ACME }, names, null);
    expect(unknown).toMatch(/This needs billing access on this project \(manager or billing member\)\.$/);
    const [withBilling] = editConsequences(base, { epic_key: "BRAND" }, EPICS, { client_id: ACME }, names, true);
    expect(withBilling).not.toMatch(/needs billing/);
    expect(editConsequences(base, { epic_key: "PIN" }, EPICS, { client_id: ACME }, names, false)).toEqual([]);
  });
  it("says what an owner change does, including that it locks other writers out until done", () => {
    expect(editConsequences({ ...base, owner: "a" } as Task, { owner: null }, EPICS, null, names, null)).toEqual([
      "Unassigns the task. An agent working on it is not told to stop.",
    ]);
    expect(editConsequences({ ...base, owner: "a" } as Task, { owner: "bob" }, EPICS, null, names, null, ["bob"])).toEqual([
      "Assigns the task to bob. Until it is done, only bob or a project manager can change it. This starts no lease and does not notify bob. a is not told to stop.",
    ]);
    expect(editConsequences(base, { owner: "bbo" }, EPICS, null, names, null, ["bob"])[1]).toBe(
      "No loaded task is owned by bbo. Check the spelling.",
    );
    expect(editConsequences({ ...base, status: "done" } as Task, { owner: "bob" }, EPICS, null, names, null)[0]).not.toMatch(/Until it is done/);
  });
});

describe("heldBy", () => {
  it("is the owner of an open task, and nobody for a finished one or an unowned one", () => {
    expect(heldBy({ owner: "agent-7", status: "in_progress" })).toBe("agent-7");
    expect(heldBy({ owner: "agent-7", status: "done" })).toBeNull();
    expect(heldBy({ owner: null, status: "todo" })).toBeNull();
  });
});

describe("rebaseDraft", () => {
  it("keeps the user's edits and takes every untouched field from the fresh record", () => {
    const fresh = { ...base, description: "Changed elsewhere", priority: "P1", version: 5 } as Task;
    const draft = { ...draftFromTask(base), title: "Mine", priority: "P0" };
    const out = rebaseDraft(draft, base, fresh);
    expect(out).toEqual({ ...draftFromTask(fresh), title: "Mine", priority: "P0" });
    // The untouched description is not sent back as its old value.
    expect(buildPatch(fresh, out)).toEqual({ title: "Mine", priority: "P0" });
  });

  it("after a 412 keeps the user's sprint edit, and never resends the other writer's sprint (reviewer P2-4)", () => {
    const mine = rebaseDraft({ ...draftFromTask({ ...base, sprint: "S1" } as Task), sprint: "S2" }, { ...base, sprint: "S1" } as Task, { ...base, sprint: "S3", version: 5 } as Task);
    expect(mine.sprint).toBe("S2");
    const theirs = rebaseDraft({ ...draftFromTask({ ...base, sprint: "S1" } as Task), title: "Mine" }, { ...base, sprint: "S1" } as Task, { ...base, sprint: "S3", version: 5 } as Task);
    expect(theirs.sprint).toBe("S3");
    expect(buildPatch({ ...base, sprint: "S3", version: 5 } as Task, theirs)).toEqual({ title: "Mine" });
  });
});

describe("knownOwners", () => {
  it("lists distinct trimmed owners, sorted", () => {
    expect(knownOwners([{ owner: "bob" }, { owner: null }, { owner: " amy " }, { owner: "bob" }])).toEqual(["amy", "bob"]);
  });
});
