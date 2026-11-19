/**
 * Render tests for the Boards page pieces (BOARDUI-7). SSR-only
 * (renderToStaticMarkup in vitest's node env, no jsdom), like the other page
 * tests: they assert structure, a11y attributes, copy and CSP-cleanliness.
 * The write orchestration is covered in `lib/boardRun.test.ts`.
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Epic, Project, Task } from "../api/types";
import { StatusBoard } from "../components/StatusBoard";
import {
  BoardFilters,
  BoardsProjectList,
  CardActions,
  ConfirmMoveDialog,
  columnLabel,
  filterBoardTasks,
  formatBoardTime,
  moveTargets,
  normalizeBoardQuery,
} from "./BoardsPage";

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
    expect(html).toContain(`id="${labelled![1]}">Take over from agent-x?</h2>`);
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
    expect(renderToStaticMarkup(<MemoryRouter><BoardsProjectList projects={[]} /></MemoryRouter>)).toContain("any projects yet");
  });
});
