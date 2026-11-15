/**
 * Tests for the cosmetic group gates in `session.ts` (BOARDUI-2: `isWriterUser`,
 * alongside the existing `isAdminUser`). Pure functions of the user's decoded
 * `cognito:groups` plus the `VITE_*_GROUP` overrides; the server enforces.
 * Runs under the default node env, no jsdom.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AuthUser } from "./session";
import { isAdminUser, isWriterUser } from "./session";

function user(...groups: string[]): AuthUser {
  return { email: "someone@example.com", sub: "sub-1", groups };
}

// Pin the defaults: an empty override means "use the default group", so a
// developer's own ui/.env.local cannot change what these tests see.
beforeEach(() => {
  vi.stubEnv("VITE_WRITE_GROUP", "");
  vi.stubEnv("VITE_ADMIN_GROUP", "");
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("isWriterUser", () => {
  it("is true for the write group", () => {
    expect(isWriterUser(user("spec-writers"))).toBe(true);
  });

  it("is true for the admin group (admin implies write, as on the server)", () => {
    expect(isWriterUser(user("spec-admins"))).toBe(true);
  });

  it("is true when the user is in both", () => {
    expect(isWriterUser(user("spec-readers", "spec-writers", "spec-admins"))).toBe(true);
  });

  it("is false for a reader", () => {
    expect(isWriterUser(user("spec-readers"))).toBe(false);
  });

  it("is false with no groups, unknown groups, or no user", () => {
    expect(isWriterUser(user())).toBe(false);
    expect(isWriterUser(user("spec-writers-old", "Spec-Writers", "writers"))).toBe(false);
    expect(isWriterUser(null)).toBe(false);
  });

  it("follows VITE_WRITE_GROUP / VITE_ADMIN_GROUP overrides", () => {
    vi.stubEnv("VITE_WRITE_GROUP", "editors");
    vi.stubEnv("VITE_ADMIN_GROUP", "owners");
    expect(isWriterUser(user("editors"))).toBe(true);
    expect(isWriterUser(user("owners"))).toBe(true);
    // The defaults no longer count once overridden.
    expect(isWriterUser(user("spec-writers"))).toBe(false);
    expect(isWriterUser(user("spec-admins"))).toBe(false);
  });
});

describe("isAdminUser", () => {
  it("is true only for the admin group", () => {
    expect(isAdminUser(user("spec-admins"))).toBe(true);
    expect(isAdminUser(user("spec-writers"))).toBe(false);
    expect(isAdminUser(null)).toBe(false);
  });
});
