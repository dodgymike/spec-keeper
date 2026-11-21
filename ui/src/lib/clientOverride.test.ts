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
      { id: null, label: "Inherit (Acme Ltd)" },
      { id: ACME, label: "Acme Ltd" },
      { id: ZED, label: "Zed Co" },
    ]);
  });

  it("keeps the current override even when archived or not attached", () => {
    expect(overrideChoices("epic", BOLT, null, names).map((c) => c.label)).toEqual([
      "Inherit (no client)",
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
  it("names both clients on a change", () => {
    const c = confirmOverrideCopy({ level: "task", name: "T-3" }, ACME, ZED, null, names);
    expect(c.question).toBe("Change the client set on task T-3 from Acme Ltd to Zed Co?");
    expect(c.consequence).toMatch(/this task's work, and its time/);
  });

  it("says what a set replaces and what a clear inherits", () => {
    expect(confirmOverrideCopy({ level: "task", name: "T-3" }, null, ZED, ACME, names).question).toBe(
      "Set task T-3 to Zed Co? It inherits Acme Ltd now.",
    );
    expect(confirmOverrideCopy({ level: "epic", name: "WEB" }, ZED, null, ACME, names).question).toBe(
      "Clear the client set on epic WEB? It will inherit Acme Ltd.",
    );
  });

  it("warns that a project or epic change reaches its inheriting tasks", () => {
    const p = confirmOverrideCopy({ level: "project", name: "lookhere" }, ACME, null, null, names);
    expect(p.question).toBe("Remove this project's client?");
    expect(p.consequence).toBe("Every task in this project that does not set its own client changes with it.");
    expect(confirmOverrideCopy({ level: "epic", name: "WEB" }, null, ACME, null, names).consequence).toMatch(/^Every task in epic WEB/);
  });
});

describe("clientWriteFailure", () => {
  it("maps each kind to copy and a recovery", () => {
    expect(clientWriteFailure("no_billing", "task").recovery).toBe("no_billing");
    expect(clientWriteFailure("stale", "epic")).toEqual({
      message: "Someone changed this epic since you opened it. It has been reloaded: check its client and try again.",
      recovery: "reload",
    });
    expect(clientWriteFailure("not_attached", "task").recovery).toBe("reload_clients");
    expect(clientWriteFailure("unknown", "project").recovery).toBe("reload");
    expect(clientWriteFailure("gone", "project").message).toMatch(/^This project no longer exists/);
    expect(clientWriteFailure("signed_out", "task").recovery).toBe("sign_in");
    for (const k of ["held", "blocked", "invalid"] as const) expect(clientWriteFailure(k, "task").recovery).toBe("none");
  });

  it("never includes server text", () => {
    expect(clientWriteFailure("no_billing", "task").message).not.toMatch(/role manager, or billing: true/);
  });
});
