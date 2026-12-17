## Context

Route pages are `React.lazy` imports. Vite wraps each dynamic import in production builds and,
on failure, dispatches a cancelable `vite:preloadError` event on `window` with the error as
`payload`, then rethrows unless the event was cancelled. `React.lazy` caches the rejection, so
only a full reload retries it. Both error boundaries (app-level and in-app) use the same
`ErrorBoundary` component.

## Goals / Non-Goals

**Goals:** recover from stale chunks without user action; never loop.

**Non-Goals:** keeping old assets available after a deploy; returning 404 for missing assets;
service workers; proactive new-version detection; preserving unsaved form state.

## Decisions

- **One module, `lib/chunk-reload.ts`,** exports the listener installer (called in `main.tsx`
  before render) and `isStaleChunkError(error)`.
- **Classify by identity, not message.** The listener records `event.payload` in a `WeakSet` when
  online; the boundary checks membership. Matching messages was rejected: Safari, Chrome and
  Firefox word them differently.
- **Do not call `preventDefault()`.** Cancelling makes the import resolve to `undefined`, so
  `React.lazy` fails with an unrelated error. Letting it rethrow reaches the boundary.
- **Guard with a `sessionStorage` timestamp and a 60s window.** A one-time flag would block
  recovery from a later deploy; a short window could loop on slow mobile connections. If storage
  throws, skip the automatic reload.
- **Skip when `navigator.onLine` is false.** Reloading offline would replace the working app with
  the browser's offline page.
- **The Reload button is not rate-limited,** since the user chose it.

## Risks / Trade-offs

- [The new-version fallback may flash before the reload happens] → Accepted; it is accurate.
- [A real outage while online shows "A new version is available"] → At most one automatic reload
  per minute; the Reload button still works once service returns.
- [`navigator.onLine` can be true on a dead connection] → The reload then shows the browser's
  offline page; the user reloads when reconnected.
- [Any dynamic import failure triggers a reload, including demo data or CSS] → Same cause, same
  remedy.
- [Offline "Try again" still cannot re-run a cached failed import] → Existing behavior, unchanged.
- [Tabs already open on the old build lack this code] → They benefit from the next deploy on,
  after one manual reload.
