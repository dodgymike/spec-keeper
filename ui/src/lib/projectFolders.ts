/**
 * Per-user project folders: pure layout operations, validation, reconciliation
 * with the visible project list, and the optimistic save controller.
 *
 * The layout is an ordered list of folders, each holding project slugs. A
 * project in no folder is "Unfiled" (there is no Unfiled folder on the wire).
 * Every operation is a pure function `(layout) -> layout | error`, so the same
 * pending operations can be re-applied on top of a fresher server copy after a
 * 412 (`rebase`) — that is how a concurrent edit in another tab is merged
 * instead of being silently overwritten.
 */
import type { ProjectFolderWire, ProjectFoldersResult } from "../api/types";

// ---- Limits (mirror the server's validation) ------------------------------

export const MAX_FOLDERS = 100;
export const MAX_FOLDER_NAME = 64;

/** Local ids for folders the server has not assigned an id to yet. Never sent. */
const TEMP_PREFIX = "new:";

export interface Folder {
  /** Server id, or a `new:` temp id until the first successful save. */
  id: string;
  /**
   * Stable render key. Equals `id`, except a folder created locally keeps its
   * temp id here after the server assigns a real one, so React does not
   * remount it (and drop focus) when the save lands.
   */
  key: string;
  name: string;
  projects: string[];
}

export interface Layout {
  folders: Folder[];
}

export const EMPTY_LAYOUT: Layout = { folders: [] };

export function isTempId(id: string): boolean {
  return id.startsWith(TEMP_PREFIX);
}

let tempCounter = 0;
export function newTempId(): string {
  tempCounter += 1;
  return `${TEMP_PREFIX}${Date.now().toString(36)}-${tempCounter}`;
}

// ---- Wire conversion ------------------------------------------------------

/** Server document -> layout, ordered by `position`. Tolerates junk entries. */
export function fromWire(folders: ProjectFolderWire[]): Layout {
  const sorted = folders
    .map((f, index) => ({ f, index }))
    .filter(({ f }) => f && typeof f.name === "string")
    .sort(
      (a, b) =>
        (typeof a.f.position === "number" ? a.f.position : a.index) -
          (typeof b.f.position === "number" ? b.f.position : b.index) || a.index - b.index,
    );
  return {
    folders: sorted.map(({ f, index }) => {
      const id = typeof f.id === "string" && f.id ? f.id : `${TEMP_PREFIX}srv-${index}`;
      return {
        id,
        key: id,
        name: f.name,
        projects: Array.isArray(f.projects) ? f.projects.filter((s) => typeof s === "string") : [],
      };
    }),
  };
}

/** Layout -> PUT body. Temp ids are omitted so the server assigns real ones. */
export function toWire(layout: Layout): ProjectFolderWire[] {
  return layout.folders.map((f, position) => {
    const out: ProjectFolderWire = { name: f.name, position, projects: [...f.projects] };
    if (!isTempId(f.id)) out.id = f.id;
    return out;
  });
}

// ---- Validation -----------------------------------------------------------

export function normalizeName(name: string): string {
  return name.trim();
}

/** Why `name` is not acceptable for a folder (excluding `exceptId`), or null. */
export function validateFolderName(layout: Layout, name: string, exceptId?: string): string | null {
  const trimmed = normalizeName(name);
  if (trimmed.length === 0) return "Enter a folder name.";
  if (trimmed.length > MAX_FOLDER_NAME) {
    return `Folder names can be at most ${MAX_FOLDER_NAME} characters.`;
  }
  const lower = trimmed.toLowerCase();
  if (layout.folders.some((f) => f.id !== exceptId && f.name.trim().toLowerCase() === lower)) {
    return `A folder named “${trimmed}” already exists.`;
  }
  return null;
}

/** Whole-layout check, mirroring the server's 422 rules. Null when valid. */
export function validateLayout(layout: Layout): string | null {
  if (layout.folders.length > MAX_FOLDERS) return `Folder limit reached (${MAX_FOLDERS}).`;
  const seenNames = new Set<string>();
  const seenSlugs = new Set<string>();
  for (const folder of layout.folders) {
    const trimmed = normalizeName(folder.name);
    if (trimmed.length === 0 || trimmed.length > MAX_FOLDER_NAME) {
      return `Folder names must be 1–${MAX_FOLDER_NAME} characters.`;
    }
    const lower = trimmed.toLowerCase();
    if (seenNames.has(lower)) return `A folder named “${trimmed}” already exists.`;
    seenNames.add(lower);
    for (const slug of folder.projects) {
      if (seenSlugs.has(slug)) return `Project “${slug}” is in more than one folder.`;
      seenSlugs.add(slug);
    }
  }
  return null;
}

// ---- Operations -----------------------------------------------------------

/** Where a project can be moved: a folder id, or `null` for Unfiled. */
export type Target = string | null;

export type FolderOp =
  | { kind: "create"; id: string; name: string }
  | { kind: "rename"; id: string; name: string }
  | { kind: "delete"; id: string }
  | { kind: "reorder"; id: string; delta: -1 | 1 }
  | { kind: "move"; slug: string; to: Target };

export type OpResult = { ok: true; layout: Layout } | { ok: false; error: string };

function ok(layout: Layout): OpResult {
  return { ok: true, layout };
}
function fail(error: string): OpResult {
  return { ok: false, error };
}

/** The folder id holding `slug`, or null when it is Unfiled. */
export function folderOf(layout: Layout, slug: string): string | null {
  return layout.folders.find((f) => f.projects.includes(slug))?.id ?? null;
}

export function createFolder(layout: Layout, id: string, name: string): OpResult {
  if (layout.folders.length >= MAX_FOLDERS) return fail(`Folder limit reached (${MAX_FOLDERS}).`);
  const error = validateFolderName(layout, name);
  if (error) return fail(error);
  return ok({ folders: [...layout.folders, { id, key: id, name: normalizeName(name), projects: [] }] });
}

export function renameFolder(layout: Layout, id: string, name: string): OpResult {
  if (!layout.folders.some((f) => f.id === id)) return fail("That folder no longer exists.");
  const error = validateFolderName(layout, name, id);
  if (error) return fail(error);
  return ok({
    folders: layout.folders.map((f) => (f.id === id ? { ...f, name: normalizeName(name) } : f)),
  });
}

/** Removes the folder; its projects become Unfiled. Projects are never deleted. */
export function deleteFolder(layout: Layout, id: string): OpResult {
  if (!layout.folders.some((f) => f.id === id)) return fail("That folder no longer exists.");
  return ok({ folders: layout.folders.filter((f) => f.id !== id) });
}

/** Moves a folder one place up (-1) or down (+1). At an end it is a no-op. */
export function reorderFolder(layout: Layout, id: string, delta: -1 | 1): OpResult {
  const index = layout.folders.findIndex((f) => f.id === id);
  if (index < 0) return fail("That folder no longer exists.");
  const target = index + delta;
  if (target < 0 || target >= layout.folders.length) return ok(layout);
  const folders = [...layout.folders];
  [folders[index], folders[target]] = [folders[target], folders[index]];
  return ok({ folders });
}

/** Moves a project into a folder (appended) or to Unfiled (`to = null`). */
export function moveProject(layout: Layout, slug: string, to: Target): OpResult {
  if (to !== null && !layout.folders.some((f) => f.id === to)) {
    return fail("That folder no longer exists.");
  }
  if (folderOf(layout, slug) === to) return ok(layout);
  return ok({
    folders: layout.folders.map((f) => {
      const without = f.projects.filter((s) => s !== slug);
      return f.id === to ? { ...f, projects: [...without, slug] } : { ...f, projects: without };
    }),
  });
}

export function applyOp(layout: Layout, op: FolderOp): OpResult {
  switch (op.kind) {
    case "create":
      return createFolder(layout, op.id, op.name);
    case "rename":
      return renameFolder(layout, op.id, op.name);
    case "delete":
      return deleteFolder(layout, op.id);
    case "reorder":
      return reorderFolder(layout, op.id, op.delta);
    case "move":
      return moveProject(layout, op.slug, op.to);
  }
}

/**
 * Re-apply pending ops on top of a (fresher) base. Fails on the first op that
 * no longer makes sense there — a folder deleted elsewhere, a name now taken —
 * so the caller can reload rather than guess.
 */
export function rebase(base: Layout, ops: FolderOp[]): OpResult {
  let layout = base;
  for (const op of ops) {
    const result = applyOp(layout, op);
    if (!result.ok) return result;
    layout = result.layout;
  }
  const error = validateLayout(layout);
  return error ? fail(error) : ok(layout);
}

/**
 * After a save, folders created under a temp id come back with a server id.
 * Names are unique case-insensitively, so map temp id -> server id by name,
 * then rewrite still-pending ops that reference the temp id.
 */
export function mapTempIds(sent: Layout, saved: Layout): Map<string, string> {
  const byName = new Map(saved.folders.map((f) => [f.name.trim().toLowerCase(), f.id]));
  const mapping = new Map<string, string>();
  for (const f of sent.folders) {
    if (!isTempId(f.id)) continue;
    const real = byName.get(f.name.trim().toLowerCase());
    if (real) mapping.set(f.id, real);
  }
  return mapping;
}

/** Keep each folder's render key across a save (temp id -> server id). */
export function carryKeys(saved: Layout, sent: Layout, mapping: Map<string, string>): Layout {
  const keyById = new Map<string, string>();
  for (const f of sent.folders) keyById.set(mapping.get(f.id) ?? f.id, f.key);
  return {
    folders: saved.folders.map((f) => ({ ...f, key: keyById.get(f.id) ?? f.key })),
  };
}

export function remapOp(op: FolderOp, mapping: Map<string, string>): FolderOp {
  const m = (id: string) => mapping.get(id) ?? id;
  switch (op.kind) {
    case "create":
      return op;
    case "move":
      return op.to === null ? op : { ...op, to: m(op.to) };
    default:
      return { ...op, id: m(op.id) };
  }
}

// ---- Reconciliation with the visible project list -------------------------

export interface FolderView<P> {
  folder: Folder;
  /** Projects in this folder the caller can see, in folder order. */
  projects: P[];
}

export interface ReconciledLayout<P> {
  folders: FolderView<P>[];
  /** Visible projects in no folder, in `/projects` order. Always shown last. */
  unfiled: P[];
}

/**
 * Join the layout to `/projects`. Slugs in a folder but not in the list are
 * ignored for display only — they stay in the layout, so a PUT keeps them.
 */
export function reconcile<P extends { slug: string }>(layout: Layout, projects: P[]): ReconciledLayout<P> {
  const bySlug = new Map(projects.map((p) => [p.slug, p]));
  const filed = new Set<string>();
  const folders = layout.folders.map((folder) => {
    const visible: P[] = [];
    for (const slug of folder.projects) {
      const project = bySlug.get(slug);
      if (project && !filed.has(slug)) {
        visible.push(project);
        filed.add(slug);
      }
    }
    return { folder, projects: visible };
  });
  return { folders, unfiled: projects.filter((p) => !filed.has(p.slug)) };
}

// ---- Save controller ------------------------------------------------------

export interface FolderApi {
  get(): Promise<ProjectFoldersResult>;
  put(folders: ProjectFolderWire[], ifMatch: string): Promise<ProjectFoldersResult>;
}

export type FolderPhase = "loading" | "unavailable" | "ready";

export interface FolderNotice {
  kind: "info" | "error";
  text: string;
}

export interface FolderState {
  phase: FolderPhase;
  /** What the user sees: the server copy with pending ops applied. */
  layout: Layout;
  saving: boolean;
  notice: FolderNotice | null;
  /** Bumped per notice so an identical message is still re-announced. */
  noticeSeq: number;
}

export const RELOADED_MESSAGE =
  "Your folders changed in another tab or session and were reloaded. Your unsaved changes were discarded.";
export const MERGED_MESSAGE = "Your folders changed in another tab or session. Your change was applied on top.";

function errorStatus(error: unknown): number | undefined {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === "number" ? status : undefined;
}

function errorText(error: unknown): string {
  const status = errorStatus(error);
  const message = error instanceof Error ? error.message : "";
  // Every path through here rolls back ALL unsaved ops, so say "changes".
  if (status === 0) return "Folder changes not saved: Spec Server unreachable. Reverted.";
  if (status === 422 && message) return `Folder change rejected: ${message.replace(/\.+$/, "")}. Reverted.`;
  return `Folder changes not saved${message ? ` (${message})` : ""}. Reverted.`;
}

export interface FolderSyncOptions {
  /** Coalescing window: rapid ops within this many ms go out as ONE PUT. */
  debounceMs?: number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

/**
 * Optimistic, coalescing save engine. UI calls `apply(op)`; the op is applied
 * locally at once, queued, and flushed as one PUT after `debounceMs` of quiet.
 * Only one PUT is ever in flight. On 412 it refetches and rebases the pending
 * ops; if they no longer apply it shows the server copy and says so. On any
 * other error it rolls back to the last saved copy and says why.
 */
export class FolderSync {
  private base: Layout = EMPTY_LAYOUT;
  private etag = "";
  private pending: FolderOp[] = [];
  private inFlight = false;
  /** Bumped by every local op and every save, so a GET started earlier is dropped. */
  private generation = 0;
  private timer: unknown = null;
  private disposed = false;
  private listeners = new Set<(s: FolderState) => void>();
  private state: FolderState = { phase: "loading", layout: EMPTY_LAYOUT, saving: false, notice: null, noticeSeq: 0 };
  private readonly debounceMs: number;
  private readonly setTimer: (fn: () => void, ms: number) => unknown;
  private readonly clearTimer: (handle: unknown) => void;

  constructor(private readonly api: FolderApi, options: FolderSyncOptions = {}) {
    this.debounceMs = options.debounceMs ?? 600;
    this.setTimer = options.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = options.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>));
  }

  getState(): FolderState {
    return this.state;
  }

  subscribe(listener: (s: FolderState) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  dispose(): void {
    this.disposed = true;
    if (this.timer !== null) this.clearTimer(this.timer);
    this.timer = null;
    this.listeners.clear();
  }

  private set(patch: Partial<FolderState>): void {
    if (this.disposed) return;
    this.state = { ...this.state, ...patch };
    this.listeners.forEach((l) => l(this.state));
  }

  private notify(kind: FolderNotice["kind"], text: string): Partial<FolderState> {
    return { notice: { kind, text }, noticeSeq: this.state.noticeSeq + 1 };
  }

  clearNotice(): void {
    this.set({ notice: null });
  }

  private view(): Layout {
    const result = rebase(this.base, this.pending);
    return result.ok ? result.layout : this.base;
  }

  /**
   * Load (or reload) from the server. A 404 means the endpoint is not deployed
   * yet: the folder UI hides and the flat list shows, with no error. Skipped
   * while local changes are unsaved, so a refresh never clobbers them.
   */
  async load(): Promise<void> {
    if (this.pending.length > 0 || this.inFlight) return;
    const startedAt = this.generation;
    try {
      const result = await this.api.get();
      // An edit or save happened while this GET was out: its copy is older.
      if (this.generation !== startedAt || this.pending.length > 0 || this.inFlight) return;
      this.base = fromWire(result.folders);
      this.etag = result.etag;
      this.set({ phase: "ready", layout: this.base });
    } catch {
      // 404 (not deployed) and any other failure: degrade to the flat list.
      // The page keeps working; folders are an overlay, not a dependency.
      if (this.state.phase !== "ready") this.set({ phase: "unavailable", layout: EMPTY_LAYOUT });
    }
  }

  /** Apply an op optimistically. Returns the validation error instead when it is refused. */
  apply(op: FolderOp): string | null {
    if (this.state.phase !== "ready") return "Folders unavailable.";
    const result = applyOp(this.state.layout, op);
    if (!result.ok) return result.error;
    const invalid = validateLayout(result.layout);
    if (invalid) return invalid;
    this.pending = [...this.pending, op];
    this.generation += 1;
    this.set({ layout: result.layout, saving: true });
    this.schedule();
    return null;
  }

  private schedule(): void {
    if (this.timer !== null) this.clearTimer(this.timer);
    this.timer = this.setTimer(() => {
      this.timer = null;
      void this.flush();
    }, this.debounceMs);
  }

  /** Send everything pending as one PUT. Public so tests (and unmount) can force it. */
  async flush(): Promise<void> {
    if (this.inFlight || this.pending.length === 0 || this.disposed) return;
    if (this.timer !== null) {
      this.clearTimer(this.timer);
      this.timer = null;
    }
    this.inFlight = true;
    const sentOps = this.pending;
    let notice: Partial<FolderState> = {};
    try {
      let attempt = rebase(this.base, sentOps);
      if (!attempt.ok) throw new Error(attempt.error);
      let sentLayout = attempt.layout;
      let saved: ProjectFoldersResult;
      try {
        saved = await this.api.put(toWire(sentLayout), this.etag);
      } catch (error) {
        if (errorStatus(error) !== 412) throw error;
        // Someone else saved first. Refetch, re-apply our ops on top, retry once.
        const fresh = await this.api.get();
        this.base = fromWire(fresh.folders);
        this.etag = fresh.etag;
        attempt = rebase(this.base, sentOps);
        if (!attempt.ok) {
          // Drop every unsaved op, including any queued during the PUT: they
          // were built on the copy that just lost, and keeping them would only
          // fail again with a second, confusing message.
          this.pending = [];
          this.inFlight = false;
          this.generation += 1;
          this.set({ layout: this.base, saving: false, ...this.notify("info", RELOADED_MESSAGE) });
          return;
        }
        sentLayout = attempt.layout;
        saved = await this.api.put(toWire(sentLayout), this.etag);
        notice = this.notify("info", MERGED_MESSAGE);
      }
      const mapping = mapTempIds(sentLayout, fromWire(saved.folders));
      const savedLayout = carryKeys(fromWire(saved.folders), sentLayout, mapping);
      this.base = savedLayout;
      this.etag = saved.etag;
      this.generation += 1;
      this.pending = this.pending.slice(sentOps.length).map((op) => remapOp(op, mapping));
      this.inFlight = false;
      this.set({ layout: this.view(), saving: this.pending.length > 0, ...notice });
      if (this.pending.length > 0) this.schedule();
    } catch (error) {
      if (errorStatus(error) === 412) {
        // Lost the race twice in a row: show the server copy rather than loop.
        this.pending = [];
        this.inFlight = false;
        this.set({ layout: this.base, saving: false, ...this.notify("info", RELOADED_MESSAGE) });
        return;
      }
      // Roll back everything unsaved to the last saved copy.
      this.pending = [];
      this.inFlight = false;
      this.set({ layout: this.base, saving: false, ...this.notify("error", errorText(error)) });
    }
  }
}
