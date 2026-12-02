# league-onboarding Specification

## Purpose
Onboard a new ESPN or Sleeper fantasy-football league into LeagueQL for the first time. `POST /leagues?requestType=ONBOARD` validates the request, creates a `JOB_STATUS` tracking item, and asynchronously invokes the onboarder Lambda, which fetches all historical season data, uploads raw payloads to S3, and hands off to the data-processing pipeline that writes precomputed views. A successful onboard produces a canonical league ID (UUID) unifying the league across seasons and platforms, a `METADATA` item, a `LEAGUE_LOOKUP` per platform league ID, and an incremented `LEAGUE_COUNT`.

## Requirements

### Requirement: Onboard a new league
The API SHALL accept an `ONBOARD` request for a not-yet-onboarded league, create a `JOB_STATUS` item, invoke the onboarder Lambda, and return `201`.

#### Scenario: Valid new league
- **WHEN** `POST /leagues?requestType=ONBOARD` is called for a valid, not-yet-onboarded league
- **THEN** the API returns `201` with `{ detail, data: { correlation_id } }` and invokes the onboarder Lambda

#### Scenario: Already onboarded
- **WHEN** an `ONBOARD` is issued for a league ID already present in `LEAGUE_LOOKUP`
- **THEN** the API returns `200` "League already onboarded" and does not re-run the pipeline

#### Scenario: Invalid league ID format
- **WHEN** the `leagueId` does not match `^\d+$`
- **THEN** the API returns `422`

### Requirement: Resolve renewed Sleeper seasons to the existing canonical league
The onboarder SHALL walk the Sleeper `previous_league_id` chain and, when a renewed-season league ID resolves to an already-onboarded canonical league, reuse that canonical rather than minting a new one.

#### Scenario: Renewal resolves to an existing canonical
- **WHEN** an `ONBOARD` of a renewed Sleeper season (new league ID) resolves via its `previous_league_id` chain to an already-onboarded canonical league
- **THEN** a new `LEAGUE_LOOKUP` is written for the new league ID pointing at the existing canonical, no second `METADATA` is written (owner/members preserved), and `LEAGUE_COUNT` is not incremented

#### Scenario: Chain resolves nothing
- **WHEN** the `previous_league_id` chain resolves to no existing canonical league
- **THEN** a fresh canonical league ID and a new `METADATA` are minted

#### Scenario: Offseason renewal not yet started
- **WHEN** a renewed Sleeper season of an already-onboarded league has not started yet
- **THEN** it is a no-op success that registers the new league ID as a **pending** `LEAGUE_LOOKUP` (mapped to the existing canonical, `pending_season` marker, no `seasons`) rather than failing with `NOT_STARTED`

### Requirement: Sleeper chain terminator handling
The onboarder SHALL terminate the `previous_league_id` chain walk at the founding season for both terminator forms and never issue a fetch for league `None`.

#### Scenario: String and null terminators
- **WHEN** the chain reaches a `previous_league_id` of the string `"0"` or JSON `null` (`None`), or any other falsy value
- **THEN** the walk terminates and no request is made for league `None`

### Requirement: Exclude not-yet-started Sleeper seasons
The onboarder SHALL exclude Sleeper seasons whose `status` is `pre_draft` or `drafting` from the onboarded season list, and SHALL fail a brand-new onboard whose only season is not-yet-started.

#### Scenario: Preseason season excluded
- **WHEN** a Sleeper season has `status` of `pre_draft` or `drafting`
- **THEN** it produces no S3 payload, no processed views, and no dropdown entry

#### Scenario: New league with only a not-started season
- **WHEN** a brand-new Sleeper onboard's only season has not started
- **THEN** onboarding fails with a friendly `NOT_STARTED` message rather than writing empty records

### Requirement: Exclude not-yet-drafted ESPN seasons
The onboarder SHALL exclude an ESPN season whose draft has not occurred (`draftDetail.drafted` is `false`) from the onboarded season list, and SHALL fail a brand-new ESPN onboard whose only season has not drafted with the same `NOT_STARTED` outcome used for not-yet-started Sleeper seasons. Because an ESPN league's completed prior seasons are the only ones reported as `previousSeasons`, the not-yet-drafted season can only be the latest season.

#### Scenario: Preseason latest season excluded from a multi-season league
- **WHEN** an ESPN league has one or more completed prior seasons plus a latest season whose `draftDetail.drafted` is `false`
- **THEN** the prior seasons onboard normally and the not-yet-drafted latest season produces no S3 payload, no processed views, and no season-dropdown entry

#### Scenario: New ESPN league whose only season has not drafted
- **WHEN** a brand-new ESPN onboard's only season has `draftDetail.drafted` of `false`
- **THEN** onboarding fails with the friendly `NOT_STARTED` message (templated for ESPN) rather than writing empty records, and no `draft_picks` view is registered for the processor

### Requirement: Tolerate a null Sleeper playoff bracket
The onboarder SHALL treat a successful null `winners_bracket`/`losers_bracket` body as valid (empty), while treating a genuine bracket fetch failure as a failed API call for that season (per the resilient-season behavior).

#### Scenario: Null bracket body
- **WHEN** a season's `winners_bracket`/`losers_bracket` endpoint returns a JSON `null` body
- **THEN** onboarding succeeds and that season yields no `PLAYOFF_BRACKET#{season}` view

#### Scenario: Genuine bracket fetch failure
- **WHEN** the bracket fetch fails (timeout/connection error/4xx → exception, `data: None`)
- **THEN** that season is skipped (no S3 payload, no processed views, no `seasons`-set entry); the remaining seasons still onboard, and the onboard fails as a whole only if that season was the only one

### Requirement: Protect ESPN credentials
ESPN onboards SHALL require `season`, private ESPN leagues SHALL require `s2` + `swid`, and `s2`/`swid` values SHALL NOT appear in logs or persisted DynamoDB/S3 items.

#### Scenario: ESPN input requirements
- **WHEN** an ESPN league is onboarded
- **THEN** `season` is required, and a private ESPN league additionally requires `s2` + `swid`

#### Scenario: Credentials never persisted
- **WHEN** private ESPN cookies are supplied for onboarding
- **THEN** the `s2`/`swid` values appear in no log line and no persisted DynamoDB or S3 item

### Requirement: Fetch ESPN box scores from the seasons endpoint
The onboarder SHALL request each week of ESPN matchups for seasons 2018 and later from the
`seasons/{season}/segments/0/leagues/{league_id}` endpoint with the `mBoxscore` and
`mMatchupScore` views and that week's `scoringPeriodId`, so each matchup carries its teams'
weekly rosters. Other ESPN data types for seasons up to 2018, and all data types for seasons
before 2018, SHALL be requested from the `leagueHistory/{league_id}?seasonId={season}` endpoint.

#### Scenario: 2018 matchups include box scores
- **WHEN** an ESPN league with a 2018 season is onboarded
- **THEN** each 2018 per-week matchup request uses the `seasons/2018/segments/0` endpoint, and
  the 2018 matchups' box scores list each team's starters and bench

#### Scenario: Other 2018 data still uses league history
- **WHEN** an ESPN league with a 2018 season is onboarded
- **THEN** the 2018 users, settings, draft picks, and player scoring totals requests use the
  `leagueHistory` endpoint

#### Scenario: Pre-2018 matchups unchanged
- **WHEN** an ESPN league with a 2017 season is onboarded
- **THEN** each 2017 per-week matchup request uses the `leagueHistory` endpoint

### Requirement: Persist onboarded league data
On success the onboarder SHALL write the raw platform payloads to S3 and produce the canonical league artifacts, incrementing `LEAGUE_COUNT`.

#### Scenario: Successful onboard artifacts
- **WHEN** onboarding succeeds
- **THEN** a canonical league UUID, a `METADATA` item, a per-platform `LEAGUE_LOOKUP`, and all precomputed view items exist, and `LEAGUE_COUNT` is incremented by 1

#### Scenario: Raw payloads stored
- **WHEN** onboarding fetches platform data
- **THEN** the raw API payloads are written to S3 under `raw-api-data/{canonical_league_id}/`

### Requirement: Track job status
The API/onboarder SHALL create a `JOB_STATUS` item keyed by `correlation_id` and record failures on it.

#### Scenario: Job status created
- **WHEN** an onboard is triggered
- **THEN** a `JOB_STATUS` item keyed by `correlation_id` is created so the frontend can poll it

#### Scenario: Failure recorded
- **WHEN** onboarding fails for any reason (e.g. invalid ESPN credentials → `ESPN_AUTH`, platform unreachable, or every season failing to fetch)
- **THEN** the `JOB_STATUS` item is set to `status=FAILED` with a `failure_code`/`failure_reason` the frontend can surface

### Requirement: Dead-letter exhausted async invocations
When an async onboarder invocation exhausts its retries, the failed event SHALL be delivered to the onboarder dead-letter queue and raise an alarm rather than being dropped.

#### Scenario: Poison event exhausts retries
- **WHEN** an async onboarder invocation (`InvocationType="Event"`) exhausts Lambda's retries
- **THEN** the failed event is delivered to the onboarder DLQ (preserving the payload and `correlation_id`) and a CloudWatch alarm fires on DLQ depth > 0

### Requirement: Record the onboarding owner
The first `ONBOARD` SHALL record the onboarding Clerk user as the league owner and seed the `members` set; `REFRESH`/`MIGRATE` SHALL NOT overwrite it.

#### Scenario: Owner anchored on first onboard
- **WHEN** a league is onboarded for the first time
- **THEN** `owner_user_id` is set to the onboarding user and the `members` set is seeded, and later `REFRESH`/`MIGRATE` operations leave them unchanged

### Requirement: Onboard a Yahoo league
The API SHALL accept an `ONBOARD` request for a Yahoo league only when the requesting Clerk user
has a valid linked Yahoo account, and SHALL then create a `JOB_STATUS` item, invoke the onboarder
Lambda (carrying the owner's Clerk user id, no ESPN cookies), and return `201`. An unlinked caller
SHALL be told to link first rather than starting a job.

#### Scenario: Linked Yahoo onboard
- **WHEN** `POST /leagues?requestType=ONBOARD` with `platform=YAHOO` is called by a user with a
  valid Yahoo link for a not-yet-onboarded league
- **THEN** the API returns `201` with `{ detail, data: { correlation_id } }` and invokes the
  onboarder Lambda with the owner's Clerk user id and no `s2`/`swid`

#### Scenario: Unlinked Yahoo onboard
- **WHEN** a Yahoo `ONBOARD`/`REFRESH` is requested by a user with no valid Yahoo link
- **THEN** the API returns `403` with a "link your Yahoo account first" signal the frontend routes
  to the OAuth step, and no job is created

#### Scenario: Already onboarded Yahoo league
- **WHEN** a Yahoo `ONBOARD` is issued for a league id already present in `LEAGUE_LOOKUP`
- **THEN** the API returns `200` "League already onboarded" and does not re-run the pipeline

### Requirement: Obtain and refresh Yahoo credentials in the onboarder
The onboarder SHALL obtain a valid Yahoo access token for the onboarding owner's linked account
and refresh it as needed for the duration of a run (which can exceed the access token's lifetime),
and SHALL never write Yahoo access/refresh tokens to logs, DynamoDB view items, or S3 raw payloads.
Within a run it SHALL decrypt the owner's access token once and reuse it across its Yahoo requests,
including concurrent ones, re-resolving it only near expiry or after a `401`.
When the owner's Yahoo link is missing or its refresh token has been revoked, onboarding SHALL fail
with a `YAHOO_AUTH` re-link signal rather than a generic failure.

#### Scenario: Token refreshed mid-run
- **WHEN** the onboarder's Yahoo access token nears or reaches expiry during a multi-season fetch
- **THEN** it is transparently refreshed and the run continues without failing

#### Scenario: Revoked Yahoo link
- **WHEN** the onboarding owner's Yahoo refresh token has been revoked
- **THEN** the `JOB_STATUS` item is set to `FAILED` with a `YAHOO_AUTH` code the frontend surfaces
  as a reconnect prompt

#### Scenario: Tokens never persisted
- **WHEN** a Yahoo league is onboarded
- **THEN** no Yahoo access or refresh token value appears in any log line, DynamoDB item, or S3
  object

#### Scenario: One token resolution for the fan-out
- **WHEN** the onboarder fetches a Yahoo league's settings, standings, teams, draft, transactions, game weeks, and every weekly scoreboard concurrently
- **THEN** the owner's stored token is read and decrypted once for the whole fetch, not once per request

#### Scenario: Rejected token on one request
- **WHEN** one of those requests receives a `401`
- **THEN** the onboarder re-resolves the token once and retries that request a single time, and other in-flight requests do not each trigger their own re-resolution

### Requirement: Resolve the Yahoo league and its season history
Because Yahoo addresses a league by a season-specific `league_key` and issues a new numeric league
id each season, the onboarder SHALL resolve the entered numeric league id to the owner's Yahoo
`league_key` (verifying the owner belongs to that league) and SHALL walk the per-season `renew`
chain to onboard the full history under a single canonical league, mirroring the ESPN/Sleeper
whole-history behavior. A `REFRESH` SHALL fetch only the current season.

#### Scenario: Full history via the renew chain
- **WHEN** a Yahoo league with prior renewed seasons is onboarded
- **THEN** every season in the `renew` lineage is fetched and processed under one canonical league
  id, and `LEAGUE_COUNT` is incremented once

#### Scenario: League not owned by the caller
- **WHEN** the entered league id is not among the linked user's Yahoo leagues
- **THEN** onboarding fails with a not-found/authorization outcome rather than fetching another
  user's league

#### Scenario: Yahoo refresh fetches the current season only
- **WHEN** a Yahoo league is refreshed
- **THEN** only the current season's `league_key` is fetched and reprocessed

### Requirement: Resolve renewed Yahoo seasons to the existing canonical league
When a Yahoo `ONBOARD` carries a league ID not present in `LEAGUE_LOOKUP`, the onboarder SHALL walk that league's Yahoo `renew` chain using the onboarding owner's linked token and, when a prior season's league ID resolves to an already-onboarded canonical league, reuse that canonical rather than minting a new one. The existing canonical league's owner and members SHALL be preserved regardless of which user onboards the renewed season.

#### Scenario: Renewal resolves to an existing canonical
- **WHEN** a Yahoo `ONBOARD` of a renewed season (new league ID) has a `renew` chain whose prior season's league ID is already in `LEAGUE_LOOKUP`
- **THEN** the request is handled as a new-season refresh: only the new season is fetched and processed, a `LEAGUE_LOOKUP` is written for the new league ID pointing at the existing canonical, no second `METADATA` is written (owner/members preserved), and `LEAGUE_COUNT` is not incremented

#### Scenario: Resolved via an older season in the chain
- **WHEN** the renewed season's immediate prior league ID is not in `LEAGUE_LOOKUP` but an older season further along the `renew` chain is
- **THEN** the walk continues and resolves to that older season's canonical league

#### Scenario: Owner mismatch ignored
- **WHEN** the user onboarding the renewed season differs from the existing canonical league's owner
- **THEN** the renewal is still attached to the existing canonical league and its `METADATA` owner is unchanged

#### Scenario: Chain resolves nothing
- **WHEN** the `renew` chain is exhausted (no `renew` pointer, or the prior league is not among the user's Yahoo leagues) without any league ID found in `LEAGUE_LOOKUP`
- **THEN** a fresh canonical league ID and a new `METADATA` are minted and the full history is onboarded as today

#### Scenario: Entered league not in the user's Yahoo leagues
- **WHEN** the entered league ID is not among the linked user's Yahoo leagues
- **THEN** renewal resolution is skipped and onboarding fails exactly as it does without renewal resolution (the existing invalid-league outcome)

#### Scenario: Renewal resolution failure
- **WHEN** resolving the renewal fails because the owner's Yahoo link is missing or revoked, or a Yahoo/DynamoDB request errors
- **THEN** the job is recorded as `FAILED` (`YAHOO_AUTH` for a missing/revoked link, otherwise the classified upstream/internal code) and no canonical league is created

### Requirement: Parse Yahoo team, manager, and logo identities
The onboarder SHALL parse each team's identity, primary manager (owner id + display name), and
logo from the Yahoo `/teams` payload. Because Yahoo returns a collection either as a numeric-keyed
object (`{"0": {...}, "count": N}`, used for large collections like teams and roster players) or as
a plain list (`[{...}]`, used for small nested sub-collections like `managers` and `team_logos`),
the parsing SHALL handle both shapes so owner ids, display names, and logos populate. Each team's
primary-owner id SHALL be unique within the league: a team's manager `guid` SHALL be used when it
is real (not a masked value such as `--hidden--` or `--`, and not empty) and unique within the
league; otherwise that team's per-league `manager_id` SHALL be used. Each raw team row SHALL also
carry the real `guid` (null when masked or absent) and the Yahoo slot `manager_id` as separate
fields.

#### Scenario: Managers and logos parsed from list-shaped sub-collections
- **WHEN** a Yahoo `/teams` response returns each team's `managers` and `team_logos` as plain lists
- **THEN** each team's primary owner id, display name, and logo URL are populated (not null),
  and the derived member rows carry those owner ids

#### Scenario: Managers parsed from a numeric-keyed sub-collection
- **WHEN** a Yahoo sub-collection is instead returned as a numeric-keyed object
- **THEN** the same fields are parsed identically

#### Scenario: Masked or duplicate guids fall back to manager_id
- **WHEN** Yahoo returns a masked manager `guid` (e.g. `--hidden--`) or omits it for a team, or two
  teams in the same league report the same non-masked guid
- **THEN** each affected team's primary-owner id comes from its distinct per-league `manager_id`,
  so every team keeps a distinct owner and the correct manager name rather than collapsing onto
  the first, and a masked or absent guid is recorded as a null `guid` on the raw team row

#### Scenario: Distinct guids preserved for cross-season continuity
- **WHEN** a team's manager has a real guid that no other team in the league shares
- **THEN** that guid is used as the team's owner id, even if other teams in the league fall back
  to their `manager_id`, so that manager stays continuous across seasons

#### Scenario: Raw team row keeps guid and slot id separately
- **WHEN** a Yahoo season's teams are written to the raw season data
- **THEN** each team row carries `guid` (the real guid or null) and `slot_manager_id` (Yahoo's
  per-league `manager_id`) in addition to the resolved owner id

### Requirement: Persist the auto-refresh opt-in on onboard and refresh

When an onboard or refresh request carries an automatic-refresh opt-in choice, the onboarder SHALL
persist it as `auto_refresh_enabled` on the canonical league's `METADATA` item so the scheduled
refresh can honor it. The choice SHALL be preserved across a new-season refresh (it SHALL NOT be
reset when a renewed season is registered).

#### Scenario: Opt-in recorded on onboard

- **WHEN** an ESPN or Yahoo onboard/refresh request indicates the owner is enabling automatic refresh
- **THEN** the canonical league's `METADATA` `auto_refresh_enabled` is set to true

#### Scenario: Opt-out recorded on onboard

- **WHEN** an ESPN or Yahoo onboard/refresh request indicates automatic refresh is not enabled
- **THEN** the canonical league's `METADATA` `auto_refresh_enabled` is set to false

### Requirement: Store the owner's ESPN cookies when opting into auto-refresh

When an ESPN onboard or refresh opts into automatic refresh and completes successfully, the
onboarder SHALL store the owner's `SWID` and `espn_s2` cookies encrypted at rest so a later
scheduled refresh can reuse them, storing them only after the cookies have successfully fetched the
league's data.

#### Scenario: Cookies persisted after a successful opted-in ESPN onboard

- **WHEN** an ESPN onboard/refresh that opts into automatic refresh fetches the league successfully
- **THEN** the owner's ESPN cookies are stored encrypted for reuse by the scheduled refresh

#### Scenario: Cookies not persisted on failure

- **WHEN** an ESPN onboard/refresh that opts into automatic refresh fails to authenticate against ESPN
- **THEN** no ESPN cookies are stored

### Requirement: Use the owner's stored ESPN cookies for a scheduled refresh

When an ESPN refresh is invoked with an `owner_user_id` and no cookies (the scheduled-refresh path),
the onboarder SHALL fetch and decrypt that owner's stored ESPN cookies to perform the fetch, and
SHALL record the existing `ESPN_AUTH` failure (which does not page on-call) when the owner has no
stored cookies or the stored cookies no longer authenticate. When the stored cookies were rejected,
the onboarder SHALL also flag them as rejected (backend/espn-credential-storage), best-effort.

#### Scenario: Scheduled ESPN refresh uses stored cookies

- **WHEN** an ESPN refresh is invoked with an `owner_user_id` and no cookies in the request
- **THEN** the onboarder fetches and decrypts that owner's stored ESPN cookies and uses them to
  refresh the league

#### Scenario: Missing or expired stored cookies

- **WHEN** a scheduled ESPN refresh finds no stored cookies for the owner, or the stored cookies are
  rejected by ESPN
- **THEN** the refresh records an `ESPN_AUTH` failure without paging on-call

#### Scenario: Rejected stored cookies flagged for the owner

- **WHEN** a scheduled ESPN refresh's stored cookies are rejected by ESPN (the season lookup or every
  data fetch returns `401`/`403`)
- **THEN** the onboarder marks the owner's stored credentials with `auth_failed_at`, and a failure to
  write that mark is logged without changing the recorded `ESPN_AUTH` failure

#### Scenario: User-supplied cookies are never flagged

- **WHEN** an ESPN onboard or refresh that supplied cookies in the request is rejected by ESPN
- **THEN** the stored credentials are not marked

### Requirement: Onboard seasons resiliently
The onboarder SHALL onboard every season whose API calls all succeeded and SHALL skip a
season for which any API call failed (fetch exception, timeout, connection error, or
`4xx`/`5xx`), rather than failing the whole onboard. It SHALL fail the onboard as a whole
only when **every** season failed. A skipped season SHALL produce no S3 payload, no
processed views, and no entry in the league's recorded `seasons` set — as if it had not
been requested. This applies to all platforms (ESPN, Sleeper, Yahoo). A `REFRESH`, which
fetches only the current season, therefore fails when that single season fails
(unchanged), because it is the all-seasons-failed case. When every season failed and every
failed request was rejected with `401`/`403`, an ESPN onboard or refresh SHALL record
`ESPN_AUTH` (which does not page on-call) instead of `UPSTREAM`.

#### Scenario: Mixed multi-season league onboards the accessible seasons
- **WHEN** a multi-season onboard fetches several seasons and one or more seasons have at
  least one failed API call while at least one other season's calls all succeed
- **THEN** the fully-successful seasons onboard normally (raw S3 payloads, processed
  views, `seasons`-set entries) and the failed seasons produce no S3 payload, no
  processed views, and no `seasons`-set entry, and the onboard returns success

#### Scenario: All seasons fail
- **WHEN** every season being onboarded has at least one failed API call and at least one
  failure was not a `401`/`403`
- **THEN** onboarding fails as a whole (the existing `UPSTREAM`/`502` outcome) and no
  `METADATA` item is written for the league

#### Scenario: All seasons rejected for auth
- **WHEN** every season of an ESPN onboard or refresh failed and every failed request returned
  `401`/`403`
- **THEN** the job records `ESPN_AUTH`, no on-call alert is published, and no `METADATA` item is
  written for the league

### Requirement: Fetch each Yahoo season's week calendar
Onboarding or refreshing a Yahoo league SHALL fetch the week calendar (each week's start and end
date) for every onboarded season, so the processor can place undated-by-week data such as
transactions into weeks.

#### Scenario: Week calendar fetched per season
- **WHEN** a Yahoo league with one or more onboarded seasons is onboarded or refreshed
- **THEN** a week calendar listing each week's number, start date, and end date is stored with
  every season's raw data

### Requirement: Defer Yahoo weekly lineups to the lineup backfill
Yahoo onboarding and refresh SHALL NOT fetch per-team weekly rosters or player points. After a
successful Yahoo onboard or refresh, the onboarder SHALL mark the onboarded (or refreshed) seasons
as lineup-pending on the league's metadata and SHALL queue a lineup backfill for the league
(`backend/yahoo-lineup-backfill`).

#### Scenario: Onboard makes only core requests
- **WHEN** a Yahoo league is onboarded
- **THEN** the onboarder fetches each season's settings, standings, teams, draft results,
  transactions, week calendar, and weekly scoreboards, and no per-team weekly roster requests

#### Scenario: Seasons marked lineup-pending and backfill queued
- **WHEN** a Yahoo onboard completes with seasons 2018 through 2026 onboarded
- **THEN** all of those seasons are lineup-pending on the league's metadata and a lineup backfill
  is queued for the league

#### Scenario: Refresh marks the refreshed season pending
- **WHEN** a Yahoo league's current season is refreshed
- **THEN** that season is lineup-pending and a lineup backfill is queued for the league

#### Scenario: Refresh re-queues failed seasons
- **WHEN** a Yahoo league with seasons in its failed lineup seasons is refreshed
- **THEN** those seasons move back to lineup-pending and are included in the queued backfill

#### Scenario: Queueing failure does not fail the onboard
- **WHEN** the backfill cannot be queued after a successful onboard
- **THEN** the onboard still completes successfully, and the seasons stay lineup-pending until a
  later refresh queues the backfill

#### Scenario: Matchups carry their status
- **WHEN** a Yahoo scoreboard week is fetched
- **THEN** each stored matchup records whether it is not started, in progress, or finished
