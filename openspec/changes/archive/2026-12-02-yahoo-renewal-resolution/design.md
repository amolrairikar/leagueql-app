## Context

Sleeper renewals are resolved in `onboarder/handler.py` before the `OnboardingService` is built: `resolve_sleeper_canonical_league_id` walks `previous_league_id`, and a hit sets `is_new_season_refresh = True` and `request_type = "REFRESH"`, so the writer adds a `LEAGUE_LOOKUP` for the new ID to the existing canonical and skips `METADATA`/`LEAGUE_COUNT`. Yahoo has no equivalent: `YahooClient._resolve_seasons` enumerates the owner's NFL leagues (`/users;use_login=1/games;game_codes=nfl/leagues`), indexes them by `league_id` and `league_key`, and walks each league's `renew` pointer (`"{game_id}_{league_id}"`, the *prior* season) to collect history. It never consults `LEAGUE_LOOKUP`.

The API needs no change: `onboard_league` swallows the `LEAGUE_LOOKUP` 404 for `ONBOARD`, creates the `JOB_STATUS`, and invokes the onboarder with no canonical ID.

## Goals / Non-Goals

**Goals:**
- A renewed Yahoo season of an already-onboarded league attaches to the existing canonical league (no duplicate `METADATA`, no `LEAGUE_COUNT` bump, no full-history re-fetch).
- Reuse the Sleeper new-season-refresh write path unchanged.

**Non-Goals:**
- Pending-renewal polling for not-yet-started Yahoo seasons (Sleeper's `pending_season` mechanism).
- Heuristic matching on teams/managers when the `renew` chain is broken.
- Changing ownership semantics: owner mismatch is ignored, as for Sleeper.

## Decisions

1. **Resolve in the onboarder, not the API.** Walking `renew` needs the owner's Yahoo token and the league enumeration, both already available only in the onboarder. The API keeps passing unknown Yahoo `ONBOARD`s through.
2. **New `resolve_yahoo_canonical_league_id(league_id, owner_user_id)` in `yahoo_client.py`**, mirroring `resolve_sleeper_canonical_league_id`. It does one enumeration request, locates the entered league (same "not among the linked user's leagues" `ValueError` as today), then walks `renew` → `league_key` → league via `leagues_by_key`, doing a `LEAGUE_LOOKUP` `get_item` (`LEAGUE#{id}#PLATFORM#YAHOO`) per prior season and returning the first `canonical_league_id`. It reuses the existing `_parse_user_leagues` / `_renew_to_league_key` helpers (factored so the client and resolver share the enumeration + chain-iteration code). *Alternative considered:* constructing a `YahooClient` and reading its resolved seasons; rejected because the client resolves history eagerly and we need per-ID lookups, not a season list. *Cost:* the later `YahooClient` construction repeats the enumeration request (one extra GET); acceptable and keeps the service untouched.
3. **Hook in `handler.py` next to the Sleeper block**, for `platform == "YAHOO"`, `request_type == "ONBOARD"`, no `canonicalLeagueId`, and an `ownerUserId`. A hit sets `is_new_season_refresh = True`, `request_type = "REFRESH"` and the canonical ID, so `YahooClient(is_refresh=True)` fetches only the new season and the writer takes the existing new-season branch. A miss falls through to a brand-new league. `REFRESH` of an unknown Yahoo ID keeps returning `404` at the API (unchanged).
4. **Errors:** a missing/revoked Yahoo link during resolution maps to `YAHOO_AUTH`; HTTP/DynamoDB errors map via the existing `classify_http_error` / `INTERNAL`, recorded with `_record_failure`, matching the Sleeper resolver's handling. The entered-ID-not-in-user's-leagues case keeps its existing not-found outcome.
5. **Owner mismatch ignored** (user decision): the resolver does not compare the caller to `METADATA.owner_user_id`.
6. **Scheduled auto-refresh** needs no change: once the new ID has a `LEAGUE_LOOKUP`, `_most_recent_leagues` picks it as the newest season for the canonical league.

## Risks / Trade-offs

- **Not-yet-started season:** a pre-draft Yahoo league may have no usable weeks/standings; the refresh fetch could fail or write empty season data. Unverified against a real payload. No real renewed league exists until the 2027 season, so this is verified with synthetic fixtures only; confirming against a real 2027 league is a deferred follow-up that does not block this change. If it misbehaves then, handle it in a follow-up change (pending-renewal handling is explicitly out of scope).
- **`renew` shape unverified for the newest league** (tests only exercise it via a helper). It is the same field the 2026 history walk already depends on in production, so risk is low; the newest league's value is confirmed in the deferred follow-up.
- **Broken chain** (user not in prior league, deleted league) yields a duplicate canonical league as today. Accepted; no heuristic matching.
- **Shared-canonical hijack** by a non-owner who is in the same Yahoo league: accepted for parity with Sleeper.

## Migration Plan

No data migration; additive behavior. Existing duplicate canonical leagues created before this change are not merged.

## Open Questions

- Deferred until the 2027 league exists: confirm the real Yahoo payload for a renewed, pre-draft league (`renew` value, week fields) and the fetch behavior for not-yet-started seasons. Until then the behavior is covered by fixture-based unit and component tests built from the payload shape already exercised by the 2026 history walk.
