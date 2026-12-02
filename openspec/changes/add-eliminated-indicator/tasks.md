## 1. Computation

- [x] 1.1 Add `eliminated: boolean` to `StandingRow` in `compute-projection.ts`
- [x] 1.2 Extract a shared remaining-games-per-team helper from `computeClinched`
- [x] 1.3 Add `computeEliminated` and set `eliminated` in `projectStandings`

## 2. UI

- [x] 2.1 Render red `X` icon with aria-label in `standings-table.tsx`

## 3. Tests

- [x] 3.1 Unit tests in `compute-projection.test.ts` (eliminated, tie-only rival, all picked, mutual exclusion with clinched)
- [x] 3.2 Component scenarios + steps for clinched check and eliminated X in `playoff-race-predictor.feature` / `.steps.test.tsx`

## 4. Wrap-up

- [x] 4.1 Changelog entry skipped (optional; would require a version bump)
- [x] 4.2 Run `npm run format:fix`, `npm run lint`, `npm run build:ci`, vitest; `openspec validate --all`
