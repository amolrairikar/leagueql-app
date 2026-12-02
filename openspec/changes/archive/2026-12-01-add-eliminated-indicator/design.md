## Context

`projectStandings` in `compute-projection.ts` computes a `clinched` flag per row via `computeClinched`, a cheap wins-only check that works even when there are too many matchups to enumerate. The table renders a green `Check` for it. Elimination is currently only visible as 0% odds.

## Goals / Non-Goals

**Goals:** a red X for eliminated teams using the same cheap, record-based approach and the same visibility rules as clinched.

**Non-Goals:** changing odds, clinch scenarios, or `computeClinchScenarios`; backend changes.

## Decisions

- **Mirror `computeClinched`.** Add `computeEliminated(model, picks, projected)`. A team's max wins = projected wins + its remaining unpicked games. It is eliminated when the number of rivals with current projected wins strictly greater than that max is `>= numPlayoffTeams`. Strict comparison because same-record ties are decided by points-for, which keeps accruing.
- **Shared remaining-games map.** Extract the per-team remaining-games count from `computeClinched` into a helper used by both.
- **Row flag:** `eliminated: !inPlayoffs && anyRemaining && eliminated.has(id)`. Hidden once all games are picked, matching clinched. A team currently in the playoff seeds cannot be flagged, keeping the two indicators mutually exclusive.
- **Rendering:** lucide `X` icon, `text-red-600 dark:text-red-400`, `aria-label="Eliminated from playoff contention"`, placed beside the clinched check slot in the owner-name span.

## Risks / Trade-offs

- The wins-only check can miss eliminations that depend on head-to-head combinations; those teams show 0% odds without an X. Accepted: the indicator is conservative (never wrongly shows an X).
