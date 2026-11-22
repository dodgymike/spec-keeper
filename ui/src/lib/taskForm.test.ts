/** BOARDUI-11: the task form's pure logic. */
import { describe, expect, it } from "vitest";
// The server's source, as text (Vite `?raw`, typed by vite/client): pins BILLING_REFUSAL to the server constant.
import clientsPy from "../../../app/storage/clients.py?raw";

import { ApiError } from "../api/client";
import {
  TaskConflictError,
  TaskForbiddenError,
  TaskNetworkError,
  TaskNotFoundError,
  TaskVersionConflictError,
} from "../api/tasksWrite";
import type { Task } from "../api/types";
import {
  BILLING_REFUSAL,
  EMPTY_DRAFT,
  TITLE_MAX,
  buildCreateBody,
  codePoints,
  epicBillsElsewhere,
  fieldErrorsOf,
  findCreatedTask,
  firstInvalid,
  knownComponents,
  reconcileQuery,
  taskWriteFailure,
  validateTaskDraft,
} from "./taskForm";

const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
const EPICS = [{ key: "WEB" }, { key: "BRAND" }];

describe("validateTaskDraft", () => {
  it("needs a title that is not just spaces", () => {
    expect(validateTaskDraft(EMPTY_DRAFT, EPICS).title).toBe("Enter a title.");
    expect(validateTaskDraft({ ...EMPTY_DRAFT, title: "   " }, EPICS).title).toBe("Enter a title.");
    expect(validateTaskDraft({ ...EMPTY_DRAFT, title: "Brief" }, EPICS)).toEqual({});
  });

  it("counts the title in code points, as the server does", () => {
    const emoji = "\u{1F600}".repeat(TITLE_MAX); // 512 code points, 1024 UTF-16 units
    expect(codePoints(emoji)).toBe(TITLE_MAX);
    expect(validateTaskDraft({ ...EMPTY_DRAFT, title: emoji }, EPICS).title).toBeUndefined();
    expect(validateTaskDraft({ ...EMPTY_DRAFT, title: emoji + "x" }, EPICS).title).toMatch(/512 characters/);
  });

  it("refuses an epic the project no longer has, a bad priority and an overlong description", () => {
    const errors = validateTaskDraft(
      { ...EMPTY_DRAFT, title: "t", epicKey: "GONE", priority: "P9", description: "x".repeat(16385) },
      EPICS,
    );
    expect(Object.keys(errors).sort()).toEqual(["description", "epicKey", "priority"]);
    expect(firstInvalid(errors)).toBe("description");
  });
});

describe("buildCreateBody", () => {
  it("sends only the title when nothing else is filled in, never key/status/section/client_id", () => {
    expect(buildCreateBody({ ...EMPTY_DRAFT, title: "  Brief  " })).toEqual({ title: "Brief" });
  });

  it("sends every filled field, the description as typed and the component trimmed", () => {
    expect(
      buildCreateBody({ title: "Brief", description: " Line one\n", epicKey: "WEB", priority: "P1", component: " UI ", sprint: "" }),
    ).toEqual({ title: "Brief", description: " Line one\n", epic_key: "WEB", priority: "P1", component: "UI" });
  });
});

describe("epicBillsElsewhere", () => {
  it("is null for no epic, an inheriting epic, or an epic pinned to the project's own client", () => {
    expect(epicBillsElsewhere(null, { client_id: ACME })).toBeNull();
    expect(epicBillsElsewhere({ client_id: null }, { client_id: ACME })).toBeNull();
    expect(epicBillsElsewhere({ client_id: ACME }, { client_id: ACME })).toBeNull();
  });

  it("names the epic's client when it differs from the project's, or the project has none", () => {
    expect(epicBillsElsewhere({ client_id: BOLT }, { client_id: ACME })).toBe(BOLT);
    expect(epicBillsElsewhere({ client_id: BOLT }, { client_id: null })).toBe(BOLT);
  });
});

describe("taskWriteFailure", () => {
  it("tells the edge block (edit and retry) from a permission 403 (read-only) and a billing 403 (pick another epic)", () => {
    const edge = taskWriteFailure(new TaskForbiddenError("HTTP 403", undefined, true), "created");
    expect(edge.kind).toBe("blocked");
    expect(edge.recovery).toBe("edit");
    expect(edge.message).toMatch(/firewall blocked this text.*Edit the title or description and retry\. Nothing was created\./);

    const perm = taskWriteFailure(new TaskForbiddenError("You are not a member of this project.", {}, false), "created");
    expect(perm.kind).toBe("no_write");
    expect(perm.recovery).toBe("read_only");

    const billing = taskWriteFailure(new TaskForbiddenError(BILLING_REFUSAL, {}, false), "created");
    expect(billing.kind).toBe("needs_billing");
    expect(billing.recovery).toBe("edit");
    expect(billing.fields.epicKey).toMatch(/billing/);
  });

  it("keeps BILLING_REFUSAL equal to the server's CLIENT_CHANGE_NEEDS_BILLING (app/storage/clients.py)", () => {
    // If the server's wording drifts, a billing refusal would silently read as "no write access" and lock the page.
    const m = clientsPy.match(/CLIENT_CHANGE_NEEDS_BILLING = \(\s*((?:"[^"]*"\s*)+)\)/);
    expect(m).not.toBeNull();
    const server = [...m![1].matchAll(/"([^"]*)"/g)].map((x) => x[1]).join("");
    expect(BILLING_REFUSAL).toBe(server);
  });

  it("treats a 2xx whose body could not be read as unknown (the write happened), never 'Nothing was created'", () => {
    const f = taskWriteFailure(new ApiError(201, "Non-JSON response", undefined), "created");
    expect(f.kind).toBe("unknown");
    expect(f.recovery).toBe("reconcile");
    expect(f.message).toBe("The Spec Server's answer (HTTP 201) could not be read. The task may have been created.");
  });

  it("says plainly when a 422 names no field the form has", () => {
    const f = taskWriteFailure(new ApiError(422, "x", { errors: { json: { tags: ["?"] } } }), "created");
    expect(f.fields).toEqual({});
    expect(f.message).toBe("The Spec Server refused this request (HTTP 422). Nothing was created.");
  });

  it("never renders the server's message", () => {
    const f = taskWriteFailure(new TaskForbiddenError("<b>secret server text</b>", {}, false), "saved");
    expect(f.message).not.toContain("secret");
    expect(f.message).toMatch(/Nothing was saved\.$/);
  });

  it("maps 412, 409 lease_not_held, 404, 401, 422 and refused input", () => {
    expect(taskWriteFailure(new TaskVersionConflictError("x", {}), "saved").kind).toBe("stale");
    expect(taskWriteFailure(new TaskConflictError("x", {}, "lease_not_held"), "saved").kind).toBe("held");
    expect(taskWriteFailure(new TaskConflictError("x", {}, null), "saved").kind).toBe("conflict");
    const gone = taskWriteFailure(new TaskNotFoundError("x", {}), "created");
    expect(gone.kind).toBe("gone");
    expect(gone.recovery).toBe("reload_epics");
    expect(taskWriteFailure(new ApiError(401, "x", {}), "created").recovery).toBe("sign_in");
    const invalid = taskWriteFailure(
      new ApiError(422, "x", { code: 422, errors: { json: { title: ["Longer than maximum length 512."], tags: ["?"] } } }),
      "created",
    );
    expect(invalid.kind).toBe("invalid");
    expect(invalid.fields).toEqual({ title: "The server refused this value. Change it and try again." });
    expect(taskWriteFailure(new ApiError(0, "refused", {}), "created").kind).toBe("refused");
  });

  it("treats a lost answer and a 5xx as unknown: re-read before sending again", () => {
    expect(taskWriteFailure(new TaskNetworkError(new TypeError("x")), "created").recovery).toBe("reconcile");
    expect(taskWriteFailure(new ApiError(503, "x", {}), "created").recovery).toBe("reconcile");
    expect(taskWriteFailure(new Error("x"), "created").recovery).toBe("reconcile");
  });
});

describe("fieldErrorsOf", () => {
  it("marks the edit mode's Owner from a 422 (with our copy)", () => {
    expect(fieldErrorsOf({ errors: { json: { owner: ["Shorter than minimum length 1."] } } })).toEqual({
      owner: "The server refused this value. Change it and try again.",
    });
  });

  it("ignores bodies without the smorest error shape", () => {
    expect(fieldErrorsOf(undefined)).toEqual({});
    expect(fieldErrorsOf({ errors: "x" })).toEqual({});
    expect(fieldErrorsOf({ errors: { json: { epic_key: ["x"] } } })).toEqual({ epicKey: expect.any(String) });
  });
});

describe("knownComponents", () => {
  it("lists distinct trimmed components, sorted", () => {
    expect(knownComponents([{ component: "UI" }, { component: " BE" }, { component: null }, { component: "UI " }, { component: "" }])).toEqual([
      "BE",
      "UI",
    ]);
  });
});

describe("findCreatedTask", () => {
  const t = (id: string, title: string, epic: string | null, created: string, extra: Partial<Task> = {}) =>
    ({ public_id: id, title, epic_key: epic, created_at: created, description: null, priority: null, component: null, ...extra }) as Task;
  const since = Date.parse("2026-11-21T12:00:00Z");

  it("finds the one task not on the page before, with every sent field equal, created since the form opened", () => {
    const rows = [t("a", "Brief", "WEB", "2026-11-21T11:00:00Z"), t("b", "Brief", "WEB", "2026-11-21T12:01:00Z", { priority: "P1" })];
    expect(findCreatedTask(new Set(["a"]), rows, { title: "Brief", epic_key: "WEB", priority: "P1" }, since)?.public_id).toBe("b");
  });

  it("is null (probably not created) when nothing matches: older, another epic, title or field", () => {
    const rows = [
      t("old", "Brief", "WEB", "2026-11-20T09:00:00Z"),
      t("x", "Brief", "BRAND", "2026-11-21T12:01:00Z"),
      t("y", "Brief 2", "WEB", "2026-11-21T12:01:00Z"),
      t("z", "Brief", "WEB", "2026-11-21T12:01:00Z", { component: "UI" }),
    ];
    expect(findCreatedTask(new Set(), rows, { title: "Brief", epic_key: "WEB" }, since)).toBeNull();
  });

  it("is undefined (can't tell) when two match, or the list may be truncated", () => {
    const two = [t("p", "Brief", null, "2026-11-21T12:01:00Z"), t("q", "Brief", null, "2026-11-21T12:02:00Z")];
    expect(findCreatedTask(new Set(), two, { title: "Brief" }, since)).toBeUndefined();
    expect(findCreatedTask(new Set(), [], { title: "Brief" }, since, true)).toBeUndefined();
  });

  it("can't tell when the title holds a backslash (Postgres LIKE treats it as an escape, so the re-list can miss it)", () => {
    const rows = [t("b", "C:\\path", null, "2026-11-21T12:01:00Z")];
    expect(findCreatedTask(new Set(), [], { title: "C:\\path" }, since)).toBeUndefined();
    expect(findCreatedTask(new Set(), rows, { title: "C:\\path" }, since)?.public_id).toBe("b");
  });

  it("never matches a task this page already created (listed in before)", () => {
    const rows = [t("mine", "Brief", null, "2026-11-21T12:01:00Z")];
    expect(findCreatedTask(new Set(["mine"]), rows, { title: "Brief" }, since)).toBeNull();
  });
});

describe("reconcileQuery", () => {
  it("narrows the re-list to the title, and the epic when there is one", () => {
    expect(reconcileQuery({ title: "Brief", epic_key: "WEB" }, 1000)).toEqual({ q: "Brief", epic: "WEB", limit: 1000 });
    expect(reconcileQuery({ title: "Brief" }, 1000)).toEqual({ q: "Brief", limit: 1000 });
  });
});
