// After a deploy, a tab opened earlier still asks for the old page files
// (their names change on every build), and the import fails. Reload once to
// pick up the new build; the timestamp guard stops a reload loop if the
// failure has another cause (offline, server down).
const RELOAD_KEY = 'nu-ar-chunk-reload-at';
const RELOAD_GUARD_MS = 30_000;

export function isChunkLoadError(error: unknown): boolean {
  const msg = error instanceof Error ? `${error.name} ${error.message}` : String(error ?? '');
  return /Failed to fetch dynamically imported module|error loading dynamically imported module|Importing a module script failed|ChunkLoadError|Loading chunk .* failed|Unable to preload CSS/i.test(msg);
}

/** Reloads the page unless it already did so in the last 30 seconds. Returns true if reloading. */
export function reloadOnceForNewBuild(): boolean {
  try {
    const last = Number(sessionStorage.getItem(RELOAD_KEY) || 0);
    if (Date.now() - last < RELOAD_GUARD_MS) return false;
    sessionStorage.setItem(RELOAD_KEY, String(Date.now()));
  } catch {
    // Storage blocked: still reload, the browser cache rules prevent a loop.
  }
  window.location.reload();
  return true;
}

export function installChunkReloadHandler(): void {
  // Vite fires this when a lazy page's files (or their CSS) fail to load.
  window.addEventListener('vite:preloadError', (event) => {
    if (reloadOnceForNewBuild()) event.preventDefault();
  });
}
