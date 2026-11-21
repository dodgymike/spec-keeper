/**
 * CLIENT-8: the read-only client cascade. Server `effective_client_id` wins
 * when present; otherwise it is computed from the overrides (change-feed
 * snapshots carry overrides only). The source is the nearest level whose
 * override names the effective client.
 */
import { describe, expect, it } from "vitest";

import { anyClient, clientName, describeClientSource, epicClient, projectClient, taskClient, type ClientNames } from "./clientCascade";

const A = "aaaaaaaa-0000-4000-8000-000000000001";
const B = "bbbbbbbb-0000-4000-8000-000000000002";

describe("projectClient", () => {
  it("is the project's own client, or none", () => {
    expect(projectClient({ client_id: A })).toEqual({ id: A, source: "self" });
    expect(projectClient({ client_id: null })).toEqual({ id: null, source: null });
    expect(projectClient({})).toEqual({ id: null, source: null });
    expect(projectClient(null)).toEqual({ id: null, source: null });
  });
});

describe("epicClient", () => {
  it("is set on the epic when the epic has an override", () => {
    expect(epicClient({ client_id: B, effective_client_id: B }, { client_id: A })).toEqual({ id: B, source: "self" });
  });
  it("is inherited from the project when the epic has none", () => {
    expect(epicClient({ client_id: null, effective_client_id: A }, { client_id: A })).toEqual({ id: A, source: "project" });
  });
  it("trusts the server's effective value, and says only 'inherited' when the project we hold disagrees", () => {
    // DynamoDB: an epic list can lag a project PATCH for a moment.
    expect(epicClient({ client_id: null, effective_client_id: A }, { client_id: B })).toEqual({ id: A, source: "inherited" });
  });
  it("computes from the overrides when the row has no effective value", () => {
    expect(epicClient({ client_id: null }, { client_id: A })).toEqual({ id: A, source: "project" });
    expect(epicClient({ client_id: B }, { client_id: A })).toEqual({ id: B, source: "self" });
    expect(epicClient({}, null)).toEqual({ id: null, source: null });
  });
  it("is none when the server says none", () => {
    expect(epicClient({ client_id: null, effective_client_id: null }, { client_id: null })).toEqual({ id: null, source: null });
  });
});

describe("taskClient", () => {
  it("is set on the task when the task has an override", () => {
    expect(taskClient({ client_id: B, effective_client_id: B }, { client_id: A }, { client_id: A })).toEqual({ id: B, source: "self" });
  });
  it("is inherited from the epic before the project", () => {
    expect(taskClient({ client_id: null, effective_client_id: A }, { client_id: A }, { client_id: A })).toEqual({ id: A, source: "epic" });
    expect(taskClient({ client_id: null, effective_client_id: B }, { client_id: B }, { client_id: A })).toEqual({ id: B, source: "epic" });
  });
  it("is inherited from the project when no epic names it", () => {
    expect(taskClient({ client_id: null, effective_client_id: A }, { client_id: null }, { client_id: A })).toEqual({ id: A, source: "project" });
    expect(taskClient({ client_id: null, effective_client_id: A }, undefined, { client_id: A })).toEqual({ id: A, source: "project" });
  });
  it("is 'inherited' when neither level we hold names the server's client", () => {
    expect(taskClient({ client_id: null, effective_client_id: A }, { client_id: null }, null)).toEqual({ id: A, source: "inherited" });
  });
  it("computes task ?? epic ?? project from a change-feed snapshot (no effective value)", () => {
    expect(taskClient({ client_id: null }, { client_id: B }, { client_id: A })).toEqual({ id: B, source: "epic" });
    expect(taskClient({ client_id: null }, { client_id: null }, { client_id: A })).toEqual({ id: A, source: "project" });
    expect(taskClient({ client_id: A }, { client_id: B }, { client_id: B })).toEqual({ id: A, source: "self" });
    expect(taskClient({}, undefined, undefined)).toEqual({ id: null, source: null });
  });
  it("is none when the server says none, whatever the overrides we hold", () => {
    expect(taskClient({ client_id: null, effective_client_id: null }, { client_id: A }, { client_id: A })).toEqual({ id: null, source: null });
  });
});

describe("clientName", () => {
  const ready: ClientNames = {
    status: "ready",
    byId: new Map([
      [A, { name: "Acme Ltd", archived: false }],
      [B, { name: "Bolt GmbH", archived: true }],
    ]),
  };
  it("names an attached client, and marks an archived one", () => {
    expect(clientName(A, ready)).toBe("Acme Ltd");
    expect(clientName(B, ready)).toBe("Bolt GmbH (archived)");
  });
  it("never shows the raw id", () => {
    const other = "cccccccc-0000-4000-8000-000000000003";
    for (const names of [ready, { status: "error" } as const, { status: "idle" } as const, undefined]) {
      expect(clientName(other, names)).not.toContain(other);
    }
    expect(clientName(other, ready)).toBe("Unknown client");
    expect(clientName(A, { status: "error" })).toBe("Client name unavailable");
    expect(clientName(A, { status: "loading" })).toBe("Loading client…");
  });
  it("does not resolve prototype keys", () => {
    expect(clientName("constructor", ready)).toBe("Unknown client");
  });
});

describe("describeClientSource", () => {
  it("says whether the client is set here or inherited, and from where", () => {
    expect(describeClientSource("self", "task")).toBe("Set on this task");
    expect(describeClientSource("self", "epic")).toBe("Set on this epic");
    expect(describeClientSource("epic", "task", "BRAND")).toBe("Inherited from epic BRAND");
    expect(describeClientSource("epic", "task", null)).toBe("Inherited from the epic");
    expect(describeClientSource("project", "task")).toBe("Inherited from the project");
    expect(describeClientSource("inherited", "task")).toBe("Inherited");
  });
});

describe("anyClient", () => {
  it("is false for a project where nothing names a client", () => {
    expect(anyClient({ client_id: null }, [{ client_id: null, effective_client_id: null }], [{}])).toBe(false);
  });
  it("is true when any level names one", () => {
    expect(anyClient({ client_id: A }, [], [])).toBe(true);
    expect(anyClient(null, [{ effective_client_id: A }], [])).toBe(true);
    expect(anyClient(null, [], [{ client_id: A }])).toBe(true);
  });
});
