import type { ReactNode } from "react";
import { NavLink } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";
import { isAdminUser, isWriterUser } from "../auth/session";
import { AutoRefreshControl } from "./AutoRefreshControl";
import { useMyTimer } from "../hooks/useMyTimer";
import { TimerPill } from "./TimerPill";
import "./AppLayout.css";

interface AppLayoutProps {
  children: ReactNode;
}

/** The app shell: a header with nav + auth status, and a content area for routed pages. */
export function AppLayout({ children }: AppLayoutProps) {
  const { status, user, signOut } = useAuth();
  const showAdmin = status === "signed-in" && isAdminUser(user);
  // ACCESS-10: a manager (not an admin) invites people from the same page; any
  // writer may be one, and the page says so if they manage nothing.
  const showInvite = status === "signed-in" && !showAdmin && isWriterUser(user);
  const timer = useMyTimer();
  // "My time" stays visible when time tracking is not on for the account yet
  // (it is where that is explained); hidden only on a server without timers.
  const showMyTime = status === "signed-in" && !(timer.phase === "off" && timer.reason === "unavailable");

  return (
    <div className="app-layout">
      <header className="app-layout__header">
        <span className="app-layout__brand">Spec Server</span>
        <nav className="app-layout__nav">
          <NavLink
            to="/"
            end
            className={({ isActive }) =>
              isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
            }
          >
            Projects
          </NavLink>
          <NavLink
            to="/boards"
            className={({ isActive }) =>
              isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
            }
          >
            Boards
          </NavLink>
          <NavLink
            to="/coordination"
            className={({ isActive }) =>
              isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
            }
          >
            Coordination
          </NavLink>
          {showMyTime ? (
            <NavLink
              to="/time"
              className={({ isActive }) =>
                isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
              }
            >
              My time
            </NavLink>
          ) : null}
          {/* BILLING-6: every signed-in person. Without billing a report is your own
              tracked time; money appears only for billing holders (the server decides). */}
          {status === "signed-in" ? (
            <NavLink
              to="/reports"
              className={({ isActive }) =>
                isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
              }
            >
              Reports
            </NavLink>
          ) : null}
          {showAdmin ? (
            <NavLink
              to="/admin"
              className={({ isActive }) =>
                isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
              }
            >
              Admin
            </NavLink>
          ) : null}
          {showInvite ? (
            <NavLink
              to="/admin"
              className={({ isActive }) =>
                isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
              }
            >
              Invite
            </NavLink>
          ) : null}
          {status === "signed-in" ? (
            <NavLink
              to="/settings"
              className={({ isActive }) =>
                isActive ? "app-layout__link app-layout__link--active" : "app-layout__link"
              }
            >
              Settings
            </NavLink>
          ) : null}
        </nav>
        {/* TIME-7: your running timer. Reads /me/timer whenever someone may be
            signed in; renders nothing unless a timer runs. */}
        <TimerPill sub={user?.sub ?? null} enabled={status === "signed-in" || status === "disabled"} authDisabled={status === "disabled"} />
        {status === "signed-in" ? <AutoRefreshControl /> : null}
        <div className="app-layout__auth" role="status" aria-live="polite">
          {status === "signed-in" ? (
            <>
              <span className="app-layout__user">
                {user?.email ? `Signed in as ${user.email}` : "Signed in"}
              </span>
              <button type="button" className="app-layout__signout" onClick={() => void signOut()}>
                Sign out
              </button>
            </>
          ) : null}
        </div>
      </header>
      {/* Focusable only from script: the last-resort target when a control that held focus goes away. */}
      <main className="app-layout__content" tabIndex={-1}>
        {children}
      </main>
    </div>
  );
}
