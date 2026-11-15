/**
 * Render tests for the projects page's folder grouping. No jsdom here, so these
 * render to static markup in node and assert structure: folder sections with
 * Unfiled last, labelled controls, plain-text folder names, and the flat-list
 * fallback when the folders API is unavailable (404 before the backend ships).
 */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Project } from "../api/types";
import type { FolderState, Layout } from "../lib/projectFolders";
import { FolderSection, MoveMenu, ProjectGroups, shouldCloseOnBlur } from "./ProjectsPage";

function project(slug: string, name = slug.toUpperCase()): Project {
  return {
    public_id: `id-${slug}`,
    slug,
    name,
    description: null,
    default_branch: "main",
    created_at: "2026-11-01T00:00:00Z",
    updated_at: "2026-11-01T00:00:00Z",
  };
}

const projects = [project("alpha"), project("beta"), project("gamma")];

function state(layout: Layout, over: Partial<FolderState> = {}): FolderState {
  return { phase: "ready", layout, saving: false, notice: null, noticeSeq: 0, ...over };
}

const layout: Layout = {
  folders: [
    { id: "f1", key: "f1", name: "Work", projects: ["alpha", "missing-slug"] },
    { id: "f2", key: "f2", name: "Empty one", projects: [] },
  ],
};

function render(folders: FolderState) {
  return renderToStaticMarkup(
    <MemoryRouter>
      <ProjectGroups projects={projects} rollups={{}} folders={folders} onOp={vi.fn()} onDismissNotice={vi.fn()} />
    </MemoryRouter>,
  );
}

describe("ProjectGroups", () => {
  it("falls back to the flat list, with no folder UI, when folders are unavailable", () => {
    const html = render(state({ folders: [] }, { phase: "unavailable" }));
    for (const p of projects) expect(html).toContain(`>${p.name}</h2>`);
    expect(html).not.toContain("New folder");
    expect(html).not.toContain("Unfiled");
    expect(html).not.toContain("Move to");
    expect(html).not.toContain('draggable="true"');
  });

  it("shows the flat list while folders are still loading", () => {
    const html = render(state({ folders: [] }, { phase: "loading" }));
    expect(html).not.toContain("New folder");
  });

  it("renders folders in order with Unfiled last and visible counts", () => {
    const html = render(state(layout));
    const work = html.indexOf(">Work<");
    const empty = html.indexOf(">Empty one<");
    const unfiled = html.indexOf(">Unfiled<");
    expect(work).toBeGreaterThan(0);
    expect(empty).toBeGreaterThan(work);
    expect(unfiled).toBeGreaterThan(empty);
    // Work shows only the visible project; the unknown slug is not counted.
    expect(html).toContain("1 project<");
    expect(html).toContain("0 projects<");
    expect(html).toContain("2 projects<"); // Unfiled: beta + gamma
    expect(html.indexOf(">ALPHA</h3>")).toBeLessThan(empty);
    expect(html.indexOf(">BETA</h3>")).toBeGreaterThan(unfiled);
  });

  it("labels every control and exposes collapse state", () => {
    const html = render(state(layout));
    expect(html).toContain(">New folder</button>");
    expect(html).toContain('aria-expanded="true"');
    expect(html).toContain('aria-label="Move folder Work up"');
    expect(html).toContain('aria-label="Move folder Work down"');
    expect(html).toContain('Rename<span class="sr-only"> folder Work</span>');
    expect(html).toContain('Delete<span class="sr-only"> folder Work</span>');
    expect(html).toContain('Move to…<span class="sr-only"> (project ALPHA)</span>');
    expect(html).toContain('role="status"');
    expect(html).toContain('draggable="true"');
    // First folder cannot move up; last cannot move down.
    expect(html).toMatch(/aria-label="Move folder Work up"[^>]*disabled/);
    expect(html).toMatch(/aria-label="Move folder Empty one down"[^>]*disabled/);
  });

  it("never nests the Move control inside the card link", () => {
    const html = render(state(layout));
    const linkStart = html.indexOf('<a class="project-card-link"');
    const linkEnd = html.indexOf("</a>", linkStart);
    expect(html.slice(linkStart, linkEnd)).not.toContain("<button");
  });

  it("renders folder names as plain text, never markup", () => {
    const html = render(
      state({ folders: [{ id: "x", key: "x", name: '<img src=x onerror="alert(1)">', projects: [] }] }),
    );
    expect(html).toContain("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;");
    expect(html).not.toContain("<img");
  });

  it("shows the notice text and the saving indicator", () => {
    const html = render(
      state(layout, { saving: true, notice: { kind: "info", text: "Your folders changed in another tab" }, noticeSeq: 1 }),
    );
    expect(html).toContain("Saving…");
    expect(html).toContain("Your folders changed in another tab");
    expect(html).toContain(">Dismiss</button>");
  });
});

describe("FolderSection", () => {
  const props = {
    count: 0,
    onToggle: vi.fn(),
    dropProps: { onDragOver: vi.fn(), onDragLeave: vi.fn(), onDrop: vi.fn() },
  };

  it("hides the body and reports aria-expanded=false when collapsed", () => {
    const html = renderToStaticMarkup(
      <FolderSection {...props} folder={null} collapsed isDropTarget={false}>
        <p>body</p>
      </FolderSection>,
    );
    expect(html).toContain('aria-expanded="false"');
    expect(html).toMatch(/<div id="[^"]+" hidden=""/);
  });

  it("highlights a drop target with a class and a text hint (not colour alone)", () => {
    const html = renderToStaticMarkup(
      <FolderSection {...props} folder={null} collapsed={false} isDropTarget>
        <p>body</p>
      </FolderSection>,
    );
    expect(html).toContain("project-folder--drop-target");
    expect(html).toContain("Drop into Unfiled");
    expect(html).not.toContain("style=");
  });
});

describe("MoveMenu", () => {
  it("is a closed disclosure button by default", () => {
    const html = renderToStaticMarkup(
      <MoveMenu
        project={project("alpha")}
        folders={layout.folders}
        current="f1"
        onMove={vi.fn()}
        onCreateAndMove={vi.fn()}
      />,
    );
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("move-menu__panel");
  });
});

describe("shouldCloseOnBlur", () => {
  const inside = {} as Node;
  const outside = {} as Node;
  const root = { contains: (n: Node | null) => n === inside };

  it("stays open when relatedTarget is null (Safari click, padding, node swap)", () => {
    expect(shouldCloseOnBlur(root, null)).toBe(false);
  });

  it("stays open when focus moves within the panel", () => {
    expect(shouldCloseOnBlur(root, inside)).toBe(false);
  });

  it("closes when focus lands on an element outside", () => {
    expect(shouldCloseOnBlur(root, outside)).toBe(true);
  });
});
