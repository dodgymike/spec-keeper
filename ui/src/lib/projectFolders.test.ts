import { describe, expect, it, vi } from "vitest";

import type { ProjectFolderWire, ProjectFoldersResult } from "../api/types";
import { ApiError } from "../api/client";
import {
  FolderSync,
  MAX_FOLDERS,
  MAX_FOLDER_NAME,
  MERGED_MESSAGE,
  RELOADED_MESSAGE,
  applyOp,
  createFolder,
  deleteFolder,
  fromWire,
  moveProject,
  rebase,
  reconcile,
  renameFolder,
  reorderFolder,
  toWire,
  validateFolderName,
  validateLayout,
  type FolderApi,
  type Layout,
} from "./projectFolders";

function layout(...folders: [string, string, string[]][]): Layout {
  return { folders: folders.map(([id, name, projects]) => ({ id, key: id, name, projects })) };
}

function unwrap(r: ReturnType<typeof applyOp>): Layout {
  if (!r.ok) throw new Error(`expected ok, got ${r.error}`);
  return r.layout;
}

const base = layout(["a", "Work", ["p1", "p2"]], ["b", "Home", ["p3"]]);

describe("moveProject", () => {
  it("moves a project from one folder to another (appended)", () => {
    const next = unwrap(moveProject(base, "p1", "b"));
    expect(next.folders[0].projects).toEqual(["p2"]);
    expect(next.folders[1].projects).toEqual(["p3", "p1"]);
  });

  it("unfiles a project with to = null", () => {
    const next = unwrap(moveProject(base, "p3", null));
    expect(next.folders[1].projects).toEqual([]);
  });

  it("files an unfiled project", () => {
    expect(unwrap(moveProject(base, "p9", "a")).folders[0].projects).toEqual(["p1", "p2", "p9"]);
  });

  it("is a no-op when already there, and fails for a missing folder", () => {
    expect(unwrap(moveProject(base, "p1", "a"))).toBe(base);
    expect(moveProject(base, "p1", "gone").ok).toBe(false);
  });

  it("never leaves a project in two folders", () => {
    const next = unwrap(moveProject(base, "p1", "b"));
    expect(validateLayout(next)).toBeNull();
  });
});

describe("folder operations", () => {
  it("creates a trimmed folder at the end", () => {
    const next = unwrap(createFolder(base, "c", "  Later  "));
    expect(next.folders.map((f) => f.name)).toEqual(["Work", "Home", "Later"]);
    expect(next.folders[2]).toMatchObject({ id: "c", key: "c", projects: [] });
  });

  it("delete unfiles the folder's projects and never deletes a project", () => {
    const next = unwrap(deleteFolder(base, "a"));
    expect(next.folders.map((f) => f.id)).toEqual(["b"]);
    const view = reconcile(next, [{ slug: "p1" }, { slug: "p2" }, { slug: "p3" }]);
    expect(view.unfiled.map((p) => p.slug)).toEqual(["p1", "p2"]);
  });

  it("renames, rejecting a case-insensitive duplicate but allowing a case change of itself", () => {
    expect(unwrap(renameFolder(base, "a", "Office")).folders[0].name).toBe("Office");
    expect(renameFolder(base, "a", " home ").ok).toBe(false);
    expect(unwrap(renameFolder(base, "a", "WORK")).folders[0].name).toBe("WORK");
  });

  it("reorders up/down and is a no-op at the ends", () => {
    expect(unwrap(reorderFolder(base, "b", -1)).folders.map((f) => f.id)).toEqual(["b", "a"]);
    expect(unwrap(reorderFolder(base, "a", 1)).folders.map((f) => f.id)).toEqual(["b", "a"]);
    expect(unwrap(reorderFolder(base, "a", -1))).toBe(base);
    expect(unwrap(reorderFolder(base, "b", 1))).toBe(base);
  });
});

describe("validation limits", () => {
  it("names are 1-64 chars after trimming", () => {
    expect(validateFolderName(base, "   ")).not.toBeNull();
    expect(validateFolderName(base, "x".repeat(MAX_FOLDER_NAME))).toBeNull();
    expect(validateFolderName(base, `  ${"x".repeat(MAX_FOLDER_NAME)}  `)).toBeNull();
    expect(validateFolderName(base, "x".repeat(MAX_FOLDER_NAME + 1))).not.toBeNull();
  });

  it("names are unique case-insensitively", () => {
    expect(validateFolderName(base, "wORK")).toMatch(/already exists/);
    expect(createFolder(base, "c", "HOME").ok).toBe(false);
  });

  it("allows at most 100 folders", () => {
    let l: Layout = { folders: [] };
    for (let i = 0; i < MAX_FOLDERS; i += 1) l = unwrap(createFolder(l, `f${i}`, `F${i}`));
    expect(validateLayout(l)).toBeNull();
    expect(createFolder(l, "over", "Over").ok).toBe(false);
  });

  it("rejects a project in two folders", () => {
    expect(validateLayout(layout(["a", "A", ["p"]], ["b", "B", ["p"]]))).toMatch(/more than one/);
  });
});

describe("wire conversion", () => {
  it("orders by position and round-trips with positions = index", () => {
    const wire: ProjectFolderWire[] = [
      { id: "b", name: "Home", position: 1, projects: ["p3"] },
      { id: "a", name: "Work", position: 0, projects: ["p1"] },
    ];
    const l = fromWire(wire);
    expect(l.folders.map((f) => f.id)).toEqual(["a", "b"]);
    expect(toWire(l)).toEqual([
      { id: "a", name: "Work", position: 0, projects: ["p1"] },
      { id: "b", name: "Home", position: 1, projects: ["p3"] },
    ]);
  });

  it("omits temp ids so the server assigns them", () => {
    const l = unwrap(createFolder(base, "new:x-1", "Later"));
    expect(toWire(l)[2]).toEqual({ name: "Later", position: 2, projects: [] });
  });
});

describe("reconcile", () => {
  const projects = [{ slug: "p1" }, { slug: "p2" }, { slug: "p3" }, { slug: "p4" }];

  it("puts projects in no folder into Unfiled, in /projects order", () => {
    const view = reconcile(base, projects);
    expect(view.folders.map((f) => f.projects.map((p) => p.slug))).toEqual([["p1", "p2"], ["p3"]]);
    expect(view.unfiled.map((p) => p.slug)).toEqual(["p4"]);
  });

  it("ignores unknown slugs for display but keeps them for the PUT", () => {
    const l = layout(["a", "Work", ["gone", "p1"]]);
    const view = reconcile(l, projects);
    expect(view.folders[0].projects.map((p) => p.slug)).toEqual(["p1"]);
    const moved = unwrap(moveProject(l, "p2", "a"));
    expect(toWire(moved)[0].projects).toEqual(["gone", "p1", "p2"]);
  });
});

describe("rebase (412 merge)", () => {
  it("re-applies pending ops on a fresher base", () => {
    const fresh = layout(["a", "Work", ["p1", "p2"]], ["b", "Home", ["p3"]], ["c", "Other", []]);
    const r = rebase(fresh, [{ kind: "move", slug: "p1", to: "b" }]);
    expect(unwrap(r).folders.map((f) => f.projects)).toEqual([["p2"], ["p3", "p1"], []]);
  });

  it("fails when the target folder was deleted elsewhere", () => {
    const fresh = layout(["a", "Work", ["p1", "p2"]]);
    expect(rebase(fresh, [{ kind: "move", slug: "p1", to: "b" }]).ok).toBe(false);
  });

  it("fails when a created name is now taken", () => {
    const fresh = layout(["a", "Work", []], ["z", "later", []]);
    expect(rebase(fresh, [{ kind: "create", id: "new:1", name: "Later" }]).ok).toBe(false);
  });
});

// ---- FolderSync ------------------------------------------------------------

function result(folders: ProjectFolderWire[], version: number): ProjectFoldersResult {
  return { folders, version, etag: `"v${version}"` };
}

const W1: ProjectFolderWire[] = [{ id: "a", name: "Work", position: 0, projects: ["p1"] }];

function harness(api: { get: ReturnType<typeof vi.fn>; put: ReturnType<typeof vi.fn> }) {
  const timers: (() => void)[] = [];
  const sync = new FolderSync(api as unknown as FolderApi, {
    setTimer: (fn) => {
      timers.push(fn);
      return timers.length;
    },
    clearTimer: () => {},
  });
  return { sync, timers };
}

describe("FolderSync", () => {
  it("treats a 404 as 'not deployed': unavailable, no notice", async () => {
    const api = { get: vi.fn().mockRejectedValue(new ApiError(404, "Not Found", undefined)), put: vi.fn() };
    const { sync } = harness(api);
    await sync.load();
    expect(sync.getState().phase).toBe("unavailable");
    expect(sync.getState().notice).toBeNull();
    expect(sync.apply({ kind: "create", id: "new:1", name: "X" })).not.toBeNull();
  });

  it("applies optimistically and coalesces rapid ops into ONE PUT with If-Match", async () => {
    const api = {
      get: vi.fn().mockResolvedValue(result(W1, 3)),
      put: vi.fn().mockImplementation(async (folders: ProjectFolderWire[]) => result(folders.map((f) => ({ ...f, id: f.id ?? "srv-1" })), 4)),
    };
    const { sync } = harness(api);
    await sync.load();
    expect(sync.apply({ kind: "create", id: "new:1", name: "Home" })).toBeNull();
    expect(sync.apply({ kind: "move", slug: "p1", to: "new:1" })).toBeNull();
    expect(sync.getState().layout.folders[1].projects).toEqual(["p1"]); // optimistic
    expect(sync.getState().saving).toBe(true);
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(1);
    const [body, ifMatch] = api.put.mock.calls[0];
    expect(ifMatch).toBe('"v3"');
    expect(body).toEqual([
      { id: "a", name: "Work", position: 0, projects: [] },
      { name: "Home", position: 1, projects: ["p1"] },
    ]);
    const s = sync.getState();
    expect(s.saving).toBe(false);
    expect(s.layout.folders[1]).toMatchObject({ id: "srv-1", key: "new:1" }); // stable key
  });

  it("uses the new ETag for the next save and remaps temp ids in later ops", async () => {
    let v = 1;
    const api = {
      get: vi.fn().mockResolvedValue(result([], 1)),
      put: vi.fn().mockImplementation(async (folders: ProjectFolderWire[]) => {
        v += 1;
        return result(folders.map((f) => ({ ...f, id: f.id ?? `srv-${f.name}` })), v);
      }),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "create", id: "new:1", name: "A" });
    const first = sync.flush();
    sync.apply({ kind: "move", slug: "p1", to: "new:1" }); // queued while in flight
    await first;
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(2);
    expect(api.put.mock.calls[1][1]).toBe('"v2"');
    expect(api.put.mock.calls[1][0]).toEqual([{ id: "srv-A", name: "A", position: 0, projects: ["p1"] }]);
  });

  it("on 412 refetches and re-applies the pending change on top", async () => {
    const theirs: ProjectFolderWire[] = [...W1, { id: "b", name: "Home", position: 1, projects: [] }];
    const api = {
      get: vi.fn().mockResolvedValueOnce(result(W1, 1)).mockResolvedValueOnce(result(theirs, 2)),
      put: vi
        .fn()
        .mockRejectedValueOnce(new ApiError(412, "Precondition Failed", {}))
        .mockImplementation(async (folders: ProjectFolderWire[]) => result(folders, 3)),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "move", slug: "p2", to: "a" });
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(2);
    expect(api.put.mock.calls[1][1]).toBe('"v2"');
    expect(api.put.mock.calls[1][0]).toEqual([
      { id: "a", name: "Work", position: 0, projects: ["p1", "p2"] },
      { id: "b", name: "Home", position: 1, projects: [] },
    ]);
    expect(sync.getState().notice).toEqual({ kind: "info", text: MERGED_MESSAGE });
  });

  it("on 412 where the change no longer applies, reloads and says so (never clobbers)", async () => {
    const api = {
      get: vi.fn().mockResolvedValueOnce(result(W1, 1)).mockResolvedValueOnce(result([], 2)),
      put: vi.fn().mockRejectedValueOnce(new ApiError(412, "Precondition Failed", {})),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(1); // no blind overwrite of the newer copy
    const s = sync.getState();
    expect(s.layout.folders).toEqual([]);
    expect(s.notice).toEqual({ kind: "info", text: RELOADED_MESSAGE });
  });

  it("stops after a second 412: exactly 2 PUTs, reloaded notice, nothing pending", async () => {
    const api = {
      get: vi.fn().mockResolvedValueOnce(result(W1, 1)).mockResolvedValueOnce(result(W1, 2)),
      put: vi.fn().mockRejectedValue(new ApiError(412, "Precondition Failed", {})),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(2);
    expect(sync.getState()).toMatchObject({ saving: false, notice: { text: RELOADED_MESSAGE } });
    expect(sync.getState().layout.folders[0].name).toBe("Work");
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(2); // nothing left to send
  });

  it("recovers when the refetch inside the 412 branch fails (never wedged in flight)", async () => {
    const api = {
      get: vi
        .fn()
        .mockResolvedValueOnce(result(W1, 1))
        .mockRejectedValueOnce(new ApiError(0, "Network error", undefined)),
      put: vi
        .fn()
        .mockRejectedValueOnce(new ApiError(412, "Precondition Failed", {}))
        .mockImplementation(async (folders: ProjectFolderWire[]) => result(folders, 5)),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    await sync.flush();
    expect(sync.getState().notice?.kind).toBe("error");
    expect(sync.getState().layout.folders[0].name).toBe("Work");
    sync.apply({ kind: "rename", id: "a", name: "Again" });
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(2);
    expect(sync.getState().layout.folders[0].name).toBe("Again");
  });

  it("rebases an op queued during a PUT that then hits 412", async () => {
    const theirs: ProjectFolderWire[] = [...W1, { id: "b", name: "Home", position: 1, projects: [] }];
    let release!: () => void;
    const api = {
      get: vi.fn().mockResolvedValueOnce(result(W1, 1)).mockResolvedValueOnce(result(theirs, 2)),
      put: vi
        .fn()
        .mockImplementationOnce(
          () =>
            new Promise((_, reject) => {
              release = () => reject(new ApiError(412, "Precondition Failed", {}));
            }),
        )
        .mockImplementation(async (folders: ProjectFolderWire[]) => result(folders, 3)),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "move", slug: "p2", to: "a" });
    const first = sync.flush();
    sync.apply({ kind: "move", slug: "p3", to: "a" }); // queued while in flight
    release();
    await first;
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(3);
    expect(api.put.mock.calls[2][0][0].projects).toEqual(["p1", "p2", "p3"]);
    expect(api.put.mock.calls[2][0][1]).toMatchObject({ id: "b", name: "Home" });
  });

  it("sends an op queued during the 412 retry PUT in a third PUT on its own", async () => {
    const theirs: ProjectFolderWire[] = [...W1, { id: "b", name: "Home", position: 1, projects: [] }];
    let releaseRetry!: () => void;
    const api = {
      get: vi.fn().mockResolvedValueOnce(result(W1, 1)).mockResolvedValueOnce(result(theirs, 2)),
      put: vi
        .fn()
        .mockRejectedValueOnce(new ApiError(412, "Precondition Failed", {}))
        .mockImplementationOnce(
          (folders: ProjectFolderWire[]) =>
            new Promise((resolve) => {
              releaseRetry = () => resolve(result(folders, 3));
            }),
        )
        .mockImplementation(async (folders: ProjectFolderWire[]) => result(folders, 4)),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "move", slug: "p2", to: "a" });
    const first = sync.flush();
    await vi.waitFor(() => expect(api.put).toHaveBeenCalledTimes(2)); // retry PUT pending
    // Valid in the view the user sees (built on the pre-412 copy).
    expect(sync.apply({ kind: "rename", id: "a", name: "Office" })).toBeNull();
    releaseRetry();
    await first;
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(3);
    expect(api.put.mock.calls[2][1]).toBe('"v3"');
    expect(api.put.mock.calls[2][0]).toEqual([
      { id: "a", name: "Office", position: 0, projects: ["p1", "p2"] },
      { id: "b", name: "Home", position: 1, projects: [] },
    ]);
  });

  it("drops queued ops too when a 412 rebase fails (one message, not two)", async () => {
    let release!: () => void;
    const api = {
      get: vi.fn().mockResolvedValueOnce(result(W1, 1)).mockResolvedValueOnce(result([], 2)),
      put: vi.fn().mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            release = () => reject(new ApiError(412, "Precondition Failed", {}));
          }),
      ),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    const first = sync.flush();
    sync.apply({ kind: "move", slug: "p9", to: "a" });
    release();
    await first;
    await sync.flush();
    expect(api.put).toHaveBeenCalledTimes(1);
    expect(sync.getState().notice).toEqual({ kind: "info", text: RELOADED_MESSAGE });
  });

  it("drops a GET that started before an edit and save completed", async () => {
    let resolveGet!: (r: ProjectFoldersResult) => void;
    const api = {
      get: vi
        .fn()
        .mockResolvedValueOnce(result(W1, 1))
        .mockImplementationOnce(() => new Promise((r) => (resolveGet = r))),
      put: vi.fn().mockImplementation(async (folders: ProjectFolderWire[]) => result(folders, 2)),
    };
    const { sync } = harness(api);
    await sync.load();
    const reload = sync.load(); // starts before the edit
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    await sync.flush();
    resolveGet(result(W1, 1)); // stale copy arrives late
    await reload;
    expect(sync.getState().layout.folders[0].name).toBe("Office");
  });

  it("on another error rolls back and shows a readable message", async () => {
    const api = {
      get: vi.fn().mockResolvedValue(result(W1, 1)),
      put: vi.fn().mockRejectedValue(new ApiError(422, "name too long", {})),
    };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    await sync.flush();
    const s = sync.getState();
    expect(s.layout.folders[0].name).toBe("Work");
    expect(s.notice?.kind).toBe("error");
    expect(s.notice?.text).toContain("name too long");
    expect(s.saving).toBe(false);
  });

  it("refuses an invalid op without queuing a PUT", async () => {
    const api = { get: vi.fn().mockResolvedValue(result(W1, 1)), put: vi.fn() };
    const { sync, timers } = harness(api);
    await sync.load();
    expect(sync.apply({ kind: "create", id: "new:1", name: "work" })).toMatch(/already exists/);
    expect(timers).toHaveLength(0);
  });

  it("does not let a reload clobber unsaved changes", async () => {
    const api = { get: vi.fn().mockResolvedValue(result(W1, 1)), put: vi.fn() };
    const { sync } = harness(api);
    await sync.load();
    sync.apply({ kind: "rename", id: "a", name: "Office" });
    await sync.load();
    expect(api.get).toHaveBeenCalledTimes(1);
    expect(sync.getState().layout.folders[0].name).toBe("Office");
  });
});
