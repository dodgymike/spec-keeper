/** PORTAL-4: who gets which shell. A client-group token is a client even alongside staff groups. */
import { describe, expect, it } from "vitest";

import type { AuthUser } from "../auth/session";
import { chooseShell, clientGroup, isClientUser, isPortalPath, portalBrand } from "./access";

const client: AuthUser = { email: "c@x", sub: "c", groups: ["spec-clients"] };
const both: AuthUser = { email: "b@x", sub: "b", groups: ["spec-writers", "spec-clients", "spec-admins"] };
const staff: AuthUser = { email: "s@x", sub: "s", groups: ["spec-writers"] };
const none: AuthUser = { sub: "n", groups: [] };

describe("isClientUser", () => {
  it("is true for the client group, alone or with staff groups (redact on doubt, like the server)", () => {
    expect(clientGroup()).toBe("spec-clients");
    expect(isClientUser(client)).toBe(true);
    expect(isClientUser(both)).toBe(true);
    expect(isClientUser(staff)).toBe(false);
    expect(isClientUser(none)).toBe(false);
    expect(isClientUser(null)).toBe(false);
  });
});

describe("isPortalPath", () => {
  it("matches /portal and below only", () => {
    expect(["/portal", "/portal/", "/portal/projects/a"].map(isPortalPath)).toEqual([true, true, true]);
    expect(["/", "/portalx", "/projects/portal", "/Portal"].map(isPortalPath)).toEqual([false, false, false, false]);
  });
});

describe("chooseShell", () => {
  it("sends a signed-in client from every staff URL to the portal", () => {
    for (const path of ["/", "/boards", "/boards/acme", "/projects/acme", "/admin", "/settings", "/time", "/reports", "/coordination", "/nope"]) {
      expect(chooseShell("signed-in", client, path)).toBe("to-portal");
      expect(chooseShell("signed-in", both, path)).toBe("to-portal");
    }
    expect(chooseShell("signed-in", client, "/portal/projects/acme")).toBe("portal");
  });

  it("keeps staff out of the portal", () => {
    expect(chooseShell("signed-in", staff, "/portal")).toBe("to-staff");
    expect(chooseShell("signed-in", none, "/portal/projects/a")).toBe("to-staff");
    expect(chooseShell("signed-in", staff, "/boards")).toBe("staff");
  });

  it("restoring: never redirects or picks a shell, on any URL", () => {
    for (const path of ["/", "/boards", "/portal", "/portal/projects/a"]) {
      expect(chooseShell("restoring", null, path)).toBe("restoring");
      expect(chooseShell("restoring", client, path)).toBe("restoring");
    }
  });

  it("signed out or auth disabled: the URL decides, with no session to leak", () => {
    expect(chooseShell("signed-out", null, "/portal")).toBe("portal");
    expect(chooseShell("signed-out", null, "/")).toBe("staff");
    expect(chooseShell("disabled", null, "/portal/projects/a")).toBe("portal");
    expect(chooseShell("disabled", null, "/boards")).toBe("staff");
  });
});

it("has a default brand", () => {
  expect(portalBrand()).toBe("Client portal");
});
