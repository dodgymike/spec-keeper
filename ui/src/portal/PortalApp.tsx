/**
 * PORTAL-4: the client portal, `/portal/*`. Its own layout and its own routes,
 * calling only `/api/v1/portal/...` (`portal/api.ts`). Nothing from the staff
 * dashboard is mounted here: no `AppLayout`, no timer, no auto-refresh, no
 * staff nav, so a client session never requests a staff endpoint.
 *
 * `App.tsx` decides who reaches this tree (`chooseShell` in `access.ts`).
 */
import type { ReactNode } from "react";
import { Link, Route, Routes } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";
import { RestoringSplash } from "../components/RestoringSplash";
import { LoginPage } from "../pages/LoginPage";
import { portalBrand } from "./access";
import { NotFound } from "./common";
import { PortalBillingPage } from "./PortalBillingPage";
import { PortalProjectPage } from "./PortalProjectPage";
import { PortalProjectsPage } from "./PortalProjectsPage";
import { PortalTaskPage } from "./PortalTaskPage";
import "./Portal.css";

export function PortalLayout({ children }: { children: ReactNode }) {
  const { status, user, signOut } = useAuth();
  return (
    <div className="portal">
      <a className="portal__skip" href="#portal-main">
        Skip to content
      </a>
      <header className="portal__header">
        <Link to="/portal" className="portal__brand">
          {portalBrand()}
        </Link>
        {status === "signed-in" ? (
          <div className="portal__account">
            {user?.email ? <span className="portal__user">{user.email}</span> : null}
            <button type="button" className="portal__link-button" onClick={() => void signOut()}>
              Sign out
            </button>
          </div>
        ) : null}
      </header>
      <main id="portal-main" className="portal__main" tabIndex={-1}>
        {children}
      </main>
    </div>
  );
}

/** The portal's routes. Anything under `/portal` that is not listed is "not found". */
export function PortalRoutes() {
  return (
    <Routes>
      <Route path="/portal" element={<PortalProjectsPage />} />
      <Route path="/portal/projects/:slug" element={<PortalProjectPage />} />
      <Route path="/portal/projects/:slug/tasks/:publicId" element={<PortalTaskPage />} />
      <Route path="/portal/projects/:slug/billing" element={<PortalBillingPage />} />
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}

/**
 * Restoring a stored session: a neutral splash. Signed out: the shared Cognito sign-in, in portal colours and copy.
 * Right after an OTP sign-in: the shared "add a passkey?" offer (`passkeyOffer`).
 */
export function PortalApp({ passkeyOffer }: { passkeyOffer: ReactNode }) {
  const { status, pendingPasskeyOffer } = useAuth();
  return (
    <PortalLayout>
      {status === "restoring" ? (
        <RestoringSplash />
      ) : status === "signed-out" ? (
        <LoginPage title={portalBrand()} subtitle="Sign in to see your projects." />
      ) : status === "signed-in" && pendingPasskeyOffer ? (
        passkeyOffer
      ) : (
        <PortalRoutes />
      )}
    </PortalLayout>
  );
}
