/**
 * Render tests for the Boards page pieces (BOARDUI-7). SSR-only
 * (renderToStaticMarkup in vitest's node env, no jsdom), like the other page
 * tests: they assert structure, a11y attributes, copy and CSP-cleanliness.
 * The write orchestration is covered in `lib/boardRun.test.ts`.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Epic, Project, Task } from "../api/types";
import { StatusBoard } from "../components/StatusBoard";
import type { ClientNames } from "../lib/clientCascade";
import {
  BoardClientSettings,
  BoardsPage,
  BoardFilters,
  BoardsProjectList,
  clientFilterOptions,
  sameBoard,
  CardActions,
  ConfirmMoveDialog,
  columnLabel,
  filterBoardTasks,
  formatBoardTime,
  moveTargets,
  normalizeBoardQuery,
} from "./BoardsPage";

// BOARDUI-15: mocks for the page-level SSR tests at the bottom (they leave the pure tests above untouched).
const mocks = vi.hoisted(() => ({
  sprintList: { sprints: null as unknown, failed: false },
  listTasks: vi.fn(() => new Promise(() => {})),
}));
vi.mock("../hooks/useSprints", () => ({
  useSprintList: () => ({ ...mocks.sprintList, replace: () => {}, add: () => {}, reloadList: () => {} }),
  useSprints: () => ({ choices: { status: "loading" }, reloadSprints: () => {} }),
}));
vi.mock("../auth/AuthContext", () => ({ useAuth: () => ({ status: "disabled", user: null }) }));
vi.mock("../api/client", async (orig) => ({
  ...(await orig<typeof import("../api/client")>()),
  listTasks: mocks.listTasks,
  getProject: () => new Promise(() => {}),
  listEpics: () => new Promise(() => {}),
}));

const NOW = Date.parse("2026-11-19T12:00:00Z");

function task(n: number, over: Partial<Task> = {}): Task {
  return {
    public_id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`, display_id: `T-${n}`, key: `K-${n}`,
    epic_key: "EPIC", title: `Task ${n}`, description: null, status: "todo", priority: null, component: null,
    proof_cmd: null, status_note: null, section: "to_do", owner: null, lease_expires_at: null, position: n, version: 1,
    tags: [], commits: [], notes: [], created_at: "2026-11-01T00:00:00Z", updated_at: "2026-11-01T00:00:00Z",
    completed_at: null, ...over,
  };
}

describe("moveTargets", () => {
  it("offers every open column except the card's own, never Closed", () => {
    expect(moveTargets("todo")).toEqual(["in_progress", "blocked", "deferred", "done"]);
    expect(moveTargets("done")).toEqual(["todo", "in_progress", "blocked", "deferred"]);
    for (const s of ["todo", "in_progress", "blocked", "deferred", "done"]) {
      expect(moveTargets(s)).not.toContain(s);
      expect(moveTargets(s)).not.toContain("closed");
    }
  });

  it("offers nothing for superseded or unknown statuses, and no Done for cancelled", () => {
    expect(moveTargets("superseded")).toEqual([]);
    expect(moveTargets("from_the_future")).toEqual([]);
    expect(moveTargets("cancelled")).toEqual(["todo", "in_progress", "blocked", "deferred"]);
  });
});

describe("filterBoardTasks", () => {
  const tasks = [
    task(1, { title: "Draw the logo" }),
    task(2, { title: "Pick fonts", epic_key: null }),
    task(3, { title: "Logo variants", key: null, display_id: "XY-9" }),
  ];

  it("filters by epic, no-epic and search, case-insensitively", () => {
    expect(filterBoardTasks(tasks, null, "").map((t) => t.display_id)).toEqual(["T-1", "T-2", "XY-9"]);
    expect(filterBoardTasks(tasks, "__none__", "").map((t) => t.display_id)).toEqual(["T-2"]);
    expect(filterBoardTasks(tasks, null, "  LOGO ").map((t) => t.display_id)).toEqual(["T-1", "XY-9"]);
    expect(filterBoardTasks(tasks, null, "xy-9").map((t) => t.display_id)).toEqual(["XY-9"]);
    expect(filterBoardTasks(tasks, "EPIC", "fonts")).toEqual([]);
  });

  it("caps a crafted ?q=", () => {
    expect(normalizeBoardQuery("a".repeat(500))).toHaveLength(200);
    expect(normalizeBoardQuery(null)).toBe("");
  });
});

describe("formatBoardTime", () => {
  it("never throws on a bad date", () => {
    expect(formatBoardTime("not a date")).toBe("an unknown time");
    expect(formatBoardTime("")).toBe("an unknown time");
    expect(formatBoardTime("2026-11-19T12:00:00Z")).not.toBe("an unknown time");
  });
});

describe("columnLabel", () => {
  it("uses the board's plain-language labels", () => {
    expect(columnLabel("todo")).toBe("Created");
    expect(columnLabel("in_progress")).toBe("In progress");
  });
});

describe("CardActions (the Move to… disclosure)", () => {
  const base = { labelId: "k1", targets: ["in_progress", "done"] as const, busy: false, onToggle: vi.fn(), onPick: vi.fn() };

  it("is a collapsed disclosure named with the card's key", () => {
    const html = renderToStaticMarkup(<CardActions {...base} open={false} />);
    const id = /<button type="button" id="([^"]+)" class="board-card__move"/.exec(html)?.[1];
    expect(id).toBeTruthy();
    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain(`aria-labelledby="${id} k1"`);
    expect(html).toContain("Move to…");
    expect(html).not.toContain("board-card__targets");
    expect(html).toContain('<span class="board-card__grip" aria-hidden="true">');
  });

  it("lists only the offered columns when open", () => {
    const html = renderToStaticMarkup(<CardActions {...base} open />);
    expect(html).toContain('aria-expanded="true"');
    expect(html).toContain(">In progress</button>");
    expect(html).toContain(">Done</button>");
    expect(html).not.toContain(">Created</button>");
    expect(html).not.toContain(">Closed</button>");
    const controls = /aria-controls="([^"]+)"/.exec(html)?.[1];
    expect(html).toContain(`<ul class="board-card__targets" id="${controls}"`);
  });

  it("disables the handle and hides the list while a move runs", () => {
    const html = renderToStaticMarkup(<CardActions {...base} open busy />);
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>Moving…<\/button>/);
    expect(html).not.toContain("board-card__targets");
  });

  it("renders nothing for a card with no moves", () => {
    expect(renderToStaticMarkup(<CardActions {...base} targets={[]} open={false} />)).toBe("");
  });
});

describe("the board for readers and writers", () => {
  const tasks = [task(1), task(2, { status: "in_progress", owner: "agent-x" }), task(3, { status: "superseded" })];

  function board(canWrite: boolean) {
    return renderToStaticMarkup(
      <StatusBoard
        heading="Tasks"
        tasks={tasks}
        now={NOW}
        showClosed
        onShowClosedChange={vi.fn()}
        onOpenTask={vi.fn()}
        cardExtras={(t) => {
          const targets = canWrite ? moveTargets(t.status) : [];
          return {
            draggable: targets.length > 0,
            className: "board-card",
            actions: (labelId) => (
              <CardActions labelId={labelId} targets={targets} busy={false} open={false} onToggle={vi.fn()} onPick={vi.fn()} />
            ),
          };
        }}
      />,
    );
  }

  it("a writer gets drag handles and Move to… on movable cards only", () => {
    const html = board(true);
    expect(html.split('draggable="true"').length - 1).toBe(2);
    expect(html.split("Move to…").length - 1).toBe(2);
  });

  it("a reader gets no handles and no Move to…", () => {
    const html = board(false);
    expect(html).not.toContain("draggable");
    expect(html).not.toContain("Move to…");
    expect(html).not.toContain("board-card__grip");
  });

  it("is CSP-clean: no inline style anywhere", () => {
    expect(board(true)).not.toContain("style=");
  });
});

describe("ConfirmMoveDialog", () => {
  const resolve = vi.fn();

  it("take-over: labelled modal copy, holder framed as text, Cancel first", () => {
    const html = renderToStaticMarkup(
      <ConfirmMoveDialog
        confirm={{ kind: "take_over", holder: "agent-x", leaseExpiresAt: "2026-11-19T13:00:00Z", leaseLive: true }}
        toLabel="Blocked"
        taskTitle="Draw the logo"
        now={NOW}
        onResolve={resolve}
      />,
    );
    const labelled = /<dialog class="board-confirm" aria-labelledby="([^"]+)" aria-describedby="([^"]+)"/.exec(html);
    expect(labelled).toBeTruthy();
    expect(html).toContain(`id="${labelled![1]}">Take over this task?</h2>`);
    // The task title is part of the description, so it is read when the dialog opens.
    const [taskId, bodyId] = labelled![2].split(" ");
    expect(html).toContain(`id="${taskId}">Draw the logo</p>`);
    expect(html).toContain(`id="${bodyId}">agent-x is working on this task`);
    expect(html).toContain("Draw the logo");
    expect(html).toContain('<dt class="board-confirm__holder-label">Agent</dt><dd class="board-confirm__holder-name">agent-x</dd>');
    expect(html.indexOf(">Cancel<")).toBeLessThan(html.indexOf(">Take over and move<"));
  });

  it("re-checks the lease at render time: an expired lease says so", () => {
    const html = renderToStaticMarkup(
      <ConfirmMoveDialog
        confirm={{ kind: "take_over", holder: "agent-x", leaseExpiresAt: "2026-11-19T11:00:00Z", leaseLive: true }}
        toLabel="Done"
        taskTitle="T"
        now={NOW}
        onResolve={resolve}
      />,
    );
    expect(html).toContain("Move this task?");
    expect(html).toContain("lease ended at");
  });

  it("escapes and cleans a hostile holder; a bad lease date does not throw", () => {
    const html = renderToStaticMarkup(
      <ConfirmMoveDialog
        confirm={{ kind: "take_over", holder: "<img src=x onerror=alert(1)>‮", leaseExpiresAt: "garbage", leaseLive: true }}
        toLabel="Done"
        taskTitle="<b>t</b>"
        now={NOW}
        onResolve={resolve}
      />,
    );
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<b>");
    expect(html).not.toContain("‮");
    expect(html).not.toContain("style=");
  });

  it("reopen: no holder frame", () => {
    const html = renderToStaticMarkup(
      <ConfirmMoveDialog confirm={{ kind: "reopen", fromStatus: "done" }} toLabel="Created" taskTitle="T" now={NOW} onResolve={resolve} />,
    );
    expect(html).toContain("Reopen this task?");
    expect(html).toContain(">Reopen<");
    expect(html).not.toContain("board-confirm__holder");
  });
});

describe("BoardFilters", () => {
  const epics: Epic[] = [{ public_id: "e", key: "EPIC", title: "Brand", description: null, section: "to_do", position: 0 }];

  it("labels both controls and shows an unknown ?epic= as such, not echoed", () => {
    const html = renderToStaticMarkup(
      <BoardFilters epics={epics} epicParam="<script>" query="logo" onEpicChange={vi.fn()} onQueryChange={vi.fn()} />,
    );
    expect(html).toMatch(/<label for="([^"]+)">Epic<\/label><select id="\1"/);
    expect(html).toMatch(/<label for="([^"]+)">Search<\/label><input id="\1"/);
    expect(html).toContain(">Unknown epic</option>");
    expect(html).not.toContain("<script>");
    expect(html).toContain('value="logo"');
  });
});

describe("BoardFilters client filter (BOARDUI-9)", () => {
  const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
  const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
  const OTHER = "eeeeeeee-0000-4000-8000-000000000005";
  const names: ClientNames = {
    status: "ready",
    byId: new Map([
      [BOLT, { name: "Bolt <b>GmbH</b>", archived: true }],
      [ACME, { name: "Acme Ltd", archived: false }],
    ]),
  };
  const filters = (clientNames: ClientNames | undefined, clientParam: string | null) =>
    renderToStaticMarkup(
      <BoardFilters
        epics={[]}
        epicParam={null}
        query=""
        onEpicChange={vi.fn()}
        onQueryChange={vi.fn()}
        clientNames={clientNames}
        clientParam={clientParam}
        onClientChange={vi.fn()}
      />,
    );

  it("offers a labelled Client select with every attached client, archived ones marked and escaped", () => {
    const html = filters(names, null);
    expect(html).toMatch(/<label for="([^"]+)">Client<\/label><select id="\1"/);
    expect(html).toContain('<option value="" selected="">All clients</option>');
    expect(html).toContain(`<option value="${ACME}">Acme Ltd</option>`);
    expect(html).toContain("Bolt &lt;b&gt;GmbH&lt;/b&gt; (archived)");
    expect(html).not.toContain("<b>");
  });

  it("shows no Client select when the project has no clients", () => {
    expect(filters({ status: "ready", byId: new Map() }, null)).not.toContain(">Client<");
    expect(filters({ status: "idle" }, null)).not.toContain(">Client<");
  });

  it("keeps an active ?client= the list does not have, as Unknown client, so it can be cleared", () => {
    expect(clientFilterOptions(names, OTHER)[0]).toEqual({ id: OTHER, label: "Unknown client" });
    const html = filters({ status: "ready", byId: new Map() }, OTHER);
    expect(html).toContain(`<option value="${OTHER}" selected="">Unknown client</option>`);
  });

  it("selects the active client", () => {
    expect(filters(names, ACME)).toContain(`<option value="${ACME}" selected="">Acme Ltd</option>`);
  });
});

describe("BoardClientSettings (BOARDUI-9)", () => {
  const ACME = "aaaaaaaa-0000-4000-8000-000000000001";
  const BOLT = "bbbbbbbb-0000-4000-8000-000000000002";
  const names: ClientNames = {
    status: "ready",
    byId: new Map([
      [ACME, { name: "Acme Ltd", archived: false }],
      [BOLT, { name: "Bolt GmbH", archived: false }],
    ]),
  };
  const project: Project = {
    public_id: "p", slug: "lookhere", name: "Lookhere", description: null, default_branch: "main",
    created_at: "x", updated_at: "x", client_id: ACME,
  };
  const epics: Epic[] = [
    { public_id: "e1", key: "BRAND", title: "Brand", description: null, section: "to_do", position: 0, client_id: BOLT, effective_client_id: BOLT },
    { public_id: "e2", key: "WEB", title: "Web", description: null, section: "to_do", position: 1, client_id: null, effective_client_id: ACME },
  ];
  const html = renderToStaticMarkup(
    <BoardClientSettings project={project} epics={epics} names={names} onSaveProject={vi.fn()} onSaveEpic={vi.fn()} onRecovery={vi.fn()} />,
  );

  it("is a collapsed disclosure", () => {
    expect(html).toMatch(/^<details class="boards-page__clients"><summary[^>]*>Client settings · Project: Acme Ltd<\/summary>/);
  });

  it("shows the project's and each epic's client with where it comes from", () => {
    expect(html).toContain('<span class="boards-page__clients-level">Project</span> Acme Ltd');
    expect(html).toMatch(/BRAND – Brand<\/span> Bolt GmbH<span class="sr-only">, <\/span><span[^>]*>Set on this epic/);
    expect(html).toMatch(/WEB – Web<\/span> Acme Ltd<span class="sr-only">, <\/span><span[^>]*>Inherited from the project/);
  });

  it("shows no Change buttons and one explanation once the page learned there is no billing", () => {
    const locked = renderToStaticMarkup(
      <BoardClientSettings project={project} epics={epics} names={names} onSaveProject={vi.fn()} onSaveEpic={vi.fn()} onRecovery={vi.fn()} locked />,
    );
    expect(locked).not.toContain("Change client");
    expect(locked).toContain("You need billing access on this project (manager or billing member) to change clients.");
  });

  it("gives each level a Change client button named for what it changes", () => {
    expect(html).toContain('Change client<span class="sr-only"> for this project</span>');
    expect(html).toContain('Change client<span class="sr-only"> for epic BRAND</span>');
    expect(html).toContain('Change client<span class="sr-only"> for epic WEB</span>');
    expect(html).not.toContain("style=");
  });
});

describe("sameBoard (BOARDUI-9)", () => {
  const ready = (slug: string, client: string | null) => ({ status: "ready", project: { slug }, client });
  it("merges only into the same project AND the same ?client=", () => {
    expect(sameBoard(ready("a", null), "a", null)).toBe(true);
    expect(sameBoard(ready("a", "c1"), "a", "c1")).toBe(true);
    expect(sameBoard(ready("a", null), "a", "c1")).toBe(false);
    expect(sameBoard(ready("a", "c1"), "a", null)).toBe(false);
    expect(sameBoard(ready("a", "c1"), "a", "c2")).toBe(false);
    expect(sameBoard(ready("a", null), "b", null)).toBe(false);
    expect(sameBoard({ status: "loading" }, "a", null)).toBe(false);
  });
  it("merges only into the same ?sprint= too (SPRINT-18)", () => {
    const withSprint = (slug: string, client: string | null, sprint: string | null) => ({ status: "ready", project: { slug }, client, sprint });
    expect(sameBoard(withSprint("a", null, "S1"), "a", null, "S1")).toBe(true);
    expect(sameBoard(withSprint("a", null, "S1"), "a", null, "S2")).toBe(false);
    expect(sameBoard(withSprint("a", null, "S1"), "a", null, null)).toBe(false);
    expect(sameBoard(withSprint("a", null, null), "a", null, "S1")).toBe(false);
    expect(sameBoard(withSprint("a", "c1", "S1"), "a", "c2", "S1")).toBe(false);
    // A state without a sprint field is the "All tasks" board.
    expect(sameBoard(ready("a", null), "a", null, null)).toBe(true);
    expect(sameBoard(ready("a", null), "a", null, "S1")).toBe(false);
  });
});

describe("BoardsProjectList", () => {
  const projects = [{ slug: "acme", name: "Acme <Co>" } as Project];

  it("links each project to its board, as text", () => {
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <BoardsProjectList projects={projects} />
      </MemoryRouter>,
    );
    expect(html).toContain('href="/boards/acme"');
    expect(html).toContain("Acme &lt;Co&gt;");
  });

  it("says so when there are no projects", () => {
    expect(renderToStaticMarkup(<MemoryRouter><BoardsProjectList projects={[]} /></MemoryRouter>)).toContain("No projects.");
  });
});

describe("more pure pieces", () => {
  it("moveTargets: every status of a fresh column set, in column order", () => {
    expect(moveTargets("in_progress")).toEqual(["todo", "blocked", "deferred", "done"]);
    expect(moveTargets("blocked")).toEqual(["todo", "in_progress", "deferred", "done"]);
    expect(moveTargets("")).toEqual([]);
  });

  it("filterBoardTasks: combines epic and search, matches key, ignores an empty epic param", () => {
    const tasks = [task(1, { title: "Alpha" }), task(2, { title: "Beta", epic_key: "OTHER" }), task(3, { title: "Alpha two", epic_key: null })];
    expect(filterBoardTasks(tasks, "", "").map((t) => t.display_id)).toEqual(["T-1", "T-2", "T-3"]);
    expect(filterBoardTasks(tasks, "EPIC", "alpha").map((t) => t.display_id)).toEqual(["T-1"]);
    expect(filterBoardTasks(tasks, "__none__", "alpha").map((t) => t.display_id)).toEqual(["T-3"]);
    expect(filterBoardTasks(tasks, null, "k-2").map((t) => t.display_id)).toEqual(["T-2"]);
    expect(filterBoardTasks(tasks, null, "zzz")).toEqual([]);
  });

  it("normalizeBoardQuery: trims, lower-cases, undefined is empty, caps before trimming", () => {
    expect(normalizeBoardQuery("  AbC ")).toBe("abc");
    expect(normalizeBoardQuery(undefined)).toBe("");
    expect(normalizeBoardQuery("   ")).toBe("");
    expect(normalizeBoardQuery(" ".repeat(250) + "x")).toBe("");
  });

  it("formatBoardTime: garbage of every shape returns the fallback without throwing", () => {
    for (const bad of ["x", " ", "2026-13-45", "NaN", "undefined", "9".repeat(400)]) {
      expect(() => formatBoardTime(bad)).not.toThrow();
    }
    expect(formatBoardTime("2026-13-45")).toBe("an unknown time");
    expect(formatBoardTime("+999999-01-01T00:00:00Z")).toBe("an unknown time");
  });

  it("columnLabel: all five open columns and Closed have a label", () => {
    expect(columnLabel("blocked")).toBe("Blocked");
    expect(columnLabel("deferred")).toBe("Deferred");
    expect(columnLabel("done")).toBe("Done");
    expect(columnLabel("closed")).toBeTruthy();
  });

  it("CardActions: a timer alone renders the row without a Move to… handle", () => {
    const html = renderToStaticMarkup(
      <CardActions labelId="k" targets={[]} busy={false} open={false} onToggle={vi.fn()} onPick={vi.fn()} timer={<span>timer</span>} />,
    );
    expect(html).toContain("<span>timer</span>");
    expect(html).not.toContain("Move to");
    expect(html).not.toContain("board-card__grip");
  });
});

describe("ConfirmMoveDialog, more", () => {
  const resolve = vi.fn();
  const render = (confirm: Parameters<typeof ConfirmMoveDialog>[0]["confirm"], taskTitle = "T") =>
    renderToStaticMarkup(<ConfirmMoveDialog confirm={confirm} toLabel="Done" taskTitle={taskTitle} now={NOW} onResolve={resolve} />);

  it("live lease: take-over copy with an until time; expired: Move copy and the plain button", () => {
    const live = render({ kind: "take_over", holder: "agent-x", leaseExpiresAt: "2026-11-19T13:00:00Z", leaseLive: false });
    expect(live).toContain("Take over this task?");
    expect(live).toContain(" until ");
    expect(live).toContain(">Take over and move<");
    const dead = render({ kind: "take_over", holder: "agent-x", leaseExpiresAt: "2026-11-19T11:00:00Z", leaseLive: true });
    expect(dead).toContain("Move this task?");
    expect(dead).toContain(">Move<");
    expect(dead).not.toContain("Take over and move");
  });

  it("no lease at all counts as live and has no until clause", () => {
    const html = render({ kind: "take_over", holder: "agent-x", leaseExpiresAt: null, leaseLive: true });
    expect(html).toContain("Take over this task?");
    expect(html).not.toContain(" until ");
  });

  it("a bad lease date does not render 'an unknown time' as a promise and does not throw", () => {
    const html = render({ kind: "take_over", holder: "agent-x", leaseExpiresAt: "garbage", leaseLive: true });
    expect(html).toContain("Take over this task?");
    expect(html).not.toContain("unknown time");
  });

  it("hostile holder: bidi override, newlines, zero-width and control chars are stripped; markup is escaped", () => {
    const html = render({ kind: "take_over", holder: "evil\u202Eagent\nline2\u200B\u0007<b>x</b>", leaseExpiresAt: null, leaseLive: true });
    for (const bad of ["\u202E", "\u200B", "\u0007", "\n", "<b>"]) expect(html).not.toContain(bad);
    expect(html).toContain("evilagent line2&lt;b&gt;x&lt;/b&gt;");
  });

  it("an all-invisible holder falls back to 'an agent' and the frame still renders", () => {
    const html = render({ kind: "take_over", holder: "\u202E\u200B \n", leaseExpiresAt: null, leaseLive: true });
    expect(html).toContain("Take over this task?");
    expect(html).toContain('<dd class="board-confirm__holder-name">an agent</dd>');
    expect(html).toContain("An agent is working on this task");
  });

  it("a very long holder is clipped", () => {
    const html = render({ kind: "take_over", holder: "a".repeat(200), leaseExpiresAt: null, leaseLive: true });
    expect(html).not.toContain("a".repeat(65));
    expect(html).toContain("…");
  });

  it("reopen from done vs cancelled names the previous state", () => {
    expect(render({ kind: "reopen", fromStatus: "done" })).toContain("This task is done. Moving it to Done reopens it.");
    expect(render({ kind: "reopen", fromStatus: "cancelled" })).toContain("This task is cancelled.");
  });

  it("dialog markup is CSP-clean", () => {
    expect(render({ kind: "reopen", fromStatus: "done" })).not.toContain("style=");
  });
});

describe("BoardFilters, more", () => {
  const epics: Epic[] = [{ public_id: "e", key: "EPIC", title: "Brand <b>", description: null, section: "to_do", position: 0 }];
  const html = (epicParam: string | null, query = "") =>
    renderToStaticMarkup(<BoardFilters epics={epics} epicParam={epicParam} query={query} onEpicChange={vi.fn()} onQueryChange={vi.fn()} />);

  it("known epic, null and __none__ do not add an Unknown option; the right one is selected", () => {
    for (const p of [null, "EPIC", "__none__"]) expect(html(p)).not.toContain("Unknown epic");
    expect(html("EPIC")).toMatch(/<option value="EPIC" selected="">/);
    expect(html("__none__")).toMatch(/<option value="__none__" selected="">/);
  });

  it("escapes epic titles, caps the search box and is CSP-clean", () => {
    const out = html(null);
    expect(out).toContain("Brand &lt;b&gt;");
    expect(out).toContain('maxLength="200"');
    expect(out).not.toContain("style=");
  });

  it("escapes a hostile query value", () => {
    expect(html(null, '"><script>')).not.toContain("<script>");
  });
});

describe("BoardsProjectList, more", () => {
  it("renders one link per project and encodes a hostile slug in the href", () => {
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <BoardsProjectList projects={[{ slug: "a b/c", name: "A" } as Project, { slug: "z", name: "Z" } as Project]} />
      </MemoryRouter>,
    );
    expect(html.split("<a ").length - 1).toBe(2);
    expect(html).not.toContain('href="/boards/a b/c"');
    expect(html).toContain('href="/boards/z"');
  });
});

describe("CardActions order and epic items (BOARDUI-14)", () => {
  it("adds Up/Down in this column and Another epic… to the Move to… list, only when they apply", () => {
    const html = renderToStaticMarkup(
      <CardActions
        labelId="k"
        targets={["in_progress"]}
        busy={false}
        open
        onToggle={vi.fn()}
        onPick={vi.fn()}
        reorder={{ up: false, down: true, onMove: vi.fn() }}
        onMoveEpic={vi.fn()}
      />,
    );
    expect(html).not.toContain("Up in this column");
    expect(html).toContain(">Down in this column</button>");
    expect(html).toContain(">Another epic…</button>");
  });

  it("offers the menu for a card with no column moves but a place to reorder", () => {
    const html = renderToStaticMarkup(
      <CardActions labelId="k" targets={[]} busy={false} open={false} onToggle={vi.fn()} onPick={vi.fn()} reorder={{ up: true, down: false, onMove: vi.fn() }} />,
    );
    expect(html).toContain("Move to…");
  });
});

// BOARDUI-15. renderToStaticMarkup runs no effects and there is no DOM here, so this proves only the FIRST render:
// what the picker selects and that "Loading the board…" shows. NOT proved here (needs a DOM): that the default is
// written to the URL with history replace, that listTasks is called exactly once with `sprint`, that other params
// survive, and that a later list reload never re-defaults.
describe("BoardsPage default sprint (first render)", () => {
  const sprint = (key: string, kind: string, state: string) => ({ key, name: `Name ${key}`, kind, state });
  const page = (search: string) =>
    renderToStaticMarkup(
      <MemoryRouter initialEntries={[`/boards/demo${search}`]}>
        <Routes>
          <Route path="/boards/:slug" element={<BoardsPage />} />
        </Routes>
      </MemoryRouter>,
    );
  const selected = (html: string) => html.match(/<option value="([^"]*)" selected/)?.[1];
  const reset = (sprints: unknown, failed = false) => {
    mocks.sprintList = { sprints, failed };
    mocks.listTasks.mockClear();
  };
  const list = [sprint("backlog", "backlog", "active"), sprint("S1", "iteration", "active"), sprint("S0", "iteration", "closed")];

  it("with no ?sprint= and the list unanswered: loading, picker not defaulted", () => {
    reset(null);
    const html = page("");
    expect(html).toContain("Loading the board…");
    expect(selected(html)).toBe("");
  });

  it("with no ?sprint= and one active iteration: the first render already selects it", () => {
    reset(list);
    expect(selected(page(""))).toBe("S1");
  });

  it("an explicit ?sprint= wins over the active sprint", () => {
    reset(list);
    expect(selected(page("?sprint=S0"))).toBe("S0");
  });

  it("?sprint=* is All tasks: nothing is selected even though a sprint is active", () => {
    reset(list);
    const html = page("?sprint=*");
    expect(selected(html)).toBe("");
    expect(html).not.toContain("not found");
  });

  it("a ?task= deep link suppresses the default", () => {
    reset(list);
    expect(selected(page("?task=00000000-0000-4000-8000-000000000001"))).toBe("");
  });

  it("no active iteration, or a failed list: no sprint is selected", () => {
    reset([sprint("backlog", "backlog", "active"), sprint("S0", "iteration", "closed")]);
    expect(selected(page(""))).toBe("");
    reset(null, true);
    expect(page("")).toContain("Loading the board…");
  });
});
