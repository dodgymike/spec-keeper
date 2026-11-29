import { useEffect, useRef, useState } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AppLayout } from "./components/AppLayout";
import { ActivityPage } from "./pages/ActivityPage";
import { AdminPage } from "./pages/AdminPage";
import { AgentRunsPage } from "./pages/AgentRunsPage";
import { BoardsIndexPage, BoardsPage } from "./pages/BoardsPage";
import { CoordinationPage } from "./pages/CoordinationPage";
import { EnrollPage } from "./pages/EnrollPage";
import { JoinPage } from "./pages/JoinPage";
import { LoginPage } from "./pages/LoginPage";
import { MilestonesPage } from "./pages/MilestonesPage";
import { MyTimePage } from "./pages/MyTimePage";
import { ProgressPage } from "./pages/ProgressPage";
import { ProjectDetailPage } from "./pages/ProjectDetailPage";
import { ProjectsPage } from "./pages/ProjectsPage";
import { RatesPage } from "./pages/RatesPage";
import { ProjectReportsPage, ReportsPage } from "./pages/ReportsPage";
import { RequestAccessPage } from "./pages/RequestAccessPage";
import { SettingsPage } from "./pages/SettingsPage";
import { useAuth } from "./auth/AuthContext";
import { chooseShell } from "./portal/access";
import { PortalApp } from "./portal/PortalApp";
import * as cognito from "./auth/cognito";
import * as session from "./auth/session";
import { friendlyError } from "./auth/errors";
import "./pages/LoginPage.css";
import { RestoringSplash } from "./components/RestoringSplash";

/**
 * One-shot "add a passkey?" offer shown right after an OTP/recovery-style
 * sign-in (`session.pendingPasskeyOffer`). This can't live inside
 * `LoginPage`/`JoinPage` themselves: `adoptTokens()` flips auth `status` to
 * "signed-in" the instant the ceremony completes, and `App` only renders
 * those pages while signed-out (or on `/join*`) - they'd unmount in the same
 * React batch before any post-sign-in UI of their own could paint. Reuses
 * `LoginPage.css`'s `.login` card styling.
 */
function PasskeyOfferScreen() {
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const headingRef = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    headingRef.current?.focus();
  }, []);

  async function handleAdd() {
    if (busy) return;
    setError("");
    setBusy(true);
    setStatus("Follow your device's prompt…");
    try {
      await session.enrolPasskey();
      session.dismissPasskeyOffer();
    } catch (err) {
      setError(friendlyError(err));
      setStatus("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login">
      <div className="login__card">
        <h2 className="login__step-heading" tabIndex={-1} ref={headingRef}>
          Add a passkey
        </h2>
        <p className="login__subtitle">Add a passkey for faster sign-in (optional).</p>
        <p role="status" aria-live="polite" className="login__status">
          {status}
        </p>
        {error ? (
          <p className="login__error" role="alert">
            {error}
          </p>
        ) : null}
        <button
          type="button"
          className="login__button"
          aria-busy={busy}
          disabled={!cognito.webAuthnSupported()}
          onClick={() => void handleAdd()}
        >
          Add a passkey
        </button>
        <button type="button" className="login__link-button" onClick={() => session.dismissPasskeyOffer()}>
          Not now
        </button>
      </div>
    </div>
  );
}

/**
 * Top-level route table. UI-3..8 add further nested routes here, e.g.
 * `/projects/:slug/epics/:key`, etc. `/projects/:slug` is a stub
 * (`ProjectDetailPage`) until UI-3 fills it in.
 *
 * Auth gate: `/join` (invite-only onboarding) renders regardless of auth
 * status - a brand new human has no session yet. Otherwise `LoginPage`
 * (native WebAuthn passkey + email-OTP sign-in) replaces the app when
 * Cognito is configured and there is no session (`status ===
 * "signed-out"`). While a stored refresh token is being exchanged at boot
 * (`status === "restoring"`) `RestoringSplash` renders instead: never
 * `LoginPage`, never a redirect. When Cognito is not configured, `status` is `"disabled"`
 * and the app behaves exactly as before (local-dev fallback). Right after an
 * OTP/recovery sign-in, `pendingPasskeyOffer` interposes `PasskeyOfferScreen`
 * before the routed app.
 *
 * PORTAL-4: the client portal (`/portal/*`) is a separate tree with its own
 * layout (`portal/PortalApp.tsx`). `chooseShell` (`portal/access.ts`) sends a
 * signed-in `spec-clients` user to `/portal` from any staff URL, so a client
 * never mounts `AppLayout` or a staff page, and sends a staff session that
 * lands on a portal URL back to `/`. Cosmetic: the server confines a client
 * token to the portal endpoints whatever the UI does.
 */
export default function App() {
  const location = useLocation();
  const { status, user, pendingPasskeyOffer } = useAuth();

  if (location.pathname.startsWith("/join")) {
    return <JoinPage />;
  }

  // `/enroll` is the public ONBOARD-5 agent-onboarding page: like `/join` it
  // renders regardless of auth status (a brand-new agent holds only a single-use
  // enrollment token, no session) and lives OUTSIDE the signed-in app shell.
  if (location.pathname.startsWith("/enroll")) {
    return <EnrollPage />;
  }

  // `/request` is the public HA-7 access-request page: like `/join` it renders
  // regardless of auth status (a prospective user has no session), outside the
  // signed-in app shell.
  if (location.pathname.startsWith("/request")) {
    return <RequestAccessPage />;
  }

  const shell = chooseShell(status, user, location.pathname);
  if (shell === "to-portal") return <Navigate to="/portal" replace />;
  if (shell === "to-staff") return <Navigate to="/" replace />;
  if (shell === "restoring") return <RestoringSplash />;
  if (shell === "portal") return <PortalApp passkeyOffer={<PasskeyOfferScreen />} />;

  return (
    <AppLayout>
      {status === "signed-out" ? (
        <LoginPage />
      ) : status === "signed-in" && pendingPasskeyOffer ? (
        <PasskeyOfferScreen />
      ) : (
        <Routes>
          <Route path="/" element={<ProjectsPage />} />
          <Route path="/projects/:slug" element={<ProjectDetailPage />} />
          <Route path="/projects/:slug/activity" element={<ActivityPage />} />
          <Route path="/projects/:slug/progress" element={<ProgressPage />} />
          <Route path="/projects/:slug/milestones" element={<MilestonesPage />} />
          <Route path="/projects/:slug/rates" element={<RatesPage />} />
          <Route path="/projects/:slug/reports" element={<ProjectReportsPage />} />
          <Route path="/projects/:slug/agent-runs" element={<AgentRunsPage />} />
          <Route path="/boards" element={<BoardsIndexPage />} />
          <Route path="/boards/:slug" element={<BoardsPage />} />
          <Route path="/time" element={<MyTimePage />} />
          <Route path="/reports" element={<ReportsPage />} />
          <Route path="/coordination" element={<CoordinationPage />} />
          <Route path="/admin" element={<AdminPage />} />
          <Route path="/settings" element={<SettingsPage />} />
        </Routes>
      )}
    </AppLayout>
  );
}
