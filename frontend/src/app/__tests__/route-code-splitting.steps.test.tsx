import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { defineFeature, loadFeature } from 'jest-cucumber';
import { http, HttpResponse } from 'msw';

import App from '../app';

import { installChunkReload } from '@/lib/chunk-reload';
import { setClerkState } from '@/test/clerk-mock';
import { server } from '@/test/msw/server';
import { setDemoMode, setLeagueCookie } from '@/test/render';

// Page modules are mocked so each lazy import can be held open, rejected, or counted.
const mocks = vi.hoisted(() => {
  const deferred = () => {
    let resolve!: () => void;
    const promise = new Promise<void>((r) => {
      resolve = r;
    });
    return { promise, resolve };
  };
  return {
    home: deferred(),
    docs: deferred(),
    requested: new Set<string>(),
    holdHome: false,
    holdDocs: false,
    failStandings: false,
    matchupsError: undefined as Error | undefined,
  };
});

vi.mock('@/features/home_page/home-page', async () => {
  mocks.requested.add('home');
  if (mocks.holdHome) await mocks.home.promise;
  return { default: () => <div>Home page loaded</div> };
});

vi.mock('@/features/instructions/instructions-page', async () => {
  if (mocks.holdDocs) await mocks.docs.promise;
  return { default: () => <div>Docs page loaded</div> };
});

vi.mock('@/features/season_standings/season-standings', () => {
  mocks.requested.add('standings');
  if (mocks.failStandings) throw new Error('Failed to fetch dynamically');
  return { default: () => <div>Standings page loaded</div> };
});

// Throws on render: React.lazy caches each import for the whole file, so a per-scenario
// load failure is simulated after the module has loaded.
vi.mock('@/features/matchups/matchups', () => ({
  default: () => {
    if (mocks.matchupsError) throw mocks.matchupsError;
    return <div>Matchups page loaded</div>;
  },
}));

const feature = loadFeature('src/app/__tests__/route-code-splitting.feature');

async function openRoute(path: string) {
  window.history.pushState({}, '', path);
  await act(async () => {
    render(<App />);
    await Promise.resolve();
  });
}

async function navigateTo(path: string) {
  await act(async () => {
    window.history.pushState({}, '', path);
    window.dispatchEvent(new PopStateEvent('popstate'));
    await Promise.resolve();
  });
}

function signedOut() {
  setClerkState({ isLoaded: true, isSignedIn: false, user: null });
  server.use(
    http.get('https://api.leagueql.com/counts', () =>
      HttpResponse.json({ leagueCount: 3 }),
    ),
  );
}

function demoMode() {
  setClerkState({ isLoaded: true, isSignedIn: false, user: null });
  setDemoMode();
  setLeagueCookie('888888888', 'SLEEPER', ['2024']);
}

const reload = vi.fn();
let uninstall: (() => void) | undefined;

function removeMatchupsChunk() {
  vi.stubGlobal(
    'location',
    Object.assign(new URL(window.location.href), { reload }),
  );
  uninstall = installChunkReload();
  mocks.matchupsError = new Error('not a valid JavaScript MIME type');
  window.dispatchEvent(
    Object.assign(new Event('vite:preloadError'), {
      payload: mocks.matchupsError,
    }),
  );
}

defineFeature(feature, (test) => {
  afterEach(() => {
    uninstall?.();
    mocks.matchupsError = undefined;
    reload.mockClear();
    sessionStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  test('The landing page does not load league pages', ({
    given,
    when,
    then,
  }) => {
    given('the user is signed out', signedOut);
    when('the app opens the landing page', async () => {
      await openRoute('/');
    });
    then('the standings and home page code is not requested', async () => {
      expect(
        (await screen.findAllByText(/Connect Your League|LeagueQL/i)).length,
      ).toBeGreaterThan(0);
      expect(mocks.requested.has('home')).toBe(false);
      expect(mocks.requested.has('standings')).toBe(false);
    });
  });

  test('An in-app page shows a spinner while keeping the app chrome', ({
    given,
    and,
    when,
    then,
  }) => {
    given('the user is in demo mode', demoMode);
    and('the home page code is still loading', () => {
      mocks.holdHome = true;
    });
    when('the app opens the home page', async () => {
      await openRoute('/home');
    });
    then('I see the loading spinner and the demo banner', async () => {
      expect(
        await screen.findByRole('status', { name: 'Loading' }),
      ).toBeVisible();
      expect(screen.getByText(/Demo Mode/i)).toBeInTheDocument();
    });
    when('the home page code finishes loading', async () => {
      await act(async () => {
        mocks.home.resolve();
        await Promise.resolve();
      });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(await screen.findByText(text)).toBeInTheDocument();
    });
  });

  test('A public page shows a spinner while loading', ({
    given,
    and,
    when,
    then,
  }) => {
    given('the user is signed out', signedOut);
    and('the docs page code is still loading', () => {
      mocks.holdDocs = true;
    });
    when('the app opens the docs page', async () => {
      await openRoute('/docs');
    });
    then('I see the loading spinner', async () => {
      expect(
        await screen.findByRole('status', { name: 'Loading' }),
      ).toBeVisible();
    });
    when('the docs page code finishes loading', async () => {
      await act(async () => {
        mocks.docs.resolve();
        await Promise.resolve();
      });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(await screen.findByText(text)).toBeInTheDocument();
    });
  });

  test('A failed page load shows the error fallback', ({
    given,
    and,
    when,
    then,
  }) => {
    given('the user is in demo mode', demoMode);
    and('the standings page code fails to load', () => {
      mocks.failStandings = true;
    });
    when('the app opens the standings page', async () => {
      await openRoute('/standings');
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(await screen.findByText(text)).toBeInTheDocument();
    });
  });

  test('Navigating away from a failed page recovers', ({
    given,
    and,
    when,
    then,
  }) => {
    given('the user is in demo mode', demoMode);
    and('the standings page code fails to load', () => {
      mocks.failStandings = true;
    });
    when('the app opens the standings page', async () => {
      await openRoute('/standings');
    });
    and('the user navigates to the home page', async () => {
      await navigateTo('/home');
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(await screen.findByText(text)).toBeInTheDocument();
    });
  });

  test('A page from a replaced deployment offers a reload', ({
    given,
    and,
    when,
    then,
  }) => {
    given('the user is in demo mode', demoMode);
    and('the browser is online', () => {
      vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true);
    });
    and('the matchups page code no longer exists', () => {
      // The stubbed location is a copy, so set the route before stubbing.
      window.history.pushState({}, '', '/matchups');
      removeMatchupsChunk();
      reload.mockClear(); // the automatic reload has already happened
    });
    when('the app opens the matchups page', async () => {
      await openRoute('/matchups');
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(await screen.findByText(text)).toBeInTheDocument();
    });
    and('the raw load error is not shown', () => {
      expect(screen.queryByText(/MIME type/)).not.toBeInTheDocument();
    });
    when('the user presses Reload', async () => {
      await userEvent.click(screen.getByRole('button', { name: 'Reload' }));
    });
    then('the page is reloaded', () => {
      expect(reload).toHaveBeenCalledTimes(1);
    });
  });

  test('A page that fails to load offline shows the generic fallback', ({
    given,
    and,
    when,
    then,
  }) => {
    given('the user is in demo mode', demoMode);
    and('the browser is offline', () => {
      vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false);
    });
    and('the matchups page code no longer exists', () => {
      window.history.pushState({}, '', '/matchups');
      removeMatchupsChunk();
    });
    when('the app opens the matchups page', async () => {
      await openRoute('/matchups');
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(await screen.findByText(text)).toBeInTheDocument();
    });
    and('the page is not reloaded automatically', () => {
      expect(reload).not.toHaveBeenCalled();
    });
  });
});
