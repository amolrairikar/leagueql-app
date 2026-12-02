## 1. Resolver

- [x] 1.1 Factor the user-leagues enumeration and `renew`-chain iteration in `src/onboarder/yahoo_client.py` so the client and a new resolver share them
- [x] 1.2 Add `resolve_yahoo_canonical_league_id(league_id, owner_user_id)` returning the first `canonical_league_id` found via `LEAGUE_LOOKUP` (`PLATFORM#YAHOO`) along the `renew` chain, or `None`; raise the existing not-in-user's-leagues error and re-raise DynamoDB errors

## 2. Handler wiring

- [x] 2.1 In `src/onboarder/handler.py`, for Yahoo `ONBOARD` with no canonical ID and an owner id, call the resolver; on a hit set `is_new_season_refresh = True`, `request_type = "REFRESH"` and the canonical ID; on a miss fall through
- [x] 2.2 Map resolver failures: revoked/missing link → `YAHOO_AUTH`, HTTP errors via `classify_http_error`, others → `INTERNAL`, via `_record_failure`
- [x] 2.3 Confirm no API change is needed (unknown Yahoo `ONBOARD` already passes through) and that `REFRESH` of an unknown Yahoo ID still 404s

## 3. Tests

- [x] 3.1 Unit tests for the resolver (synthetic payloads only; no real renewed league is available until the 2027 season) in `tests/unit/onboarder/test_yahoo_client.py`: immediate prior hit, older-season hit, no hit, broken chain, entered ID not in user's leagues, DynamoDB error
- [x] 3.2 Unit tests in `tests/unit/onboarder/test_handler.py`: renewal hit takes the new-season-refresh path, miss mints a new canonical, owner mismatch ignored, error mappings (follow the no-top-level-src-import rule; verify with AWS env stripped)
- [x] 3.3 Behave component scenario in `tests/component/features/onboard_to_processed.feature` (+ steps): onboarding a renewed Yahoo season reuses the existing canonical, writes a new `LEAGUE_LOOKUP`, no second `METADATA`, `LEAGUE_COUNT` unchanged (run `uv run behave tests/component`)
- [x] 3.4 Confirm no frontend component test changes are needed (no UI-visible change)

## 4. Docs and validation

- [x] 4.1 Update `docs/db/dynamodb_spec.md` to note Yahoo `LEAGUE_LOOKUP` items can be created by renewal resolution
- [x] 4.2 Build test fixtures from the real Yahoo user-leagues payloads already used for the 2026 history walk (a prior-season league's `renew` pointer and `league_key` format), so resolver tests mirror the shape that is verified today; note in `design.md` that the renewed pre-draft case is fixture-only
- [x] 4.3 Leave the real-renewal verification (renewed pre-draft league's `renew`, week fields, empty-season fetch) as a deferred follow-up for when the 2027 league exists; do not block archive on it
- [x] 4.4 Run `uv run ruff check --fix .`, `uv run ruff format .`, unit + component tests, and `openspec validate --all`
