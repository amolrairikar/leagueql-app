"""Steps driving the onboarder -> processor component chain (backend/league-onboarding, backend/data-processing-pipeline).

The external platform API is mocked by replacing ``OnboardingService._build_client``
with a fake client that returns fixture raw data; everything downstream — the
DynamoDB/S3 writes, the synthesized S3 trigger, the processor, and the DuckDB
transforms — runs for real against the moto-backed stack.
"""

import json
import sys
import uuid
from unittest.mock import MagicMock, patch

import boto3
from behave import given, step, then, when
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError
from common_steps import get_item, load_fixture


class _FakeClient:
    """Stand-in for ESPNClient/SleeperClient returning canned fixture data."""

    def __init__(self, raw_data, pending_season=None, validate=False):
        self._raw = raw_data
        self._seasons = sorted({str(item["season"]) for item in raw_data})
        self._pending_season = pending_season
        # When True, fetch_all runs the real validate_api_results so a season with a
        # failed fetch (``data: None``) is dropped — exactly as the real clients do —
        # exercising the per-season resilience (backend/league-onboarding).
        self._validate = validate

    def get_seasons(self):
        return self._seasons

    def get_pending_season(self):
        return self._pending_season

    async def fetch_all(self):
        if self._validate:
            return sys.modules["onboarder.utils"].validate_api_results(self._raw)
        return self._raw


def _patch_build_client(context, raw_data, pending_season=None, validate=False):
    def _build(self, **kwargs):
        # Record how the client was built (e.g. is_refresh) for scenarios that assert on it.
        context.build_client_kwargs = kwargs
        return _FakeClient(raw_data, pending_season=pending_season, validate=validate)

    patcher = patch.object(
        context.onboarding_service_mod.OnboardingService, "_build_client", _build
    )
    patcher.start()
    context._patches.append(patcher)


def _run_onboarder(
    context,
    platform,
    league_id,
    request_type="ONBOARD",
    body_extra=None,
    event_extra=None,
):
    context.correlation_id = str(uuid.uuid4())
    body = {"leagueId": league_id, "platform": platform}
    if body_extra:
        body.update(body_extra)
    event = {
        "requestType": request_type,
        "correlation_id": context.correlation_id,
        "body": body,
        **(event_extra or {}),
    }
    if getattr(context, "canonical", None):
        event["canonicalLeagueId"] = context.canonical
    if getattr(context, "onboard_owner", None):
        event["ownerUserId"] = context.onboard_owner
    # The handler walks the Sleeper previous_league_id chain (a real HTTP call) for any
    # ONBOARD/REFRESH without a known canonical. Stub it so resolution is driven by the
    # scenario (``context.resolved_canonical``, default None = a brand-new league) instead
    # of hitting the network; the real chain walk is covered by unit tests.
    resolve_patch = patch.object(
        context.onboarder_handler,
        "resolve_sleeper_canonical_league_id",
        return_value=getattr(context, "resolved_canonical", None),
    )
    resolve_patch.start()
    context._patches.append(resolve_patch)
    # Same for a Yahoo ONBOARD's renew-chain walk (a real Yahoo + LEAGUE_LOOKUP lookup, covered
    # by unit tests); only an event carrying an owner id triggers it.
    yahoo_resolve_patch = patch.object(
        context.onboarder_handler,
        "resolve_yahoo_canonical_league_id",
        return_value=getattr(context, "resolved_yahoo_canonical", None),
    )
    yahoo_resolve_patch.start()
    context._patches.append(yahoo_resolve_patch)
    ctx = MagicMock(aws_request_id="req", function_name="onboarder-test")
    context.onboard_response = context.onboarder_handler.lambda_handler(event, ctx)
    parsed = json.loads(context.onboard_response["body"])
    if parsed.get("canonical_league_id"):
        context.canonical = parsed["canonical_league_id"]


@given("Sleeper player metadata and stats are cached in S3")
def step_seed_player_cache(context):
    context.s3.put_object(
        Bucket=context.bucket_name,
        Key="player-metadata/sleeper_nfl_players.json",
        Body=json.dumps(load_fixture("sleeper", "player_metadata.json")),
    )
    context.s3.put_object(
        Bucket=context.bucket_name,
        Key="player-stats/sleeper_nfl_player_stats.json",
        Body=json.dumps(load_fixture("sleeper", "player_stats.json")),
    )


@given("Yahoo player metadata and stats are cached in S3")
def step_seed_yahoo_player_cache(context):
    context.s3.put_object(
        Bucket=context.bucket_name,
        Key="player-metadata/yahoo_nfl_players.json",
        Body=json.dumps(load_fixture("yahoo", "player_metadata.json")),
    )
    context.s3.put_object(
        Bucket=context.bucket_name,
        Key="player-stats/yahoo_nfl_player_stats.json",
        Body=json.dumps(load_fixture("yahoo", "player_stats.json")),
    )


@given("Sleeper player metadata is cached in S3 with no player stats")
def step_seed_player_cache_no_stats(context):
    # A Sleeper league onboarded before its first games (e.g. a new season created in the
    # preseason) has player metadata but no accumulated stats yet, so the stats object is
    # empty. player_scoring_totals then computes to no rows — the empty-view guard must let
    # the processor build the remaining views (DRAFT included) instead of crashing.
    context.s3.put_object(
        Bucket=context.bucket_name,
        Key="player-metadata/sleeper_nfl_players.json",
        Body=json.dumps(load_fixture("sleeper", "player_metadata.json")),
    )
    context.s3.put_object(
        Bucket=context.bucket_name,
        Key="player-stats/sleeper_nfl_player_stats.json",
        Body=json.dumps({}),
    )


@when(
    'the onboarder runs an ONBOARD for "{platform}" league "{league_id}" '
    'with fixture "{fixture}"'
)
def step_onboard(context, platform, league_id, fixture):
    raw_data = load_fixture(*fixture.split("/"))
    _patch_build_client(context, raw_data)
    _run_onboarder(context, platform, league_id, "ONBOARD")


@when(
    'the onboarder runs an ONBOARD for "{platform}" league "{league_id}" '
    'with fixture "{fixture}" where season "{season}" fails'
)
def step_onboard_season_fails(context, platform, league_id, fixture, season):
    # Simulate a failed API call for one season by nulling one of its results' data —
    # exactly what fetch_one produces on a fetch error. The validating fake client then
    # drops that whole season while the fully-successful seasons still onboard.
    raw_data = load_fixture(*fixture.split("/"))
    for item in raw_data:
        if str(item["season"]) == season:
            item["data"] = None
            break
    _patch_build_client(context, raw_data, validate=True)
    _run_onboarder(context, platform, league_id, "ONBOARD")


@when(
    'the onboarder runs an ONBOARD for "{platform}" league "{league_id}" '
    'with fixture "{fixture}" where every season fails'
)
def step_onboard_all_seasons_fail(context, platform, league_id, fixture):
    # Every season has a failed API call, so validate_api_results raises and the whole
    # onboard fails (the existing UPSTREAM/502 path) with nothing written.
    raw_data = load_fixture(*fixture.split("/"))
    for item in raw_data:
        item["data"] = None
    _patch_build_client(context, raw_data, validate=True)
    _run_onboarder(context, platform, league_id, "ONBOARD")


@when(
    'the onboarder runs a REFRESH for "{platform}" league "{league_id}" '
    'with fixture "{fixture}"'
)
def step_refresh(context, platform, league_id, fixture):
    raw_data = load_fixture(*fixture.split("/"))
    _patch_build_client(context, raw_data)
    _run_onboarder(context, platform, league_id, "REFRESH")


@when(
    'the onboarder runs a backfill REFRESH for "{platform}" league "{league_id}" '
    'with fixture "{fixture}"'
)
def step_backfill_refresh(context, platform, league_id, fixture):
    # scripts/utility_scripts/backfill_leagues.py: a REFRESH with reprocessAll, so the processor
    # rebuilds every season from the raw files already in S3.
    raw_data = load_fixture(*fixture.split("/"))
    _patch_build_client(context, raw_data)
    _run_onboarder(
        context, platform, league_id, "REFRESH", event_extra={"reprocessAll": True}
    )


@when(
    'the onboarder runs a refetch-all backfill REFRESH for "{platform}" league '
    '"{league_id}" with fixture "{fixture}"'
)
def step_refetch_all_refresh(context, platform, league_id, fixture):
    # backfill_leagues.py --refetch-all: a REFRESH with refetchAll, so the platform client
    # resolves the league's full season history (backend/league-refresh).
    raw_data = load_fixture(*fixture.split("/"))
    _patch_build_client(context, raw_data)
    _run_onboarder(
        context, platform, league_id, "REFRESH", event_extra={"refetchAll": True}
    )


@then("the platform client was built to fetch the full season history")
def step_client_full_history(context):
    assert context.build_client_kwargs["is_refresh"] is False, (
        context.build_client_kwargs
    )


@then('raw season files exist in S3 for seasons "{seasons}"')
def step_raw_season_files(context, seasons):
    prefix = f"raw-api-data/{context.canonical}"
    expected = seasons.split(",")
    for season in expected:
        context.s3.head_object(
            Bucket=context.bucket_name, Key=f"{prefix}/{season}.json"
        )
    obj = context.s3.get_object(
        Bucket=context.bucket_name, Key=f"{prefix}/manifest.json"
    )
    manifest = json.loads(obj["Body"].read())
    assert all(season in next(iter(manifest.values())) for season in expected), manifest


@then("the manifest asks the processor to rebuild every season")
def step_manifest_reprocess_all(context):
    head = context.s3.head_object(
        Bucket=context.bucket_name,
        Key=f"raw-api-data/{context.canonical}/manifest.json",
    )
    assert head["Metadata"].get("reprocess_all") == "true", head["Metadata"]


@then("the default caller is still a member of the onboarded league")
def step_default_caller_still_member(context):
    item = get_item(context, f"LEAGUE#{context.canonical}", "METADATA")
    assert item, "METADATA missing"
    assert getattr(context, "default_user", "owner_user") in item.get("members", set())


@when("the onboarder fails to reach the platform")
def step_onboard_http_error(context):
    import requests

    def _boom(self, **kwargs):
        client = MagicMock()
        client.get_seasons.return_value = ["2024"]
        resp = MagicMock(status_code=401)
        error = requests.exceptions.HTTPError("401 Unauthorized")
        error.response = resp

        async def _fetch_all():
            raise error

        client.fetch_all.side_effect = _fetch_all
        return client

    patcher = patch.object(
        context.onboarding_service_mod.OnboardingService, "_build_client", _boom
    )
    patcher.start()
    context._patches.append(patcher)
    _run_onboarder(context, "ESPN", "555", "ONBOARD", {"season": "2024"})


@when(
    'the onboarder fails a MIGRATE destination fetch for league "{league_id}" '
    'canonical "{canonical}"'
)
def step_migrate_http_error(context, league_id, canonical):
    # SEC-01: a MIGRATE whose destination fetch fails must leave no destination
    # LEAGUE_LOOKUP behind — the onboarder writes it only on a successful fetch.
    import requests

    def _boom(self, **kwargs):
        client = MagicMock()
        client.get_seasons.return_value = ["2024"]
        resp = MagicMock(status_code=401)
        error = requests.exceptions.HTTPError("401 Unauthorized")
        error.response = resp

        async def _fetch_all():
            raise error

        client.fetch_all.side_effect = _fetch_all
        return client

    patcher = patch.object(
        context.onboarding_service_mod.OnboardingService, "_build_client", _boom
    )
    patcher.start()
    context._patches.append(patcher)
    context.canonical = canonical
    _run_onboarder(context, "ESPN", league_id, "MIGRATE", {"season": "2024"})


@when("the onboarder runs an ONBOARD for an ESPN league that has not drafted")
def step_onboard_espn_not_drafted(context):
    # A brand-new ESPN league whose only season has not drafted: ESPNClient excludes
    # the undrafted latest season, so the client resolves to no seasons.
    _patch_build_client(context, [])
    _run_onboarder(context, "ESPN", "777", "ONBOARD", {"season": "2026"})


@when(
    'the onboarder runs an ONBOARD for "{platform}" league "{league_id}" '
    'with no started seasons pending "{pending}"'
)
def step_onboard_pending(context, platform, league_id, pending):
    # An offseason renewal: no usable seasons yet, but the not-yet-started season is
    # reported as pending so the new league ID can be registered for later pickup.
    _patch_build_client(context, [], pending_season=pending)
    _run_onboarder(context, platform, league_id, "ONBOARD")


@given('the Sleeper previous_league_id chain resolves to canonical "{canonical}"')
def step_chain_resolves(context, canonical):
    # Drives the stubbed resolve_sleeper_canonical_league_id in _run_onboarder so a
    # renewed Sleeper season (new league ID) maps back to an already-onboarded league.
    context.resolved_canonical = canonical


@given(
    'the Yahoo renew chain resolves to canonical "{canonical}" for onboarding owner "{owner}"'
)
def step_yahoo_chain_resolves(context, canonical, owner):
    # Drives the stubbed resolve_yahoo_canonical_league_id in _run_onboarder so a renewed
    # Yahoo season (new league ID) maps back to an already-onboarded league. The onboarding
    # owner is a different user than the existing league's owner (owner mismatch is ignored).
    context.resolved_yahoo_canonical = canonical
    context.onboard_owner = owner


@then(
    'a pending LEAGUE_LOOKUP exists for league "{league_id}" '
    'pending season "{season}" canonical "{canonical}"'
)
def step_pending_lookup(context, league_id, season, canonical):
    item = get_item(context, f"LEAGUE#{league_id}#PLATFORM#SLEEPER", "LEAGUE_LOOKUP")
    assert item, "no pending LEAGUE_LOOKUP written"
    assert item["canonical_league_id"] == canonical
    assert item.get("pending_season") == season
    # No seasons set yet — the not-yet-started season must not surface until it has data.
    assert "seasons" not in item


@then(
    'the LEAGUE_LOOKUP for league "{league_id}" platform "{platform}" '
    'points at canonical "{canonical}"'
)
def step_lookup_points_at(context, league_id, platform, canonical):
    item = get_item(context, f"LEAGUE#{league_id}#PLATFORM#{platform}", "LEAGUE_LOOKUP")
    assert item, f"no LEAGUE_LOOKUP for league {league_id}"
    assert item["canonical_league_id"] == canonical, item["canonical_league_id"]


@then('no other METADATA was minted for league "{league_id}" platform "{platform}"')
def step_no_other_metadata(context, league_id, platform):
    # A duplicate canonical league would carry its own METADATA keyed by a freshly minted UUID
    # that this league's LEAGUE_LOOKUP points at; resolution to the existing canonical means
    # the lookup points elsewhere and the only METADATA is the seeded one.
    from boto3.dynamodb.conditions import Key

    lookup = get_item(
        context, f"LEAGUE#{league_id}#PLATFORM#{platform}", "LEAGUE_LOOKUP"
    )
    table = context.ddb_resource.Table(context.table_name)
    resp = table.query(
        KeyConditionExpression=Key("PK").eq(f"LEAGUE#{lookup['canonical_league_id']}")
        & Key("SK").eq("METADATA")
    )
    owners = {i.get("owner_user_id") for i in resp["Items"]}
    assert "other_user" not in owners, "METADATA was minted for the renewing user"


@then('exactly one un-overwritten METADATA exists for canonical "{canonical}"')
def step_single_metadata_preserved(context, canonical):
    from boto3.dynamodb.conditions import Key

    table = context.ddb_resource.Table(context.table_name)
    resp = table.query(
        KeyConditionExpression=Key("PK").eq(f"LEAGUE#{canonical}")
        & Key("SK").eq("METADATA")
    )
    items = resp["Items"]
    assert len(items) == 1, f"expected exactly one METADATA, got {len(items)}"
    # A duplicate/overwrite from the ONBOARD write path would replace the seeded
    # METADATA with one that drops the original owner (no ownerUserId on this event),
    # so a surviving owner_user_id proves the original record was preserved.
    assert items[0].get("owner_user_id"), "METADATA was overwritten by onboarding"


@given("the transactions chunk size cap is {cap:d} bytes")
def step_set_chunk_cap(context, cap):
    # Force a small per-item payload cap so a modest fixture still splits across multiple
    # TRANSACTIONS#{season}#{chunk} items, exercising the chunked write + concatenated read
    # path without a giant fixture. moto does not enforce DynamoDB's 400 KB limit, so the
    # observable behavior under test is the split-and-reassemble, not the raw rejection.
    patcher = patch.object(context.processor_handler, "MAX_ITEM_DATA_BYTES", cap)
    patcher.start()
    context._patches.append(patcher)


@given(
    'a legacy bare "{sk}" item with {count:d} row(s) exists for the onboarded league'
)
def step_seed_legacy_bare_item(context, sk, count):
    # Simulate a season stored under the pre-chunking format: a single bare
    # TRANSACTIONS#{season} item. Reprocessing must delete it so the prefix read does not
    # return its rows alongside the freshly written chunk items.
    table = context.ddb_resource.Table(context.table_name)
    table.put_item(
        Item={
            "PK": f"LEAGUE#{context.canonical}",
            "SK": sk,
            "data": [{"transaction_id": f"legacy-{i}"} for i in range(count)],
        }
    )


@then('the league has more than one "{sk_prefix}" item')
def step_has_multiple(context, sk_prefix):
    from boto3.dynamodb.conditions import Key

    table = context.ddb_resource.Table(context.table_name)
    resp = table.query(
        KeyConditionExpression=Key("PK").eq(f"LEAGUE#{context.canonical}")
        & Key("SK").begins_with(sk_prefix)
    )
    assert len(resp["Items"]) > 1, (
        f"expected multiple {sk_prefix} items, got {len(resp['Items'])}"
    )


def _invoke_processor(context, version_id=None):
    manifest_key = f"raw-api-data/{context.canonical}/manifest.json"
    s3_object = {"key": manifest_key}
    if version_id:
        s3_object["versionId"] = version_id
    s3_event = {
        "Records": [
            {
                "userIdentity": {"principalId": "AROAEXAMPLE:tester"},
                "s3": {"bucket": {"name": context.bucket_name}, "object": s3_object},
            }
        ]
    }
    context.processor_handler.lambda_handler(s3_event, None)


@when("the processor processes the onboarded league")
def step_process(context):
    _invoke_processor(context)


def _throttle_batch_writes(context, limit):
    """Answer the processor's next ``limit`` BatchWriteItem attempts with a throttle.

    The processor gets a fresh table built from its own retry config, so botocore's real
    retry handling runs (backoff and rate-limit waits skipped) and the adaptive rate limiter's state
    does not leak into later scenarios.
    """
    table = boto3.resource(
        "dynamodb", config=context.processor_handler.DDB_RETRY_CONFIG
    ).Table(context.table_name)
    remaining = [limit]

    def respond(request, **kwargs):
        if remaining[0] <= 0:
            return None
        remaining[0] -= 1
        body = b'{"__type": "ThrottlingException", "message": "Throughput exceeded"}'
        return AWSResponse(request.url, 400, {}, MagicMock(stream=lambda: [body]))

    table.meta.client.meta.events.register_first(
        "before-send.dynamodb.BatchWriteItem", respond
    )
    for patcher in (
        patch.object(context.processor_handler, "table", table),
        patch("botocore.endpoint.time.sleep"),
        patch("botocore.retries.bucket.TokenBucket.acquire", return_value=True),
    ):
        patcher.start()
        context._patches.append(patcher)


@when("DynamoDB throttles the processor's next {count:d} batch writes")
def step_throttle_some_batch_writes(context, count):
    _throttle_batch_writes(context, count)


@when("DynamoDB throttles every processor batch write")
def step_throttle_all_batch_writes(context):
    _throttle_batch_writes(context, float("inf"))


@then("the processor fails with a throttling error")
def step_processor_throttled(context):
    try:
        _invoke_processor(context)
    except ClientError as e:
        assert e.response["Error"]["Code"] == "ThrottlingException", e
    else:
        raise AssertionError("expected the processor to fail")


@when("I remember the current manifest version")
def step_remember_manifest_version(context):
    context.remembered_manifest_version = context.s3.head_object(
        Bucket=context.bucket_name,
        Key=f"raw-api-data/{context.canonical}/manifest.json",
    )["VersionId"]


@when('the lineup backfill republishes season "{season}" before the processor runs')
def step_lineup_backfill_republishes(context, season):
    # The real self-copy: replaces the manifest's metadata with reprocess_seasons=<season>.
    context.lineup_backfill._publish_season(context.canonical, season)


@when("the processor processes the remembered manifest version")
def step_process_remembered_version(context):
    # The S3 event of the remembered write, delivered after the manifest was overwritten.
    _invoke_processor(context, version_id=context.remembered_manifest_version)


@when('the "{sk}" item is deleted')
def step_delete_league_item(context, sk):
    context.ddb_resource.Table(context.table_name).delete_item(
        Key={"PK": f"LEAGUE#{context.canonical}", "SK": sk}
    )


@then("the onboarder returns status {code:d}")
def step_onboard_status(context, code):
    assert context.onboard_response["statusCode"] == code, context.onboard_response


@then('a JOB_STATUS "{status}" exists for the job')
def step_job_status(context, status):
    item = get_item(context, f"JOB#{context.correlation_id}", "JOB_STATUS")
    assert item, "no JOB_STATUS item written"
    assert item["status"] == status, f"job status was {item['status']}"


@then('the JOB_STATUS failure_code is "{code}"')
def step_job_failure_code(context, code):
    item = get_item(context, f"JOB#{context.correlation_id}", "JOB_STATUS")
    assert item and item.get("failure_code") == code, item


@then("a METADATA item exists for the onboarded league")
def step_metadata_exists(context):
    assert get_item(context, f"LEAGUE#{context.canonical}", "METADATA"), "no METADATA"


@then("no METADATA item exists for the onboarded league")
def step_no_metadata(context):
    if getattr(context, "canonical", None):
        assert not get_item(context, f"LEAGUE#{context.canonical}", "METADATA")


@then('a LEAGUE_LOOKUP exists for onboarded league "{league_id}" platform "{platform}"')
def step_lookup_exists(context, league_id, platform):
    item = get_item(context, f"LEAGUE#{league_id}#PLATFORM#{platform}", "LEAGUE_LOOKUP")
    assert item, "no LEAGUE_LOOKUP"
    assert item["canonical_league_id"] == context.canonical


@step("the default caller is a member of the onboarded league")
def step_make_default_caller_member(context):
    # ESPN reads are member-gated (backend/league-authorization); the ONBOARD event carries
    # no caller, so the onboarded league has no owner/member yet. Grant the default
    # authenticated API user membership so its query reads pass.
    table = context.ddb_resource.Table(context.table_name)
    table.update_item(
        Key={"PK": f"LEAGUE#{context.canonical}", "SK": "METADATA"},
        UpdateExpression="ADD members :m",
        ExpressionAttributeValues={
            ":m": {getattr(context, "default_user", "owner_user")}
        },
    )


@then('the league has at least one "{sk_prefix}" item')
def step_has_entity(context, sk_prefix):
    from boto3.dynamodb.conditions import Key

    table = context.ddb_resource.Table(context.table_name)
    resp = table.query(
        KeyConditionExpression=Key("PK").eq(f"LEAGUE#{context.canonical}")
        & Key("SK").begins_with(sk_prefix)
    )
    assert resp["Items"], f"no {sk_prefix} items found"
    context.last_items = resp["Items"]


@then('the league has exactly {count:d} "{sk_prefix}" item(s)')
def step_exact_count(context, count, sk_prefix):
    from boto3.dynamodb.conditions import Key

    table = context.ddb_resource.Table(context.table_name)
    resp = table.query(
        KeyConditionExpression=Key("PK").eq(f"LEAGUE#{context.canonical}")
        & Key("SK").begins_with(sk_prefix)
    )
    assert len(resp["Items"]) == count, (
        f"expected {count} {sk_prefix} items, got {len(resp['Items'])}"
    )


@then('the standings show "{team_name}" as champion')
def step_champion(context, team_name):
    item = get_item(context, f"LEAGUE#{context.canonical}", "STANDINGS#2024")
    champs = [row["team_name"] for row in item["data"] if row.get("champion") == "Yes"]
    assert team_name in champs, f"champions were {champs}"


@then('the standings show only "{team_name}" as champion')
def step_only_champion(context, team_name):
    item = get_item(context, f"LEAGUE#{context.canonical}", "STANDINGS#2024")
    champs = [row["team_name"] for row in item["data"] if row.get("champion") == "Yes"]
    assert champs == [team_name], f"champions were {champs}"


@then('the "{sk}" bracket has exactly one championship game won by "{team_id}"')
def step_single_championship_game(context, sk, team_id):
    item = get_item(context, f"LEAGUE#{context.canonical}", sk)
    finals = [row for row in item["data"] if row.get("position") == 1]
    assert [row["winner"] for row in finals] == [team_id], f"finals were {finals}"


@then('every "{sk}" row shows games_played {games:d} and ties {ties:d}')
def step_standings_games_ties(context, sk, games, ties):
    # A 0-0 unplayed week must not inflate games played or add a phantom tie.
    item = get_item(context, f"LEAGUE#{context.canonical}", sk)
    assert item, f"no {sk} item written"
    for row in item["data"]:
        assert int(row["games_played"]) == games, (
            f"{row.get('team_name')} games_played={row['games_played']}, expected {games}"
        )
        assert int(row["ties"]) == ties, (
            f"{row.get('team_name')} ties={row['ties']}, expected {ties}"
        )


@then('no "{sk}" row is for week "{week}"')
def step_no_weekly_snapshot(context, sk, week):
    # The excluded unplayed week produces no weekly_stats rows, so it never appears as a snapshot.
    item = get_item(context, f"LEAGUE#{context.canonical}", sk)
    assert item, f"no {sk} item written"
    weeks = [str(row["snapshot_week"]) for row in item["data"]]
    assert week not in weeks, f"week {week} unexpectedly present in {sk}: {weeks}"


@then('the "{sk}" item stores an unplayed 0-0 matchup')
def step_matchup_stores_unplayed(context, sk):
    # The placeholder row stays in the MATCHUPS view even though standings ignore it.
    item = get_item(context, f"LEAGUE#{context.canonical}", sk)
    assert item, f"no {sk} item written"
    unplayed = [
        row
        for row in item["data"]
        if float(row["team_a_score"]) == 0 and float(row["team_b_score"]) == 0
    ]
    assert unplayed, f"no 0-0 matchup found in {sk}: {item['data']}"


@then('the onboarded league has lineup-pending seasons "{seasons}"')
def step_lineup_pending(context, seasons):
    # backend/league-onboarding: Yahoo seasons defer weekly lineups to the backfill.
    item = get_item(context, f"LEAGUE#{context.canonical}", "METADATA")
    expected = set(seasons.split(","))
    assert set(item.get("pending_lineup_seasons", set())) == expected, item


@then("a lineup backfill is queued for the onboarded league")
def step_backfill_queued(context):
    messages = context.sqs.receive_message(
        QueueUrl=context.backfill_queue_url, MaxNumberOfMessages=10
    ).get("Messages", [])
    bodies = [json.loads(m["Body"]) for m in messages]
    assert {"canonical_league_id": context.canonical, "attempt": 0} in bodies, bodies


@then("no lineup backfill is queued")
def step_no_backfill_queued(context):
    messages = context.sqs.receive_message(
        QueueUrl=context.backfill_queue_url, MaxNumberOfMessages=10
    ).get("Messages", [])
    assert not messages, messages


def _standings_rows(context, sk):
    item = get_item(context, f"LEAGUE#{context.canonical}", sk)
    assert item, f"no {sk} item written"
    return item["data"]


def _owner_of(context, sk, manager):
    owners = {
        row["owner_id"]
        for row in _standings_rows(context, sk)
        if row.get("owner_username") == manager
    }
    assert len(owners) == 1, f"{manager} in {sk}: owner ids {owners}"
    return owners.pop()


@then('the "{sk}" champion is "{manager}"')
def step_champion_manager(context, sk, manager):
    champs = [
        row["owner_username"]
        for row in _standings_rows(context, sk)
        if row.get("champion") == "Yes"
    ]
    assert champs == [manager], f"{sk} champions were {champs}"


@then('the "{sk_a}" and "{sk_b}" champions have different owner ids')
def step_champions_distinct_owners(context, sk_a, sk_b):
    def champ_owner(sk):
        owners = [
            row["owner_id"]
            for row in _standings_rows(context, sk)
            if row.get("champion") == "Yes"
        ]
        assert len(owners) == 1, f"{sk} champions: {owners}"
        return owners[0]

    assert champ_owner(sk_a) != champ_owner(sk_b)


@then('"{manager}" has the same owner id in "{sk_a}" and "{sk_b}"')
def step_same_owner_across_seasons(context, manager, sk_a, sk_b):
    assert _owner_of(context, sk_a, manager) == _owner_of(context, sk_b, manager)


@when('I remember the owner ids in "{sk}"')
def step_remember_owner_ids(context, sk):
    context.remembered_owners = {
        row["owner_username"]: row["owner_id"] for row in _standings_rows(context, sk)
    }


@then('the owner ids in "{sk}" are unchanged')
def step_owner_ids_unchanged(context, sk):
    current = {
        row["owner_username"]: row["owner_id"] for row in _standings_rows(context, sk)
    }
    assert current == context.remembered_owners, (
        f"before={context.remembered_owners} after={current}"
    )


@given("the default user has stored ESPN cookies")
def step_store_real_espn_cookies(context):
    # Real KMS-encrypted cookies (moto KMS) so the onboarder's scheduled-refresh path can
    # decrypt them (backend/espn-credential-storage).
    from common.espn_credentials import from_env

    from_env().store_credentials(context.default_user, "{STORED-SWID}", "stored-s2")


@when(
    'the scheduled refresh runs for ESPN league "{league_id}" canonical "{canonical}" '
    "and ESPN rejects every request"
)
def step_scheduled_espn_refresh_rejected(context, league_id, canonical):
    # A scheduled refresh (owner id, no cookies) whose stored cookies ESPN now rejects: every
    # per-week fetch comes back 401, run through the real validate_api_results
    # (backend/league-onboarding).
    _patch_build_client(
        context,
        [
            {
                "season": "2024",
                "data_type": "matchups_week7",
                "data": None,
                "error_status": 401,
            }
        ],
        validate=True,
    )
    publish = MagicMock()
    publish_patch = patch.object(context.onboarder_handler, "publish_failure", publish)
    context.onboarder_publish_mock = publish_patch.start()
    context._patches.append(publish_patch)
    context.canonical = canonical
    _run_onboarder(
        context,
        "ESPN",
        league_id,
        "REFRESH",
        {"season": "2024"},
        {"ownerUserId": context.default_user},
    )


@then("no onboarder failure alert was published")
def step_no_onboarder_alert(context):
    context.onboarder_publish_mock.assert_not_called()


@then("the default user's stored ESPN cookies are flagged as rejected")
def step_espn_cookies_flagged(context):
    item = get_item(context, f"USER#{context.default_user}", "ESPN_CREDENTIALS")
    assert item is not None and item.get("auth_failed_at"), item
