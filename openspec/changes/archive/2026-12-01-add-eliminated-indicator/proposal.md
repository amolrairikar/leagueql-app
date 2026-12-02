## Why

The playoff race standings table marks teams that have clinched a playoff spot with a green checkmark, but gives no matching signal for teams that are mathematically out. Users must infer elimination from a 0% odds value. A red X makes the state obvious at a glance.

## What Changes

- Add an `eliminated` flag to each projected standings row.
- Show a red X next to the team name for eliminated teams, mirroring the green clinched checkmark.
- A team is eliminated when at least `num_playoff_teams` rivals already have strictly more wins than it can reach by winning all its remaining unpicked games (ties go to points-for, so a tie does not eliminate).
- The indicator is hidden once every game is picked, same as the clinched indicator.

## Capabilities

### New Capabilities
None.

### Modified Capabilities
- `frontend/playoff-race-predictor`: the cutoff-line requirement gains eliminated-indicator scenarios.

## Impact

- `frontend/src/features/playoff_race_predictor/compute-projection.ts` (`StandingRow`, new `computeEliminated`, `projectStandings`)
- `frontend/src/features/playoff_race_predictor/standings-table.tsx`
- Frontend unit and component tests for the feature
- No backend, API, or data model changes.
