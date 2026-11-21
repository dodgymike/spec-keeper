/** SSR render tests for the BOARDUI-9 editor's resting state; the interactive steps are covered by the browser check. */
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { ClientOverrideEditor } from "./ClientOverrideEditor";

describe("ClientOverrideEditor", () => {
  const html = renderToStaticMarkup(
    <ClientOverrideEditor
      subject={{ level: "epic", name: "WEB" }}
      current={null}
      inheritedId={null}
      names={{ status: "ready", byId: new Map() }}
      save={vi.fn()}
    />,
  );

  it("rests as one Change client button, writing nothing until confirmed", () => {
    expect(html).toContain('<button type="button" class="client-editor__button">Change client<span class="sr-only"> for epic WEB</span></button>');
    expect(html).not.toContain("<select");
  });

  it("keeps empty live regions mounted for results and errors", () => {
    expect(html).toContain('<p class="client-editor__status" role="status"></p>');
    expect(html).toContain('<p class="client-editor__error" role="alert"></p>');
    expect(html).not.toContain("style=");
  });
});
