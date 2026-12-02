import { describe, expect, it } from 'vitest';

import {
  buildPredictorModel,
  computeClinchScenarios,
  computePlayoffOdds,
  computeSeedProbabilities,
  projectStandings,
  recordEnteringWeek,
  totalPickableMatchups,
  type Picks,
  type PredictorModel,
} from '../compute-projection';

import type { LeagueSettingsItem, MatchupItem } from '@/components/api/types';

/** A matchup between two teams in a given week; 0-0 scores mean unplayed. */
function game(
  aId: string,
  bId: string,
  week: number,
  aScore = 0,
  bScore = 0,
  tier = 'NONE',
): MatchupItem {
  return {
    team_a_id: aId,
    team_a_display_name: `owner-${aId}`,
    team_a_team_name: `Team ${aId}`,
    team_a_team_logo: null,
    team_a_score: aScore,
    team_a_starters: [],
    team_a_bench: [],
    team_a_primary_owner_id: `pid-${aId}`,
    team_a_secondary_owner_id: null,
    team_b_id: bId,
    team_b_display_name: `owner-${bId}`,
    team_b_team_name: `Team ${bId}`,
    team_b_team_logo: null,
    team_b_score: bScore,
    team_b_starters: [],
    team_b_bench: [],
    team_b_primary_owner_id: `pid-${bId}`,
    team_b_secondary_owner_id: null,
    playoff_tier_type: tier,
    playoff_round: tier === 'NONE' ? null : 'Finals',
    winner: aScore >= bScore ? aId : bId,
    loser: aScore >= bScore ? bId : aId,
    week: String(week),
    season: '2024',
  };
}

function settings(
  overrides: Partial<LeagueSettingsItem> = {},
): LeagueSettingsItem {
  return {
    season: '2024',
    num_playoff_teams: 2,
    num_playoff_teams_assumed: false,
    playoff_week_start: 5,
    regular_season_weeks: 4,
    ...overrides,
  };
}

/**
 * A 4-team season: weeks 1-2 played, weeks 3-4 are unplayed (0-0) placeholders.
 * Baseline after wk1-2: t1 2-0 (pf 200), t3 1-1 (190), t2 1-1 (180), t4 0-2 (160).
 */
function liveMatchups(): MatchupItem[] {
  return [
    game('t1', 't2', 1, 100, 90),
    game('t3', 't4', 1, 100, 80),
    game('t1', 't3', 2, 100, 90),
    game('t2', 't4', 2, 100, 80),
    game('t1', 't2', 3),
    game('t3', 't4', 3),
    game('t1', 't3', 4),
    game('t2', 't4', 4),
  ];
}

describe('buildPredictorModel (live)', () => {
  it('makes only the unplayed regular-season weeks pickable', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    expect(model.weeks.map((w) => w.week)).toEqual([3, 4]);
    expect(totalPickableMatchups(model)).toBe(4);
    expect(model.hasPlayedPlayoffMatchup).toBe(false);
  });

  it('computes the baseline from played games only', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    expect(model.baseline.get('t1')).toEqual({
      wins: 2,
      losses: 0,
      ties: 0,
      pf: 200,
    });
    expect(model.baseline.get('t4')).toEqual({
      wins: 0,
      losses: 2,
      ties: 0,
      pf: 160,
    });
  });

  it('excludes played playoff games and never makes them pickable', () => {
    const matchups = [
      ...liveMatchups(),
      game('t1', 't2', 5, 120, 110, 'WINNERS_BRACKET'),
    ];
    const model = buildPredictorModel(matchups, settings(), 'live');
    expect(model.hasPlayedPlayoffMatchup).toBe(true);
    expect(model.weeks.map((w) => w.week)).toEqual([3, 4]);
    // The playoff game does not inflate anyone's projected record.
    const rows = projectStandings(model, {});
    expect(rows.find((r) => r.team.teamId === 't1')!.wins).toBe(2);
  });
});

describe('projectStandings', () => {
  it('seeds by wins then points-for with the playoff cutoff', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    const rows = projectStandings(model, {});
    // t2 and t3 both sit at 1-1 with 190 PF, so the team-id tiebreak orders t2 first.
    expect(rows.map((r) => r.team.teamId)).toEqual(['t1', 't2', 't3', 't4']);
    expect(rows[0]).toMatchObject({ seed: 1, inPlayoffs: true });
    expect(rows[1]).toMatchObject({ seed: 2, inPlayoffs: true });
    expect(rows[2].inPlayoffs).toBe(false);
  });

  it('re-sorts and reports movement when picks change the order', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    // t3 wins both remaining games (over t4 in wk3, over t1 in wk4) -> 3 wins,
    // climbing from seed 3 to the top seed and pushing t2 out of the top 2.
    const picks: Picks = { '3:1': 't3', '4:0': 't3' };
    const rows = projectStandings(model, picks);
    const t3 = rows.find((r) => r.team.teamId === 't3')!;
    expect(t3.seed).toBe(1);
    expect(t3.wins).toBe(3);
    expect(t3.movement).toBe(2); // baseline seed 3 -> projected seed 1
    const t2 = rows.find((r) => r.team.teamId === 't2')!;
    expect(t2.inPlayoffs).toBe(false);
    expect(t2.movement).toBeLessThan(0);
  });

  it('marks a team clinched only while games remain unpicked', () => {
    const matchups = [
      game('t1', 't2', 1, 100, 50),
      game('t1', 't3', 2, 100, 50),
      game('t1', 't2', 3, 100, 50),
      game('t1', 't3', 4, 100, 50),
      game('t1', 't2', 5, 100, 50),
      game('t2', 't3', 6), // the only unplayed (pickable) game
    ];
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 1, regular_season_weeks: 6 }),
      'live',
    );
    // t1 (5-0) cannot be caught by t2/t3 who can reach at most 2 wins.
    const before = projectStandings(model, {});
    expect(before.find((r) => r.team.teamId === 't1')!.clinched).toBe(true);
    // Once every game is picked, the clinched badge drops (standings are final).
    const after = projectStandings(model, { '6:0': 't2' });
    expect(after.find((r) => r.team.teamId === 't1')!.clinched).toBe(false);
  });
});

describe('projectStandings clinched flag and same-record ties', () => {
  it('does not mark a team clinched when a rival can only tie its wins', () => {
    const matchups = [
      game('t1', 't2', 1, 100, 50),
      game('t3', 't4', 1, 100, 50),
      game('t1', 't3', 2, 100, 50),
      game('t4', 't2', 2, 100, 50),
      game('t1', 't3', 3),
      game('t2', 't4', 3),
    ];
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 1, regular_season_weeks: 3 }),
      'live',
    );
    // t1 is 2-0; t3 and t4 (1-1) can each reach 2 wins and tie it, so the seat would
    // be decided by points-for — not secured by record alone.
    const rows = projectStandings(model, {});
    expect(rows.find((r) => r.team.teamId === 't1')!.clinched).toBe(false);
  });
});

describe('projectStandings eliminated flag', () => {
  // t1 and t2 are 2-0, t3 and t4 are 0-2; 2 playoff spots; week 3 unplayed.
  const matchups = () => [
    game('t1', 't3', 1, 100, 50),
    game('t2', 't4', 1, 100, 50),
    game('t1', 't4', 2, 100, 50),
    game('t2', 't3', 2, 100, 50),
    game('t1', 't2', 3),
    game('t3', 't4', 3),
  ];
  const build = () =>
    buildPredictorModel(
      matchups(),
      settings({ num_playoff_teams: 2, regular_season_weeks: 3 }),
      'live',
    );

  it('marks teams eliminated only while games remain unpicked', () => {
    const model = build();
    const before = projectStandings(model, {});
    for (const id of ['t3', 't4']) {
      const row = before.find((r) => r.team.teamId === id)!;
      expect(row.eliminated).toBe(true);
      expect(row.clinched).toBe(false);
    }
    for (const id of ['t1', 't2']) {
      const row = before.find((r) => r.team.teamId === id)!;
      expect(row.eliminated).toBe(false);
      expect(row.clinched).toBe(true);
    }
    const after = projectStandings(model, { '3:0': 't1', '3:1': 't3' });
    expect(after.every((r) => !r.eliminated && !r.clinched)).toBe(true);
  });

  it('does not eliminate a team when a rival can only tie its best case', () => {
    // t1 2-0; t2 1-1, t3 1-1, t4 0-2. One playoff spot. t3 can reach 2 wins and only
    // tie t1's 2 wins, so the seat would come down to points-for.
    const model = buildPredictorModel(
      [
        game('t1', 't2', 1, 100, 50),
        game('t3', 't4', 1, 100, 50),
        game('t1', 't4', 2, 100, 50),
        game('t2', 't3', 2, 100, 50),
        game('t1', 't3', 3),
        game('t2', 't4', 3),
      ],
      settings({ num_playoff_teams: 1, regular_season_weeks: 3 }),
      'live',
    );
    const rows = projectStandings(model, {});
    expect(rows.find((r) => r.team.teamId === 't2')!.eliminated).toBe(false);
  });
});

describe('recordEnteringWeek', () => {
  it('includes earlier-week picks but not the current week', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    const picks: Picks = { '3:0': 't2', '4:1': 't2' };
    // Entering week 3, t2 has only its baseline 1-1.
    expect(recordEnteringWeek(model, 't2', 3, picks)).toMatchObject({
      wins: 1,
      losses: 1,
    });
    // Entering week 4, t2's week-3 win is included -> 2-1.
    expect(recordEnteringWeek(model, 't2', 4, picks)).toMatchObject({
      wins: 2,
      losses: 1,
    });
  });
});

describe('buildPredictorModel (replay)', () => {
  it('replays the last three regular-season weeks over a completed season', () => {
    const completed: MatchupItem[] = [];
    // 5 fully-played weeks, t1 wins everything.
    for (let week = 1; week <= 5; week++) {
      completed.push(game('t1', 't2', week, 100, 50));
      completed.push(game('t3', 't4', week, 90, 80));
    }
    const model = buildPredictorModel(
      completed,
      settings({ regular_season_weeks: 5, playoff_week_start: 6 }),
      'replay',
    );
    expect(model.weeks.map((w) => w.week)).toEqual([3, 4, 5]);
    // Baseline is only weeks 1-2, so t1 has 2 wins entering the window (not 5).
    expect(model.baseline.get('t1')!.wins).toBe(2);
  });
});

describe('computePlayoffOdds', () => {
  const sum = (odds: Map<string, number>) =>
    [...odds.values()].reduce((a, b) => a + b, 0);

  it('gives two otherwise-symmetric teams 50% each for one deciding game', () => {
    // One unplayed regular-season game, one playoff spot, no baseline edge.
    const model = buildPredictorModel(
      [game('t1', 't2', 1)],
      settings({ num_playoff_teams: 1, regular_season_weeks: 1 }),
      'live',
    );
    const odds = computePlayoffOdds(model, {});
    expect(odds.get('t1')).toBeCloseTo(0.5, 10);
    expect(odds.get('t2')).toBeCloseTo(0.5, 10);
  });

  it('reads 100% for a clinched team and 0% for eliminated teams', () => {
    const matchups = [
      game('t1', 't2', 1, 100, 50),
      game('t1', 't3', 2, 100, 50),
      game('t1', 't2', 3, 100, 50),
      game('t1', 't3', 4, 100, 50),
      game('t1', 't2', 5, 100, 50),
      game('t2', 't3', 6), // the only unplayed (pickable) game
    ];
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 1, regular_season_weeks: 6 }),
      'live',
    );
    const odds = computePlayoffOdds(model, {});
    expect(odds.get('t1')).toBe(1); // 5-0, cannot be caught
    expect(odds.get('t2')).toBe(0);
    expect(odds.get('t3')).toBe(0);
  });

  it('reads exactly 100% (no float residue) for a clinched team amid weighted games', () => {
    // 8 teams, 6 spots. t1 is 9-0 so it cannot miss with 3 games left. Uneven
    // scores give non-dyadic win weights, which accumulate float noise.
    const ids = ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8'];
    const matchups: MatchupItem[] = [];
    for (let w = 1; w <= 12; w++) {
      const opp = ids[1 + (w % 7)];
      const played = w <= 9;
      matchups.push(
        played ? game('t1', opp, w, 120 + w, 90 + w) : game('t1', opp, w),
      );
      const rest = ids.slice(1).filter((x) => x !== opp);
      for (let i = 0; i < 6; i += 2)
        matchups.push(
          played
            ? game(rest[i], rest[i + 1], w, 100 + w * 3 + i, 80 + w * 7 + i * 5)
            : game(rest[i], rest[i + 1], w),
        );
    }
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 6, regular_season_weeks: 12 }),
      'live',
    );
    expect(computePlayoffOdds(model, {}).get('t1')).toBe(1);
  });

  it('always keeps exactly num_playoff_teams worth of odds in play', () => {
    // Every outcome seats exactly N teams, so the odds sum to N regardless.
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    expect(sum(computePlayoffOdds(model, {}))).toBeCloseTo(2, 10);
  });

  it('is conditional on picks: locking in a team lifts it to 100%', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    const base = computePlayoffOdds(model, {});
    // t1 is 2-0 but not yet clinched (t2 and t3 can each reach 3 wins).
    expect(base.get('t1')!).toBeLessThan(1);
    expect(base.get('t1')!).toBeGreaterThan(0.5);
    // Win both remaining games and t1 is locked into the top seed.
    const picks: Picks = { '3:0': 't1', '4:0': 't1' };
    expect(computePlayoffOdds(model, picks).get('t1')).toBe(1);
  });

  it('is deterministic (0/1) once every matchup is picked', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    const picks: Picks = {
      '3:0': 't1',
      '3:1': 't3',
      '4:0': 't1',
      '4:1': 't2',
    };
    const odds = computePlayoffOdds(model, picks);
    for (const v of odds.values()) expect(v === 0 || v === 1).toBe(true);
    expect(sum(odds)).toBeCloseTo(2, 10);
  });

  it('falls back to seeded sampling for a large outcome space', () => {
    // 6 teams over 8 unplayed weeks = 24 free matchups (> the exact cap),
    // forcing the Monte Carlo path.
    const teams = ['t1', 't2', 't3', 't4', 't5', 't6'];
    const matchups: MatchupItem[] = [];
    for (let week = 1; week <= 8; week++) {
      matchups.push(game(teams[0], teams[1], week));
      matchups.push(game(teams[2], teams[3], week));
      matchups.push(game(teams[4], teams[5], week));
    }
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 4, regular_season_weeks: 8 }),
      'live',
    );
    expect(totalPickableMatchups(model)).toBe(24);
    const first = computePlayoffOdds(model, {});
    const second = computePlayoffOdds(model, {});
    // Seeded RNG => identical results across runs.
    expect([...second.entries()]).toEqual([...first.entries()]);
    // Sampled or not, odds stay in range and sum to the number of seeds.
    for (const v of first.values()) {
      expect(v).toBeGreaterThanOrEqual(0);
      expect(v).toBeLessThanOrEqual(1);
    }
    expect(sum(first)).toBeCloseTo(4, 10);
  });
});

describe('computeSeedProbabilities', () => {
  it('gives an exact per-seed distribution for a single deciding game', () => {
    // A vs B decides seeds 1 and 2; C is locked into last. Two equally likely
    // outcomes: A wins (A1 B2 C3) or B wins (B1 A2 C3).
    const model = mkModel(
      [
        { id: 'A', wins: 1, pf: 300 },
        { id: 'B', wins: 1, pf: 200 },
        { id: 'C', wins: 0, pf: 100 },
      ],
      [{ week: 1, games: [['A', 'B']] }],
      2,
    );
    const probs = computeSeedProbabilities(model, {});
    expect(probs.get('A')).toEqual([0.5, 0.5, 0]);
    expect(probs.get('B')).toEqual([0.5, 0.5, 0]);
    expect(probs.get('C')).toEqual([0, 0, 1]);
  });

  it('breaks equal records by fixed points-for when no games remain', () => {
    // No free games: one deterministic seeding, ordered by points-for.
    const model = mkModel(
      [
        { id: 'A', wins: 2, pf: 300 },
        { id: 'B', wins: 2, pf: 200 },
      ],
      [],
      1,
    );
    const probs = computeSeedProbabilities(model, {});
    expect(probs.get('A')).toEqual([1, 0]);
    expect(probs.get('B')).toEqual([0, 1]);
  });

  it('yields distributions that sum to 1 for every team', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    const probs = computeSeedProbabilities(model, {});
    for (const dist of probs.values()) {
      expect(dist.reduce((a, b) => a + b, 0)).toBeCloseTo(1, 10);
    }
  });

  it('agrees with computePlayoffOdds: top-N seeds sum to the playoff odds', () => {
    const model = buildPredictorModel(liveMatchups(), settings(), 'live');
    const picks: Picks = { '3:1': 't3' };
    const probs = computeSeedProbabilities(model, picks);
    const odds = computePlayoffOdds(model, picks);
    for (const [id, dist] of probs) {
      const topN = dist
        .slice(0, model.numPlayoffTeams)
        .reduce((a, b) => a + b, 0);
      expect(topN).toBeCloseTo(odds.get(id)!, 10);
    }
  });

  it('estimates distributions by seeded sampling for a large outcome space', () => {
    // 6 teams over 8 unplayed weeks = 24 free matchups (> the exact cap).
    const teams = ['t1', 't2', 't3', 't4', 't5', 't6'];
    const matchups: MatchupItem[] = [];
    for (let week = 1; week <= 8; week++) {
      matchups.push(game(teams[0], teams[1], week));
      matchups.push(game(teams[2], teams[3], week));
      matchups.push(game(teams[4], teams[5], week));
    }
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 4, regular_season_weeks: 8 }),
      'live',
    );
    expect(totalPickableMatchups(model)).toBe(24);
    const first = computeSeedProbabilities(model, {});
    const second = computeSeedProbabilities(model, {});
    // Seeded RNG => identical results across runs.
    for (const id of teams) expect(second.get(id)).toEqual(first.get(id));
    // Sampled distributions stay in range and (approximately) normalize.
    for (const dist of first.values()) {
      for (const p of dist) {
        expect(p).toBeGreaterThanOrEqual(0);
        expect(p).toBeLessThanOrEqual(1);
      }
      expect(dist.reduce((a, b) => a + b, 0)).toBeCloseTo(1, 10);
    }
  });
});

describe('scoring-distribution-weighted odds', () => {
  const sum = (odds: Map<string, number>) =>
    [...odds.values()].reduce((a, b) => a + b, 0);

  it('favors the stronger-scoring team in a lone deciding game', () => {
    // A and B both enter 3-0 (only C/D between them); the single unplayed A-vs-B
    // game decides the one playoff seat. A scores ~102 (σ≈7), B ~98 (σ≈7), so A is
    // favored above 50% rather than an even split. C/D are 0-3 and never contend.
    const matchups: MatchupItem[] = [
      game('A', 'C', 1, 95, 60),
      game('B', 'D', 1, 91, 55),
      game('A', 'D', 2, 102, 60),
      game('B', 'C', 2, 98, 58),
      game('A', 'C', 3, 109, 60),
      game('B', 'D', 3, 105, 57),
      game('A', 'B', 4), // the deciding game
      game('C', 'D', 4),
    ];
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 1, regular_season_weeks: 4 }),
      'live',
    );
    const odds = computePlayoffOdds(model, {});
    expect(odds.get('A')!).toBeGreaterThan(0.5);
    expect(odds.get('B')!).toBeLessThan(0.5);
    expect(odds.get('A')!).toBeGreaterThan(odds.get('B')!);
    // Only one seat is contested, so the two odds still sum to num_playoff_teams.
    expect(sum(odds)).toBeCloseTo(1, 10);
    expect(odds.get('C')!).toBeCloseTo(0, 10);
    expect(odds.get('D')!).toBeCloseTo(0, 10);
  });

  it('treats matchups as 50/50 when there is no scoring history', () => {
    // No played games => no scoring distributions => the fallback coin flip, so a
    // lone deciding game splits the single seat evenly (matches the old behavior).
    const model = buildPredictorModel(
      [game('t1', 't2', 1)],
      settings({ num_playoff_teams: 1, regular_season_weeks: 1 }),
      'live',
    );
    expect(model.teamScoring).toBeUndefined();
    const probs = computeSeedProbabilities(model, {});
    expect(probs.get('t1')).toEqual([0.5, 0.5]);
    expect(probs.get('t2')).toEqual([0.5, 0.5]);
  });

  it('falls back to the league-wide sigma when a team has too few games', () => {
    // A and B each have only two played games with identical scores, so their own
    // standard deviation is 0. Without the league-wide fallback the combined spread
    // would be 0 and the odds would collapse to an even split; with it, A's higher
    // mean makes it the favorite while staying strictly between 0 and 1.
    const matchups: MatchupItem[] = [
      game('A', 'C', 1, 100, 60),
      game('B', 'D', 1, 90, 50),
      game('A', 'C', 2, 100, 80),
      game('B', 'D', 2, 90, 70),
      game('A', 'B', 3), // deciding game
      game('C', 'D', 3),
    ];
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 1, regular_season_weeks: 3 }),
      'live',
    );
    // Two games each => own sigma is ignored in favor of the league-wide sigma.
    expect(model.teamScoring!.get('A')!.games).toBe(2);
    const oddsA = computePlayoffOdds(model, {}).get('A')!;
    expect(oddsA).toBeGreaterThan(0.5);
    expect(oddsA).toBeLessThan(1);
    // Not the degenerate coin flip a zero combined spread would have produced.
    expect(oddsA).not.toBeCloseTo(0.5, 2);
  });

  it('is deterministic under weighted sampling for a large outcome space', () => {
    // 6 teams, weeks 1-2 played (establishing distinct distributions), weeks 3-10
    // unplayed = 24 free matchups (> the exact cap), forcing weighted Monte Carlo.
    const pairs: [string, string][] = [
      ['t1', 't2'],
      ['t3', 't4'],
      ['t5', 't6'],
    ];
    const matchups: MatchupItem[] = [];
    for (let week = 1; week <= 10; week++) {
      pairs.forEach(([a, b], p) => {
        if (week <= 2) {
          // Distinct per-team scores so win probabilities are not all 0.5.
          matchups.push(game(a, b, week, 100 + p * 6 + week, 80 + p * 4));
        } else {
          matchups.push(game(a, b, week));
        }
      });
    }
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 4, regular_season_weeks: 10 }),
      'live',
    );
    expect(totalPickableMatchups(model)).toBe(24);
    expect(model.teamScoring).toBeDefined();
    const first = computeSeedProbabilities(model, {});
    const second = computeSeedProbabilities(model, {});
    for (const id of ['t1', 't2', 't3', 't4', 't5', 't6']) {
      expect(second.get(id)).toEqual(first.get(id)); // seeded RNG => identical
    }
    for (const dist of first.values()) {
      for (const p of dist) {
        expect(p).toBeGreaterThanOrEqual(0);
        expect(p).toBeLessThanOrEqual(1);
      }
      expect(dist.reduce((a, b) => a + b, 0)).toBeCloseTo(1, 10);
    }
  });
});

describe('settings fallbacks', () => {
  it('defaults to 6 assumed playoff teams when settings are absent', () => {
    const model = buildPredictorModel(liveMatchups(), null, 'live');
    expect(model.numPlayoffTeams).toBe(6);
    expect(model.numPlayoffTeamsAssumed).toBe(true);
  });
});

/** Build a PredictorModel directly, to control win totals and points-for exactly. */
function mkModel(
  teams: { id: string; wins: number; pf: number }[],
  weeks: { week: number; games: [string, string][] }[],
  numPlayoffTeams: number,
): PredictorModel {
  return {
    teams: new Map(
      teams.map((t) => [
        t.id,
        {
          teamId: t.id,
          ownerUsername: `owner-${t.id}`,
          teamName: t.id,
          teamLogo: null,
        },
      ]),
    ),
    baseline: new Map(
      teams.map((t) => [t.id, { wins: t.wins, losses: 0, ties: 0, pf: t.pf }]),
    ),
    weeks: weeks.map((w) => ({
      week: w.week,
      matchups: w.games.map(([a, b], i) => ({
        key: `${w.week}:${i}`,
        week: w.week,
        teamAId: a,
        teamBId: b,
      })),
    })),
    numPlayoffTeams,
    numPlayoffTeamsAssumed: false,
    regularSeasonWeeks: Math.max(...weeks.map((w) => w.week)),
    hasPlayedPlayoffMatchup: false,
  };
}

describe('computeClinchScenarios', () => {
  // Verified final-week cluster (see scratchpad/rigorous.mjs): top 6 of 10.
  // Sharks/Foxes/Bears clinch by record; Colts/Mules/Newts are out by record; the
  // four 8-5 teams each "win & in" with a loss-branch points-for tiebreak.
  const clusterModel = () =>
    mkModel(
      [
        { id: 'Sharks', wins: 12, pf: 1720 },
        { id: 'Foxes', wins: 11, pf: 1665 },
        { id: 'Bears', wins: 10, pf: 1600 },
        { id: 'Wolves', wins: 8, pf: 1540 },
        { id: 'Hawks', wins: 8, pf: 1525 },
        { id: 'Rams', wins: 8, pf: 1510 },
        { id: 'Owls', wins: 8, pf: 1500 },
        { id: 'Colts', wins: 6, pf: 1450 },
        { id: 'Mules', wins: 4, pf: 1370 },
        { id: 'Newts', wins: 3, pf: 1300 },
      ],
      [
        {
          week: 14,
          games: [
            ['Sharks', 'Newts'],
            ['Foxes', 'Mules'],
            ['Bears', 'Colts'],
            ['Wolves', 'Hawks'],
            ['Rams', 'Owls'],
          ],
        },
      ],
      6,
    );

  it('lists only contending teams; clinched and eliminated are excluded', () => {
    const res = computeClinchScenarios(clusterModel(), {})!;
    expect(res).not.toBeNull();
    expect(res.scenarios.map((s) => s.team.teamId)).toEqual([
      'Wolves',
      'Hawks',
      'Rams',
      'Owls',
    ]);
    expect(res.scenarios.every((s) => s.category === 'win-and-in')).toBe(true);
  });

  it('attaches the points-for margin for a loss-branch tie', () => {
    const res = computeClinchScenarios(clusterModel(), {})!;
    const wolves = res.scenarios.find((s) => s.team.teamId === 'Wolves')!;
    expect(wolves.opponent!.teamId).toBe('Hawks');
    expect(wolves.tieMargins.map((m) => [m.rival.teamId, m.gap])).toEqual([
      ['Rams', 30],
      ['Owls', 40],
    ]);
    const owls = res.scenarios.find((s) => s.team.teamId === 'Owls')!;
    expect(owls.tieMargins.map((m) => [m.rival.teamId, m.gap])).toEqual([
      ['Wolves', -40],
      ['Hawks', -25],
    ]);
  });

  it('detects controls-its-own-destiny (win in, lose out) with no tie margin', () => {
    // top 2 of 4: A clinched, D eliminated, B vs C a play-in for seed 2.
    const model = mkModel(
      [
        { id: 'A', wins: 3, pf: 300 },
        { id: 'B', wins: 2, pf: 260 },
        { id: 'C', wins: 2, pf: 250 },
        { id: 'D', wins: 0, pf: 150 },
      ],
      [
        {
          week: 2,
          games: [
            ['A', 'D'],
            ['B', 'C'],
          ],
        },
      ],
      2,
    );
    const res = computeClinchScenarios(model, {})!;
    const ids = res.scenarios.map((s) => s.team.teamId);
    expect(ids).toContain('B');
    expect(ids).toContain('C');
    expect(ids).not.toContain('A'); // clinched by record
    expect(ids).not.toContain('D'); // eliminated
    const b = res.scenarios.find((s) => s.team.teamId === 'B')!;
    expect(b.category).toBe('controls-destiny');
    expect(b.tieMargins).toEqual([]);
  });

  it('detects must-win with the win-branch tiebreak margin', () => {
    // top 1 of 4: A/B/C each must win, and even a win only ties for the seat.
    const model = mkModel(
      [
        { id: 'A', wins: 2, pf: 250 },
        { id: 'B', wins: 2, pf: 240 },
        { id: 'C', wins: 2, pf: 230 },
        { id: 'D', wins: 1, pf: 200 },
      ],
      [
        {
          week: 2,
          games: [
            ['A', 'D'],
            ['B', 'C'],
          ],
        },
      ],
      1,
    );
    const res = computeClinchScenarios(model, {})!;
    const a = res.scenarios.find((s) => s.team.teamId === 'A')!;
    expect(a.category).toBe('must-win');
    expect(a.opponent!.teamId).toBe('D');
    expect(a.tieMargins.map((m) => [m.rival.teamId, m.gap])).toEqual([
      ['B', 10],
      ['C', 20],
    ]);
  });

  it('returns null when the outcome space is too large to enumerate', () => {
    const teams = ['t1', 't2', 't3', 't4', 't5', 't6'];
    const matchups: MatchupItem[] = [];
    for (let week = 1; week <= 8; week++) {
      matchups.push(game(teams[0], teams[1], week));
      matchups.push(game(teams[2], teams[3], week));
      matchups.push(game(teams[4], teams[5], week));
    }
    const model = buildPredictorModel(
      matchups,
      settings({ num_playoff_teams: 4, regular_season_weeks: 8 }),
      'live',
    );
    expect(computeClinchScenarios(model, {})).toBeNull();
  });

  it('returns null when nothing is decisive yet', () => {
    // 4 teams, top 2, two full weeks left, no baseline edge.
    const model = mkModel(
      [
        { id: 'A', wins: 0, pf: 0 },
        { id: 'B', wins: 0, pf: 0 },
        { id: 'C', wins: 0, pf: 0 },
        { id: 'D', wins: 0, pf: 0 },
      ],
      [
        {
          week: 1,
          games: [
            ['A', 'B'],
            ['C', 'D'],
          ],
        },
        {
          week: 2,
          games: [
            ['A', 'C'],
            ['B', 'D'],
          ],
        },
      ],
      2,
    );
    expect(computeClinchScenarios(model, {})).toBeNull();
  });

  it('is conditional on picks: a pick narrows who is still fighting', () => {
    const model = mkModel(
      [
        { id: 'A', wins: 2, pf: 250 },
        { id: 'B', wins: 2, pf: 240 },
        { id: 'C', wins: 2, pf: 230 },
        { id: 'D', wins: 1, pf: 200 },
      ],
      [
        {
          week: 2,
          games: [
            ['A', 'D'],
            ['B', 'C'],
          ],
        },
      ],
      1,
    );
    const before = computeClinchScenarios(model, {})!;
    expect(before.scenarios.map((s) => s.team.teamId).sort()).toEqual([
      'A',
      'B',
      'C',
    ]);
    // Lock in B over C: C's game is decided (and lost), so only A is still fighting,
    // now needing only to hold off B on the tiebreak.
    const after = computeClinchScenarios(model, { '2:1': 'B' })!;
    expect(after.scenarios.map((s) => s.team.teamId)).toEqual(['A']);
    const a = after.scenarios[0];
    expect(a.category).toBe('must-win');
    expect(a.tieMargins.map((m) => [m.rival.teamId, m.gap])).toEqual([
      ['B', 10],
    ]);
  });
});
