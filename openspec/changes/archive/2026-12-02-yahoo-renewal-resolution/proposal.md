# Proposal

## Why

Yahoo issues a brand-new numeric league ID every season. Onboarding a renewed Yahoo season (e.g. the 2027 league ID of a league already onboarded for 2026) currently mints a second canonical league: the ID isn't in `LEAGUE_LOOKUP`, only Sleeper has renewal resolution, and the Yahoo `renew` walk then re-fetches the entire history under a new canonical ID. The user ends up with a duplicate league (new `METADATA`, `LEAGUE_COUNT` +1), and scheduled auto-refresh keeps refreshing only the old season's ID. Sleeper already solves this; Yahoo should behave the same.

## What Changes

- On a Yahoo `ONBOARD` whose league ID is not in `LEAGUE_LOOKUP`, the onboarder walks the Yahoo `renew` chain (already present in the owner's NFL-leagues enumeration) and checks each prior season's `league_id` against `LEAGUE_LOOKUP` (`PLATFORM#YAHOO`).
- If a prior season resolves to an existing canonical league, the request is handled as a **new-season refresh**: a `LEAGUE_LOOKUP` is written for the new ID against the existing canonical, only the new season is fetched/processed, no second `METADATA` is written, and `LEAGUE_COUNT` is not incremented.
- Owner mismatch is intentionally ignored, matching Sleeper: the existing canonical league's owner/members are preserved regardless of who onboards the new season.
- If no chain member resolves, onboarding proceeds as a brand-new league exactly as today.
- No API change: the API already lets an `ONBOARD` through when `LEAGUE_LOOKUP` 404s.
- Out of scope: pending-renewal polling for not-yet-started Yahoo seasons, and heuristic (team/manager) matching when the `renew` chain is broken.

## Capabilities

### New Capabilities

### Modified Capabilities
- `backend/league-onboarding`: adds a requirement to resolve renewed Yahoo seasons to the existing canonical league (mirrors the Sleeper requirement).

## Impact

- `src/onboarder/yahoo_client.py` (renew-chain canonical resolver), `src/onboarder/handler.py` (invoke it for Yahoo, take the new-season-refresh path).
- Tests: onboarder unit tests (`test_yahoo_client.py`, `test_handler.py`), a Behave component scenario in `tests/component/features/onboard_to_processed.feature` (+ steps). No frontend or API/OpenAPI change expected (the API already returns `201` for an unknown ID; the existing "already onboarded" response is unchanged).
- Docs: `docs/db/dynamodb_spec.md` note that Yahoo `LEAGUE_LOOKUP` items may now also be created by renewal resolution. `scheduled-league-auto-refresh` needs no spec change (it already refreshes the most recent registered season per canonical league).
