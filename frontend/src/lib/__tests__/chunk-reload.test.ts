import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { installChunkReload, isStaleChunkError } from '../chunk-reload';

const reload = vi.fn();
let uninstall: () => void;

function failChunkLoad() {
  const error = new Error('chunk failed');
  const event = Object.assign(
    new Event('vite:preloadError', { cancelable: true }),
    { payload: error },
  );
  window.dispatchEvent(event);
  return { error, event };
}

describe('chunk reload', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    sessionStorage.clear();
    reload.mockClear();
    vi.stubGlobal('location', { reload });
    uninstall = installChunkReload();
  });

  afterEach(() => {
    uninstall();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('reloads on the first failure and lets the import reject', () => {
    const { error, event } = failChunkLoad();

    expect(reload).toHaveBeenCalledTimes(1);
    expect(event.defaultPrevented).toBe(false);
    expect(isStaleChunkError(error)).toBe(true);
  });

  it('does not reload again within 60 seconds', () => {
    failChunkLoad();
    vi.advanceTimersByTime(59_999);
    const { error } = failChunkLoad();

    expect(reload).toHaveBeenCalledTimes(1);
    expect(isStaleChunkError(error)).toBe(true);
  });

  it('reloads again after 60 seconds', () => {
    failChunkLoad();
    vi.advanceTimersByTime(60_000);
    failChunkLoad();

    expect(reload).toHaveBeenCalledTimes(2);
  });

  it('does nothing while offline', () => {
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false);
    const { error } = failChunkLoad();

    expect(reload).not.toHaveBeenCalled();
    expect(isStaleChunkError(error)).toBe(false);
  });

  it('does not reload when the attempt cannot be recorded', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('denied');
    });
    failChunkLoad();

    expect(reload).not.toHaveBeenCalled();
  });

  it('does not treat other values as stale chunk errors', () => {
    expect(isStaleChunkError(new Error('boom'))).toBe(false);
    expect(isStaleChunkError(null)).toBe(false);
  });
});
