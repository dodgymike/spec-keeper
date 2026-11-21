import { describe, expect, it } from "vitest";

import type { ClientNames } from "./clientCascade";
import { clientWriteFailure, confirmOverrideCopy, inheritLabel, overrideChoices } from "./clientOverride";

const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
const ZED = "dddddddd-0000-4000-8000-000000000004";
const GONE = "cccccccc-0000-4000-8000-000000000003";
const names: ClientNames = {
  status: "ready",
  byId: new Map([
    [ZED, { name: "Zed Co", archived: false }],
    [ACME, { name: "Acme Ltd", archived: false }],
    [BOLT, { name: "Bolt GmbH", archived: true }],
  ]),
};

describe("overrideChoices", () => {
  it("offers inherit first, then live clients by name; archived ones are not new choices", () => {
    expect(overrideChoices("task", null, ACME, names)).toEqual([
      { id: null, label: "Inherit: Acme Ltd" },
      { id: ACME, label: "Acme Ltd" },
      { id: ZED, label: "Zed Co" },
    ]);
  });

  it("keeps the current override even when archived or not attached", () => {
    expect(overrideChoices("epic", BOLT, null, names).map((c) => c.label)).toEqual([
      "Inherit: no client",
      "Bolt GmbH (archived)",
      "Acme Ltd",
      "Zed Co",
    ]);
    expect(overrideChoices("task", GONE, null, names)[1]).toEqual({ id: GONE, label: "Client not attached to this project" });
  });

  it("calls null 'No client' on a project", () => {
    expect(inheritLabel("project", null, names)).toBe("No client");
    expect(overrideChoices("project", null, null, { status: "loading" })).toEqual([{ id: null, label: "No client" }]);
  });
});

describe("confirmOverrideCopy", () => {
  const task = { level: "task" as const, name: "T-3" };
  const epic = { level: "epic" as const, name: "WEB" };
  const project = { level: "project" as const, name: "lookhere" };

  it("names both clients on a change and says logged time moves", () => {
    expect(confirmOverrideCopy(task, ACME, ZED, null, names)).toEqual({
      question: "Change task T-3's client from Acme Ltd to Zed Co?",
      consequence: "Time already logged on this task moves to Zed Co too, in reports and billing.",
    });
  });

  it("says what a set replaces and what a clear inherits", () => {
    expect(confirmOverrideCopy(task, null, ZED, ACME, names).question).toBe("Set task T-3's client to Zed Co? It currently inherits Acme Ltd.");
    const clear = confirmOverrideCopy(epic, ZED, null, ACME, names);
    expect(clear.question).toBe("Clear epic WEB's own client? It will inherit Acme Ltd.");
    expect(clear.consequence).toBe("Every task in epic WEB without its own client moves to Acme Ltd, including time already logged on it.");
  });

  it("names the inherited client as the destination of a clear, or no client", () => {
    expect(confirmOverrideCopy(task, ZED, null, null, names).consequence).toBe(
      "Time already logged on this task loses its client too, in reports and billing.",
    );
  });

  it("does not claim a move when the effective client stays the same", () => {
    expect(confirmOverrideCopy(task, null, ACME, ACME, names).consequence).toBe("Its client stays Acme Ltd, but no longer follows the epic or project.");
    expect(confirmOverrideCopy(epic, ACME, null, ACME, names).consequence).toBe("Its client stays Acme Ltd, and from now on follows the project.");
  });

  it("is exact about which tasks a project change reaches", () => {
    const p = confirmOverrideCopy(project, ACME, null, null, names);
    expect(p.question).toBe("Remove this project's client?");
    expect(p.consequence).toBe(
      "Every task that has no client of its own and is in an epic with no client of its own loses its client, including time already logged on it.",
    );
    expect(confirmOverrideCopy(project, null, ZED, null, names).question).toBe("Set this project's client to Zed Co?");
    expect(confirmOverrideCopy(project, ACME, ZED, null, names).question).toBe("Change this project's client from Acme Ltd to Zed Co?");
  });
});

describe("clientWriteFailure", () => {
  it("maps each kind to copy and a recovery", () => {
    expect(clientWriteFailure("no_billing", "task").recovery).toBe("no_billing");
    expect(clientWriteFailure("stale", "epic")).toEqual({
      message: "This epic changed since you opened it. Reloaded: check its client and try again. Nothing was changed.",
      recovery: "reload",
    });
    expect(clientWriteFailure("not_attached", "task").recovery).toBe("reload_clients");
    expect(clientWriteFailure("unknown", "project")).toEqual({
      message: "The server did not confirm the change. Reloaded to show the saved client.",
      recovery: "reload",
    });
    expect(clientWriteFailure("gone", "project").message).toMatch(/^This project no longer exists/);
    expect(clientWriteFailure("signed_out", "task").recovery).toBe("sign_in");
    for (const k of ["held", "blocked", "invalid"] as const) expect(clientWriteFailure(k, "task").recovery).toBe("none");
  });

  it("never includes server text", () => {
    expect(clientWriteFailure("no_billing", "task").message).not.toMatch(/role manager, or billing: true/);
  });
});
