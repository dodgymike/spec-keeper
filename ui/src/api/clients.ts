/**
 * Client names for the read-only "which client is this work for" display
 * (CLIENT-8).
 *
 * Names come ONLY from `GET /projects/{slug}/clients`, which needs `read` on
 * that project and lists only the clients attached to it. The global
 * `GET /clients` list (admin only, every client) is never called here, so a page
 * can only ever show names of clients attached to the project being viewed.
 * The request is `cache: "no-store"` (it goes through the rates module's
 * sender), and nothing is written to web storage.
 *
 * Editing a client override needs billing and is not offered here (BOARDUI-9).
 */
import { listProjectClients } from "./rates";
import type { ClientLabel } from "../lib/clientCascade";

/** `public_id` → name and archived flag, for the clients attached to `slug`. */
export async function loadClientNames(slug: string): Promise<ReadonlyMap<string, ClientLabel>> {
  const rows = await listProjectClients(slug);
  const byId = new Map<string, ClientLabel>();
  for (const row of rows) byId.set(row.public_id, { name: row.name, archived: typeof row.archived_at === "string" });
  return byId;
}
