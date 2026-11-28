# UI security guardrails

## Auth tokens: access/id in memory, refresh token in sessionStorage

The dashboard holds the Cognito **access and id tokens in memory only**
(`src/auth/session.ts`); they are never written to any storage. The Cognito
**refresh token is also kept in `sessionStorage`** (one key, `spec.auth.refresh`,
nothing else), so a reload or a discarded tab restores the session silently
(the app shows a "Restoring your session" splash, then the app). `sessionStorage`
is tab-scoped: it survives a reload and a tab discard, but not a brand-new tab
or a browser restart. Note that "Duplicate tab" and `window.open` / opener
navigations COPY the tab's `sessionStorage`, so the copy starts with the token. An opt-in *email* string is also persisted in `localStorage`
(never a token).

**Why (operator decision 2026-11-28, `DEC-HUMANAUTH-REFRESH-SESSIONSTORAGE`).**
This reverses the earlier memory-only rule (HA-4, commit 095984c). With
memory-only tokens users were signed out on every reload, which they would not
accept. Rejected alternatives: `localStorage` (also covers new tabs, wider
exposure) and an httpOnly cookie through a backend route (best security, a much
larger change).

**The consequence is strict:**

> **An XSS in this SPA can now exfiltrate a refresh token that outlives the
> page** (30 days by default), not just a live in-memory session. One injected
> script can read `sessionStorage` and mint access tokens from elsewhere until
> the token expires or is revoked. There is no httpOnly-cookie backstop.

So the automatic-P0 list below matters even more than before. Mitigations:

- The Content-Security-Policy (CloudFront header and the `ui/index.html` meta
  baseline) is the primary defence; do not relax it.
- Sign-out clears the stored token (`clearTokens`), and so does every path that
  ends the session (Cognito rejecting the refresh token, a failed boot restore).
  Sign-out ATTEMPTS Cognito `GlobalSignOut` (best-effort: errors are swallowed,
  it is skipped when no access token is in memory, e.g. while restoring, and it
  fails (swallowed) when the in-memory one has expired). In those cases the
  refresh token may stay valid at
  Cognito until its 30-day expiry even though it is gone from the tab.
- Token revocation is enabled on the app client.
- Consider shortening the refresh-token validity in the Cognito app client
  (infra change, not done here).
- Failure handling: only a `NotAuthorizedException` signs a signed-in user out.
  Transient failures (network, the 8 s refresh timeout, 5xx, throttling) get
  one retry; any other error is not retried. All of these keep the session, so
  a deterministic non-NotAuthorized error keeps the session, and its stored
  token, until sign-out. A failed boot restore drops the token and signs out.
  Storage is best-effort and never a correctness dependency (every access is
  try/catch).

## Automatic P0 — requires explicit security review before merge

Because of the above, introducing any of the following is treated as an
**automatic P0 finding** and MUST NOT merge without explicit sign-off from the
`security` agent (and `ui-reviewer`):

- `dangerouslySetInnerHTML`, `Element.innerHTML` / `outerHTML`,
  `insertAdjacentHTML`, `document.write`, or any equivalent raw-HTML sink.
- Adding a Markdown, HTML, or template renderer that emits untrusted content as
  HTML (e.g. `marked`, `markdown-it`, `dompurify`-gated or not — the renderer
  itself is the trigger for review, not a free pass).
- Relaxing the Content-Security-Policy toward `'unsafe-inline'` or
  `'unsafe-eval'` (in the CloudFront header `infra/terraform/cloudfront.tf`
  **or** the travelling `<meta>` baseline in `ui/index.html`), or widening
  `script-src` / `connect-src` to a new third-party origin.
- `eval`, `new Function(...)`, or building a `<script>`/URL from user-supplied
  strings.

The safe default is React's text interpolation (which escapes) plus the CSP
above; keep rendering user/content strings as **text**, never HTML. If a real
need for one of the above arises, raise it explicitly for security review — do
not slip it in under an unrelated task.
