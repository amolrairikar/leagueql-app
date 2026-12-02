import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { defineFeature, loadFeature } from 'jest-cucumber';
import { http, HttpResponse } from 'msw';
import { vi } from 'vitest';

import ChangelogPage from '@/features/changelog/changelog-page';
import InstructionsPage from '@/features/instructions/instructions-page';
import LeagueQLLanding from '@/features/landing_page/landing-page';
import ExtensionPrivacyPage from '@/features/privacy/extension-privacy-page';
import PrivacyPage from '@/features/privacy/privacy-page';
import { server } from '@/test/msw/server';
import { renderRoute } from '@/test/render';

const feature = loadFeature(
  'src/features/landing_page/__tests__/static-pages.feature',
);

defineFeature(feature, (test) => {
  test('The landing page renders its primary call to action', ({
    when,
    then,
  }) => {
    when('I open the landing page', async () => {
      // The landing page fetches a live league count from a hardcoded URL; stub
      // it so the social-proof line resolves (frontend/landing-page degrades gracefully if not).
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The landing page showcases the product and feature highlights', ({
    when,
    then,
    and,
  }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The landing page still renders when the league count endpoint fails', ({
    when,
    then,
  }) => {
    when(
      'I open the landing page with the counts endpoint unavailable',
      async () => {
        // frontend/landing-page: the league-count figure must degrade gracefully (the pill hides)
        // without blocking the rest of the page from rendering.
        server.use(
          http.get('https://api.leagueql.com/counts', () =>
            HttpResponse.error(),
          ),
        );
        await renderRoute(<LeagueQLLanding />, { route: '/' });
      },
    );
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The landing page FAQ starts collapsed', ({ when, then, and }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I do not see "(.*)"$/, (text) => {
      expect(screen.queryAllByText(text)).toHaveLength(0);
    });
  });

  test('Expanding a landing page FAQ question reveals its answer', ({
    when,
    and,
    then,
  }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    and(/^I expand the FAQ question "(.*)"$/, async (question) => {
      await userEvent.click(screen.getByRole('button', { name: question }));
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
  });

  test('The landing page FAQ states the manual refresh limit', ({
    when,
    and,
    then,
  }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    and(/^I expand the FAQ question "(.*)"$/, async (question) => {
      await userEvent.click(screen.getByRole('button', { name: question }));
    });
    then(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I do not see text containing "(.*)"$/, (text) => {
      expect(screen.queryAllByText(text, { exact: false })).toHaveLength(0);
    });
  });

  test('The Works with strip shows Yahoo without a Beta badge', ({
    when,
    then,
    and,
  }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I do not see "(.*)"$/, (text) => {
      expect(screen.queryAllByText(text)).toHaveLength(0);
    });
  });

  test('The Works with strip links to the feature request board', ({
    when,
    then,
  }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    then(/^the "(.*)" link points to "(.*)"$/, async (name, href) => {
      expect(await screen.findByRole('link', { name })).toHaveAttribute(
        'href',
        href,
      );
    });
  });

  test('The docs page renders', ({ when, then, and }) => {
    when('I open the docs page', async () => {
      await renderRoute(<InstructionsPage />, { route: '/docs' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The docs page documents connecting a Yahoo league', ({
    when,
    then,
  }) => {
    when('I open the docs page', async () => {
      await renderRoute(<InstructionsPage />, { route: '/docs' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The docs page says Yahoo leagues refresh automatically', ({
    when,
    then,
    and,
  }) => {
    when('I open the docs page', async () => {
      await renderRoute(<InstructionsPage />, { route: '/docs' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I do not see "(.*)"$/, (text) => {
      expect(screen.queryAllByText(text, { exact: false })).toHaveLength(0);
    });
  });

  test('The privacy policy discloses Yahoo OAuth token storage', ({
    when,
    then,
  }) => {
    when('I open the privacy page', async () => {
      await renderRoute(<PrivacyPage />, { route: '/privacy' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The privacy policy discloses diagnostics, account data, and how deletion works', ({
    when,
    then,
    and,
  }) => {
    when('I open the privacy page', async () => {
      await renderRoute(<PrivacyPage />, { route: '/privacy' });
    });
    then(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
  });

  test('The extension privacy policy names the real autofill button', ({
    when,
    then,
    and,
  }) => {
    when('I open the extension privacy page', async () => {
      await renderRoute(<ExtensionPrivacyPage />, {
        route: '/extension-privacy',
      });
    });
    then(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I do not see text containing "(.*)"$/, (text) => {
      expect(screen.queryAllByText(text, { exact: false })).toHaveLength(0);
    });
  });

  test('The docs page documents ESPN refresh limits and shared cookie removal', ({
    when,
    then,
    and,
  }) => {
    when('I open the docs page', async () => {
      await renderRoute(<InstructionsPage />, { route: '/docs' });
    });
    then(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
  });

  test('The landing page FAQ explains unused league removal', ({
    when,
    and,
    then,
  }) => {
    when('I open the landing page', async () => {
      server.use(
        http.get('https://api.leagueql.com/counts', () =>
          HttpResponse.json({ leagueCount: 3 }),
        ),
      );
      await renderRoute(<LeagueQLLanding />, { route: '/' });
    });
    and(/^I expand the FAQ question "(.*)"$/, async (question) => {
      await userEvent.click(screen.getByRole('button', { name: question }));
    });
    then(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^the "(.*)" link points to "(.*)"$/, async (name, href) => {
      expect(await screen.findByRole('link', { name })).toHaveAttribute(
        'href',
        href,
      );
    });
  });

  test('The docs page documents unused league removal', ({
    when,
    then,
    and,
  }) => {
    when('I open the docs page', async () => {
      await renderRoute(<InstructionsPage />, { route: '/docs' });
    });
    then(
      /^the docs page lists "(.*)" as a section and in the table of contents$/,
      async (name) => {
        expect(
          await screen.findByRole('heading', { name, level: 3 }),
        ).toBeInTheDocument();
        expect(screen.getAllByRole('button', { name }).length).toBeGreaterThan(
          0,
        );
      },
    );
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
    and(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
  });

  test('The privacy policy discloses unused league retention', ({
    when,
    then,
  }) => {
    when('I open the privacy page', async () => {
      await renderRoute(<PrivacyPage />, { route: '/privacy' });
    });
    then(/^I see text containing "(.*)"$/, async (text) => {
      expect(
        (await screen.findAllByText(text, { exact: false })).length,
      ).toBeGreaterThan(0);
    });
  });

  test('The docs page no longer shows the FAQ', ({ when, then }) => {
    when('I open the docs page', async () => {
      await renderRoute(<InstructionsPage />, { route: '/docs' });
    });
    then(/^I do not see "(.*)"$/, (text) => {
      expect(screen.queryAllByText(text)).toHaveLength(0);
    });
  });

  test('The privacy policy page renders', ({ when, then }) => {
    when('I open the privacy page', async () => {
      await renderRoute(<PrivacyPage />, { route: '/privacy' });
    });
    then(/^I see the heading "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('The changelog page renders', ({ when, then, and }) => {
    when('I open the changelog page', async () => {
      await renderRoute(<ChangelogPage />, { route: '/changelog' });
    });
    then(/^I see the heading "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
    and(/^I see "(.*)"$/, async (text) => {
      expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
    });
  });

  test('A docs deep link scrolls to its section', ({ when, then }) => {
    const scrollSpy = vi.spyOn(Element.prototype, 'scrollIntoView');
    when(/^I open the docs page at "(.*)"$/, async (hash) => {
      await renderRoute(<InstructionsPage />, { route: `/docs${hash}` });
    });
    then(/^the "(.*)" section is scrolled into view$/, async (title) => {
      await screen.findAllByText(title);
      await waitFor(() => {
        const ids = (scrollSpy.mock.contexts as Element[]).map((el) => el.id);
        expect(ids).toContain('unused-league-removal');
      });
      scrollSpy.mockRestore();
    });
  });
});
