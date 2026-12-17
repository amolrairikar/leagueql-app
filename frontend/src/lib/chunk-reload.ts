/**
 * Recovery from failed on-demand code loads (frontend/route-code-splitting). A tab opened
 * before a deployment asks for chunks that no longer exist, and only a full reload fixes it.
 */

const LAST_RELOAD_KEY = 'leagueql:chunk-reload-at';
const RELOAD_WINDOW_MS = 60_000;

// Tracked by identity because each browser words the underlying error differently.
const staleChunkErrors = new WeakSet<object>();

export function isStaleChunkError(error: unknown): boolean {
  return (
    typeof error === 'object' && error !== null && staleChunkErrors.has(error)
  );
}

/** Records the reload attempt; false if one is too recent or it can't be recorded. */
function claimReload(): boolean {
  try {
    const last = Number(sessionStorage.getItem(LAST_RELOAD_KEY));
    if (Date.now() - last < RELOAD_WINDOW_MS) return false;
    sessionStorage.setItem(LAST_RELOAD_KEY, String(Date.now()));
    return true;
  } catch {
    // Without a record of the attempt, reloading could loop forever.
    return false;
  }
}

function handlePreloadError(event: VitePreloadErrorEvent) {
  // Offline, a reload would swap the working app for the browser's offline page.
  if (!navigator.onLine) return;
  staleChunkErrors.add(event.payload);
  // No preventDefault(): the import must still reject so the error boundary sees it.
  if (claimReload()) window.location.reload();
}

/** Listen for Vite's chunk load failures. Returns a function that stops listening. */
export function installChunkReload(): () => void {
  window.addEventListener('vite:preloadError', handlePreloadError);
  return () =>
    window.removeEventListener('vite:preloadError', handlePreloadError);
}
