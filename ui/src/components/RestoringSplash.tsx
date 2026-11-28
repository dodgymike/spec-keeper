import "../pages/LoginPage.css";

/**
 * Neutral placeholder shown while the boot session restore is in flight
 * (`status === "restoring"`). It is deliberately NOT the sign-in screen and
 * never redirects: the user is probably signed in, we just do not know yet.
 * Reuses the sign-in card's layout classes.
 */
export function RestoringSplash() {
  return (
    <div className="login">
      <div className="login__card">
        <p className="login__status" role="status" aria-live="polite">
          Restoring your session…
        </p>
      </div>
    </div>
  );
}
