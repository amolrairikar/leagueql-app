## Why

A tab left open across a deploy still references the old hashed page chunks. Opening a page that
was not yet loaded then fails (the host answers with `index.html`), and the user sees a raw error
such as "'text/html' is not a valid JavaScript MIME type" with a retry button that cannot work.
This is seen mostly on mobile Safari, where tabs stay open for a long time.

## What Changes

- When page code fails to load while the browser is online, the app reloads the page once
  automatically, which picks up the current deployment.
- Automatic reloads are rate-limited per tab, so a persistent failure cannot cause a reload loop.
- If the failure persists, the error fallback says "A new version is available" and offers a
  Reload button, without the raw error message.
- While offline, the app does not reload and keeps the existing generic error fallback.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `frontend/route-code-splitting`: a failed page load now attempts an automatic reload, and the
  fallback for it changes.

## Impact

- `frontend/src/app/main.tsx`, a new module in `frontend/src/lib/`, and
  `frontend/src/components/error-boundary.tsx`, with their tests.
- No backend, API, infrastructure or dependency changes.
