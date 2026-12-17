import datetime
import json
import math
import os
import re
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any

import boto3
import botocore.config
import botocore.exceptions
import duckdb
import pandas as pd
from queries import QUERIES
from utils import correlation_id_var, logger, publish_failure

from common.aws import RETRY_CONFIG
from common.job_status import write_job_status
from common.tracing import init_tracing, traced_handler
from common.yahoo_members import real_guid

# Continue the trace the onboarder propagated via the manifest's S3 metadata → Better
# Stack (backend/otel-tracing). A no-op unless tracing is configured, so tests / unconfigured envs
# are unaffected.
init_tracing("leagueql-processor")

s3_client = boto3.client("s3", config=RETRY_CONFIG)
table_name = os.environ["DYNAMODB_TABLE_NAME"]
# A full-history onboard writes one LEAGUE#{id} partition faster than DynamoDB allows for a
# single partition, so the processor rides out throttling far longer than the shared policy
# and slows its own request rate when throttled (backend/data-processing-pipeline).
DDB_RETRY_CONFIG = botocore.config.Config(
    retries={"mode": "adaptive", "max_attempts": 10}
)
table = boto3.resource("dynamodb", config=DDB_RETRY_CONFIG).Table(table_name)
ddb_client = boto3.client("dynamodb", config=DDB_RETRY_CONFIG)


ESPN_POSITION_ID_MAPPING = {
    1: "QB",
    2: "RB",
    3: "WR",
    4: "TE",
    5: "K",
    16: "D/ST",
}

# ESPN lineup-slot IDs → fantasy-position label. Covers the full set of starting
# slots ESPN exposes, not just the standard PPR offense, so non-standard formats
# (Superflex/OP, two-QB, extra flex variants, IDP, P/HC) are labelled accurately
# instead of collapsing to the "FLEX" fallback. Bench (20), IR (21), and the unused
# slot (22) are intentionally omitted — they are not starting slots.
ESPN_FANTASY_POSITION_ID_MAPPING = {
    0: "QB",
    1: "TQB",
    2: "RB",
    3: "RB/WR",
    4: "WR",
    5: "WR/TE",
    6: "TE",
    7: "OP",
    8: "DT",
    9: "DE",
    10: "LB",
    11: "DL",
    12: "CB",
    13: "S",
    14: "DB",
    15: "DP",
    16: "D/ST",
    17: "K",
    18: "P",
    19: "HC",
    23: "FLEX",
    24: "EDR",
}

SLEEPER_BENCH_SLOTS = frozenset({"BN", "IL", "IR", "TAXI"})


class EntityType(str, Enum):
    TEAMS = "TEAMS"
    MATCHUPS = "MATCHUPS"
    STANDINGS = "STANDINGS"
    WEEKLY_STANDINGS = "WEEKLY_STANDINGS"
    PLAYOFF_BRACKET = "PLAYOFF_BRACKET"
    DRAFT = "DRAFT"
    TRANSACTIONS = "TRANSACTIONS"
    LEAGUE_SETTINGS = "LEAGUE_SETTINGS"


def default_playoff_week_start(season: str) -> int:
    """Fallback playoff start week when a platform omits it: week 15 from the
    2021 season onward (17-game NFL schedule), week 14 before that."""
    return 15 if int(season) >= 2021 else 14


def build_league_settings_row(
    season: str,
    playoff_week_start: int | None = None,
    num_playoff_teams: int | None = None,
    regular_season_weeks: int | None = None,
) -> dict:
    """
    Build a single per-season LEAGUE_SETTINGS row, applying defaults for any value
    the platform did not provide: playoff start week falls back to
    ``default_playoff_week_start``, regular-season length to ``playoff_week_start - 1``,
    and the playoff-team count to 6.

    ``playoff_week_start_assumed`` records whether the start week was defaulted. It is
    internal (stripped before the item is written, see ``_PRIVATE_SETTINGS_KEYS``) and only
    gates ``playoff_structure``.
    """
    has_pws = isinstance(playoff_week_start, int) and playoff_week_start > 0
    pws = playoff_week_start if has_pws else default_playoff_week_start(season)
    rsw = (
        regular_season_weeks
        if isinstance(regular_season_weeks, int) and regular_season_weeks > 0
        else pws - 1
    )
    has_npt = isinstance(num_playoff_teams, int) and num_playoff_teams > 0
    npt = num_playoff_teams if has_npt else 6
    return {
        "season": season,
        "num_playoff_teams": npt,
        # True when the platform did not provide a playoff-team count and the
        # default (6) was used, so the UI can label its cutoff line as assumed.
        "num_playoff_teams_assumed": not has_npt,
        "playoff_week_start": pws,
        "playoff_week_start_assumed": not has_pws,
        "regular_season_weeks": rsw,
    }


# Settings-row keys used only inside the processor; never persisted on LEAGUE_SETTINGS.
_PRIVATE_SETTINGS_KEYS = frozenset({"playoff_week_start_assumed"})


def playoff_structure(settings_row: dict | None) -> tuple[int, int] | None:
    """
    Derive a season's winners-bracket structure from its league settings.

    Returns ``(first_playoff_week, total_rounds)`` with ``total_rounds =
    ceil(log2(num_playoff_teams))`` (a 6-team bracket is 3 rounds with round-1 byes). Weeks
    are in the platform's own matchup-week units, the same as ``playoff_week_start``.

    Returns None when the settings are missing, either value was defaulted rather than
    supplied by the platform, or the playoff-team count is below 2 — callers then fall back
    to the observed winners-bracket weeks (``observed_playoff_rounds``).
    """
    if not settings_row:
        return None
    if settings_row.get("num_playoff_teams_assumed") or settings_row.get(
        "playoff_week_start_assumed"
    ):
        return None
    num_teams = settings_row.get("num_playoff_teams")
    if not isinstance(num_teams, int) or num_teams < 2:
        return None
    return settings_row["playoff_week_start"], math.ceil(math.log2(num_teams))


def observed_playoff_rounds(
    games_by_week: dict[int, int],
) -> tuple[dict[int, int], int | None]:
    """
    Number a season's winners-bracket rounds from the weeks they were observed in.

    Used when the season has no settings-derived structure. Rounds are numbered 1..k in
    week order. Once the last week holds exactly one game (the title game), the bracket is
    complete and ``total_rounds`` is k; otherwise the playoffs are still in progress and
    ``total_rounds`` is None, so no round is treated as the final.

    Args:
        games_by_week: winners-bracket week → number of winners-bracket games that week.

    Returns:
        (week → round number, total rounds or None).
    """
    weeks = sorted(games_by_week)
    week_to_round = {w: i + 1 for i, w in enumerate(weeks)}
    complete = bool(weeks) and games_by_week[weeks[-1]] == 1
    return week_to_round, (len(weeks) if complete else None)


def resolve_playoff_rounds(
    games_by_week: dict[int, int],
    settings_row: dict | None,
    season: str,
) -> tuple[dict[int, int], int | None]:
    """
    Map each winners-bracket week of a season to its round, and give the total rounds.

    Uses the settings-derived structure (``playoff_structure``) when available and
    consistent with the observed weeks; otherwise falls back to ``observed_playoff_rounds``.
    A structure that places an observed week outside ``1..total_rounds`` (e.g. playoff
    settings changed after games were played) is logged and ignored.
    """
    structure = playoff_structure(settings_row)
    if structure is not None:
        first_week, total_rounds = structure
        week_to_round = {w: w - first_week + 1 for w in games_by_week}
        if all(1 <= r <= total_rounds for r in week_to_round.values()):
            return week_to_round, total_rounds
        logger.warning(
            "Season %s winners-bracket weeks %s fall outside the settings-derived playoff "
            "structure (first week %s, %s rounds); using observed weeks instead.",
            season,
            sorted(games_by_week),
            first_week,
            total_rounds,
        )
    return observed_playoff_rounds(games_by_week)


def annotate_playoff_rounds(
    all_matchups: list[dict],
    league_settings_by_season: dict[str, dict],
    week_key: str = "week",
    season_key: str = "season",
) -> None:
    """
    Set ``playoff_round_num`` / ``playoff_total_rounds`` on every matchup row in place.

    Winners-bracket rows get their round (see ``resolve_playoff_rounds``); every other row
    gets None for both, so the columns always exist for the MATCHUPS transform's
    ``playoff_round`` label and the bracket builder. Used by ESPN and Yahoo, whose
    matchups carry no round of their own (Sleeper takes rounds from its bracket instead).
    """
    games_by_season: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for m in all_matchups:
        if m["playoff_tier_type"] == "WINNERS_BRACKET":
            games_by_season[m[season_key]][int(m[week_key])] += 1

    rounds_by_season = {
        season: resolve_playoff_rounds(
            dict(games), league_settings_by_season.get(season), season
        )
        for season, games in games_by_season.items()
    }

    for m in all_matchups:
        m["playoff_round_num"] = None
        m["playoff_total_rounds"] = None
        if m["playoff_tier_type"] != "WINNERS_BRACKET":
            continue
        week_to_round, total_rounds = rounds_by_season[m[season_key]]
        m["playoff_round_num"] = week_to_round[int(m[week_key])]
        m["playoff_total_rounds"] = total_rounds


@dataclass(frozen=True)
class KeySchema:
    pk: str
    sk: Callable  # function that builds the sort key from a row
    entity_type: EntityType
    # When True, a sort key's rows are split across multiple size-bounded items with a
    # chunk index appended to the SK (`{sk}#{chunk:04d}`) so an arbitrarily large view
    # (transactions) stays under DynamoDB's 400 KB per-item limit. Off for every other
    # view, which stays a single item per sort key.
    chunked: bool = False


def compile_espn_bench_stats(roster: dict, starter_ids: list[int]) -> list[dict]:
    """
    Build a list of stat dicts for every bench player in an ESPN roster.

    Args:
        roster: The ESPN roster object containing an 'entries' list of player dicts.
        starter_ids: Player IDs already counted as starters, excluded from bench output.

    Returns:
        List of dicts with player_id, full_name, points_scored, and position.
    """
    stats = []
    for player in roster.get("entries", []):
        player_id = player["playerId"]
        if player_id in starter_ids:
            continue
        stats.append(
            {
                "player_id": player_id,
                "full_name": player["playerPoolEntry"]["player"]["fullName"],
                "points_scored": player["playerPoolEntry"]["appliedStatTotal"],
                "position": ESPN_POSITION_ID_MAPPING.get(
                    player["playerPoolEntry"]["player"]["defaultPositionId"]
                ),
            }
        )
    return stats


def compile_espn_starter_stats(
    roster: dict, slot_map: dict[int, int]
) -> tuple[list[dict], list[int]]:
    """
    Build a list of stat dicts for every starter in an ESPN roster.

    Args:
        roster: The ESPN roster object containing an 'entries' list of player dicts.
        slot_map: Mapping of player ID to lineup slot ID derived from the scoring-period roster,
            used to resolve each player's actual fantasy position.

    Returns:
        Tuple of (stats, ids) where stats is a list of dicts with player_id, full_name,
        points_scored, position, and fantasy_position, and ids is the list of starter player IDs.
    """
    stats = []
    ids = []
    for player in roster.get("entries", []):
        player_id = player["playerId"]
        if player_id in slot_map:
            lineup_slot_id = slot_map[player_id]
        else:
            eligible_slots = player["playerPoolEntry"]["player"].get(
                "eligibleSlots", []
            )
            lineup_slot_id = next(
                (s for s in eligible_slots if s in ESPN_FANTASY_POSITION_ID_MAPPING),
                player["lineupSlotId"],
            )
        stats.append(
            {
                "player_id": player_id,
                "full_name": player["playerPoolEntry"]["player"]["fullName"],
                "points_scored": player["playerPoolEntry"]["appliedStatTotal"],
                "position": ESPN_POSITION_ID_MAPPING.get(
                    player["playerPoolEntry"]["player"]["defaultPositionId"]
                ),
                "fantasy_position": ESPN_FANTASY_POSITION_ID_MAPPING.get(
                    lineup_slot_id, "FLEX"
                ),
            }
        )
        ids.append(player_id)
    return stats, ids


def sleeper_player_display_fields(meta: dict) -> tuple[str, str | None]:
    """
    Derive a Sleeper player's display name and normalized position from metadata.

    Args:
        meta: Sleeper player metadata dict (first_name, last_name, position).

    Returns:
        Tuple of (full_name, position) where full_name joins first/last name and
        position normalizes the "DEF" label to the "D/ST" display convention.
    """
    full_name = (
        (meta.get("first_name") or "") + " " + (meta.get("last_name") or "")
    ).strip()
    position_raw = meta.get("position")
    position = "D/ST" if position_raw == "DEF" else position_raw
    return full_name, position


def compile_sleeper_starter_stats(
    starters: list[str],
    starters_points: list[float],
    player_metadata: dict,
    roster_positions: list[str] | None = None,
) -> tuple[list[dict], list[str]]:
    """
    Build a list of stat dicts for every starter in a Sleeper roster.

    Args:
        starters: Ordered list of starter player IDs (same order as non-bench
            slots in roster_positions).
        starters_points: Points scored by each starter, in the same order as starters.
        player_metadata: Mapping of player ID to metadata dict (full_name, position, etc.).
        roster_positions: League roster slot list (e.g. ["QB","RB","FLEX","BN"]).
            When provided, each starter is assigned the fantasy_position matching
            their slot so FLEX players display as "FLEX" rather than their actual
            position.

    Returns:
        Tuple of (stats, ids) where stats is a list of dicts with player_id and
        points_scored, and ids is the list of starter player IDs.
    """
    # Sleeper sends a null (not absent) starters/starters_points for a team with no
    # lineup set that week (e.g. a bye or an unplayed week), so a `.get(key, default)`
    # at the call site still yields None; coerce to empty so zip() doesn't crash.
    starters = starters or []
    starters_points = starters_points or []

    starter_slots: list[str] = []
    if roster_positions:
        starter_slots = [p for p in roster_positions if p not in SLEEPER_BENCH_SLOTS]

    stats = []
    for i, (player_id, points) in enumerate(zip(starters, starters_points)):
        meta = player_metadata.get(player_id, {})
        full_name, position = sleeper_player_display_fields(meta)
        slot = starter_slots[i] if i < len(starter_slots) else None
        # Normalise the DEF slot label to match the display convention used for
        # bench players ("D/ST"), so starters and bench are labelled consistently.
        if slot == "DEF":
            slot = "D/ST"
        stats.append(
            {
                "player_id": player_id,
                "full_name": full_name,
                "points_scored": points,
                "position": position,
                "fantasy_position": slot,
            }
        )
    return stats, starters


def compile_sleeper_bench_stats(
    players: list[str],
    players_points: dict[str, float],
    starter_ids: list[str],
    player_metadata: dict,
) -> list[dict]:
    """
    Build a list of stat dicts for every bench player in a Sleeper roster.

    Args:
        players: Full list of player IDs on the roster (starters + bench).
        players_points: Mapping of player ID to points scored.
        starter_ids: Player IDs already counted as starters, excluded from bench output.
        player_metadata: Mapping of player ID to metadata dict (full_name, position, etc.).

    Returns:
        List of dicts with player_id and points_scored.
    """
    # As with starters, Sleeper can send a null players/players_points for a team
    # with no lineup that week; coerce so iteration and .get() don't crash.
    players = players or []
    players_points = players_points or {}

    result = []
    for player_id in players:
        if player_id in starter_ids:
            continue
        meta = player_metadata.get(player_id, {})
        full_name, position = sleeper_player_display_fields(meta)
        result.append(
            {
                "player_id": player_id,
                "full_name": full_name,
                "points_scored": players_points.get(player_id, 0.0),
                "position": position,
            }
        )
    return result


def build_sleeper_roster_team_map(
    all_users: list[dict], all_rosters: list[dict]
) -> dict[str, dict[str, dict]]:
    """
    Build a season → roster_id → {team_name, display_name} lookup for Sleeper leagues.

    Sleeper transactions reference teams by ``roster_id`` only; this resolves each
    roster to its owner's display name and team name (the same join the TEAMS view
    performs) so transactions can be shown with human-readable team labels.

    Args:
        all_users: Sleeper user rows (each with user_id, display_name, metadata, season).
        all_rosters: Sleeper roster rows (each with roster_id, owner_id, season).

    Returns:
        Mapping of season → roster_id (str) → {"team_name", "display_name"}.
    """
    user_by_season: dict[tuple[str, str], dict] = {}
    for user in all_users:
        user_by_season[(user["season"], user["user_id"])] = {
            "display_name": user.get("display_name"),
            "team_name": (user.get("metadata") or {}).get("team_name"),
        }

    roster_team_map: dict[str, dict[str, dict]] = defaultdict(dict)
    for roster in all_rosters:
        season = roster["season"]
        roster_id = str(roster["roster_id"])
        info = user_by_season.get((season, roster.get("owner_id")), {})
        roster_team_map[season][roster_id] = {
            "team_name": info.get("team_name"),
            "display_name": info.get("display_name"),
        }
    return roster_team_map


def _resolve_sleeper_transaction_players(
    player_to_roster: dict | None, player_metadata: dict
) -> list[dict]:
    """
    Flatten a Sleeper ``adds``/``drops`` map into resolved player rows.

    Args:
        player_to_roster: Sleeper ``adds``/``drops`` map (player_id → roster_id), or None.
        player_metadata: Mapping of player_id → metadata dict (first_name, last_name, position).

    Returns:
        List of dicts with player_id, player_name (None if unknown), position, and roster_id.
    """
    resolved = []
    for player_id, roster_id in (player_to_roster or {}).items():
        full_name, position = sleeper_player_display_fields(
            player_metadata.get(player_id, {})
        )
        resolved.append(
            {
                "player_id": player_id,
                "player_name": full_name or None,
                "position": position,
                "roster_id": str(roster_id),
            }
        )
    return resolved


def compile_sleeper_transactions(
    raw_transactions: list[tuple[dict, str]],
    player_metadata: dict,
    roster_team_map: dict[str, dict[str, dict]],
) -> list[dict]:
    """
    Build resolved transaction rows from raw Sleeper transaction payloads.

    Only completed transactions are passed in (failed/incomplete ones are filtered
    upstream). Player IDs are resolved to names/positions and roster IDs to team labels.

    Args:
        raw_transactions: List of (transaction payload, season) tuples.
        player_metadata: Mapping of player_id → metadata dict.
        roster_team_map: season → roster_id → {team_name, display_name} (see
            build_sleeper_roster_team_map).

    Returns:
        List of resolved transaction row dicts.
    """
    rows = []
    for txn, season in raw_transactions:
        season_rosters = roster_team_map.get(season, {})
        roster_ids = [str(r) for r in (txn.get("roster_ids") or [])]
        teams = [
            {
                "roster_id": rid,
                "team_name": season_rosters.get(rid, {}).get("team_name"),
                "display_name": season_rosters.get(rid, {}).get("display_name"),
            }
            for rid in roster_ids
        ]
        draft_picks = [
            {
                "round": pick.get("round"),
                "season": pick.get("season"),
                "from_roster_id": str(pick["previous_owner_id"])
                if pick.get("previous_owner_id") is not None
                else None,
                "to_roster_id": str(pick["owner_id"])
                if pick.get("owner_id") is not None
                else None,
            }
            for pick in (txn.get("draft_picks") or [])
        ]
        rows.append(
            {
                "season": season,
                "transaction_id": txn.get("transaction_id"),
                "type": txn.get("type"),
                "week": txn.get("leg"),
                "created": txn.get("created"),
                "roster_ids": roster_ids,
                "teams": teams,
                "adds": _resolve_sleeper_transaction_players(
                    txn.get("adds"), player_metadata
                ),
                "drops": _resolve_sleeper_transaction_players(
                    txn.get("drops"), player_metadata
                ),
                "draft_picks": draft_picks,
                "waiver_bid": (txn.get("settings") or {}).get("waiver_bid"),
            }
        )
    return rows


def compile_sleeper_player_scoring_totals(
    player_stats: dict,
    scoring_settings_by_season: dict[str, dict],
    player_metadata: dict,
) -> list[dict]:
    """
    Calculate total fantasy points per player per season using the league's scoring settings.

    Args:
        player_stats: Mapping of player_id → season → stat_name → value (from S3).
        scoring_settings_by_season: Mapping of season → scoring_settings dict (from league API).
        player_metadata: Mapping of player_id → metadata dict (full_name, position, etc.).

    Returns:
        List of dicts with player_id, player_name, position, total_points, and season.
    """
    rows = []
    for player_id, season_stats in player_stats.items():
        meta = player_metadata.get(player_id, {})
        player_name, position = sleeper_player_display_fields(meta)

        for season, scoring_settings in scoring_settings_by_season.items():
            stats = season_stats.get(season)
            if not stats:
                continue
            total_points = round(
                sum(
                    stats[stat] * multiplier
                    for stat, multiplier in scoring_settings.items()
                    if stat in stats
                ),
                2,
            )
            rows.append(
                {
                    "player_id": player_id,
                    "player_name": player_name,
                    "position": position,
                    "total_points": total_points,
                    "season": season,
                }
            )
    return rows


def sanitize_value(val: Any) -> Any:
    """
    Recursively convert floats to Decimal so values are safe for DynamoDB.

    Args:
        val: Any value — scalar, list, or dict.

    Returns:
        The value with all floats replaced by their Decimal equivalents.
    """
    if isinstance(val, float):
        return Decimal(str(val))
    if isinstance(val, list):
        return [sanitize_value(v) for v in val]
    if isinstance(val, dict):
        return {k: sanitize_value(v) for k, v in val.items()}
    return val


def read_s3_object(bucket: str, key: str, version_id: str | None = None) -> Any:
    """
    Reads an object from S3 with the given bucket and key.

    Args:
        bucket: The S3 bucket containing the object
        key: The key corresponding to the object location within the bucket.
        version_id: Optional S3 version ID to fetch a specific version.

    Returns:
        The loaded object in JSON format.
    """
    kwargs: dict[str, Any] = {"Bucket": bucket, "Key": key}
    if version_id:
        kwargs["VersionId"] = version_id
    try:
        response = s3_client.get_object(**kwargs)
        file_content = response["Body"].read().decode("utf-8")
        return json.loads(file_content)
    except botocore.exceptions.ClientError as e:
        logger.error("Error reading raw onboarding data from S3: %s", e)
        raise


def get_previous_version_id(
    bucket: str, key: str, version_id: str | None = None
) -> str | None:
    """
    Returns the VersionId of the version written just before ``version_id``, or None.

    With ``version_id`` (the version whose S3 event triggered this run), the previous version
    is the one immediately older than it, so a manifest written again after the trigger
    (e.g. by the Yahoo lineup backfill) can't shift it. Without ``version_id``, it is the
    second-most-recent version (unversioned events).

    Args:
        bucket: The S3 bucket containing the object.
        key: The key corresponding to the object location within the bucket.
        version_id: The triggering version, when the event carries one.

    Returns:
        The VersionId string of the previous version, or None when there is none (or the
        triggering version is not listed — the caller then rebuilds every season).
    """
    response = s3_client.list_object_versions(Bucket=bucket, Prefix=key)
    versions = [v for v in response.get("Versions", []) if v["Key"] == key]
    # S3 returns a key's versions newest-first; keep that order for same-second writes and
    # only sort when needed (stable sort, so ties keep S3's order).
    versions.sort(key=lambda v: v["LastModified"], reverse=True)
    ids = [v["VersionId"] for v in versions]
    if version_id is None:
        return ids[1] if len(ids) > 1 else None
    if version_id not in ids:
        return None
    index = ids.index(version_id)
    return ids[index + 1] if index + 1 < len(ids) else None


def read_yahoo_lineup_store(bucket: str, prefix: str, season: str) -> dict | None:
    """Read a season's Yahoo lineup store written by the lineup backfill, if any.

    ``{prefix}/yahoo_rosters/{season}.json`` holds ``{"weeks": {"<W>": [roster rows]}}``
    (backend/yahoo-lineup-backfill); absent until the backfill has stored a week.
    """
    try:
        response = s3_client.get_object(
            Bucket=bucket, Key=f"{prefix}/yahoo_rosters/{season}.json"
        )
    except botocore.exceptions.ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(response["Body"].read().decode("utf-8"))


def read_yahoo_identity_teams(
    bucket: str, prefix: str, seasons: list[str]
) -> dict[str, dict]:
    """Read only the ``teams`` record of each listed Yahoo season file.

    Used on incremental runs so cross-season owner identities are resolved against the
    seasons that are not being rebuilt. A season that fails to load raises, because
    resolving without it could renumber managers already written for that season.

    Returns:
        season → that season's ``teams`` record data (seasons without one are omitted).
    """
    if not seasons:
        return {}
    teams_by_season: dict[str, dict] = {}
    failed = []
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {
            executor.submit(read_s3_object, bucket, f"{prefix}/{s}.json"): s
            for s in seasons
        }
        for future in as_completed(futures):
            season = futures[future]
            try:
                records = future.result()
            except Exception as exc:  # noqa: BLE001 — report every failed season together
                logger.error("Season %s teams could not be read: %s", season, exc)
                failed.append(season)
                continue
            for record in records:
                if record.get("data_type") == "teams":
                    teams_by_season[season] = record.get("data") or {}
    if failed:
        raise RuntimeError(
            f"Failed to load Yahoo teams for owner identities: {sorted(failed)}"
        )
    return teams_by_season


def merge_yahoo_lineup_stores(
    raw_data: list[dict], stores: dict[str, dict | None]
) -> list[dict]:
    """Attach backfilled weekly rosters to the Yahoo raw records.

    A stored week replaces any ``rosters_week{W}`` record carried in the raw season file
    (leagues onboarded when the onboarder still fetched rosters inline); weeks the store
    doesn't have keep their in-file rosters.
    """
    stored_weeks = {
        (season, str(week))
        for season, store in stores.items()
        if store
        for week in store.get("weeks", {})
    }
    merged = [
        record
        for record in raw_data
        if not (
            str(record.get("data_type", "")).startswith("rosters_week")
            and (
                str(record.get("season")),
                str(record["data_type"]).removeprefix("rosters_week"),
            )
            in stored_weeks
        )
    ]
    for season, store in stores.items():
        for week, rows in sorted((store or {}).get("weeks", {}).items()):
            merged.append(
                {
                    "season": season,
                    "data_type": f"rosters_week{week}",
                    "data": {"rosters": rows},
                }
            )
    return merged


def resolve_seasons_to_process(
    current_seasons: list[str],
    previous_seasons: list[str] | None,
) -> list[str]:
    """
    Determines which seasons the processor should recompute.

    - No previous manifest (initial onboard): all seasons.
    - New season detected: only the new season(s).
    - Same seasons (in-season refresh): only the last season.

    Args:
        current_seasons: Ordered list of seasons from the current manifest.
        previous_seasons: Ordered list of seasons from the previous manifest,
            or None if no prior manifest exists.

    Returns:
        List of season identifiers to process.
    """
    if previous_seasons is None:
        return current_seasons
    new_seasons = sorted(set(current_seasons) - set(previous_seasons))
    if new_seasons:
        return new_seasons
    return [current_seasons[-1]]


def _build_espn_brackets(all_matchups: list[dict]) -> list[dict]:
    """
    Derive a bracket structure from ESPN playoff matchup data.

    Builds bracket entries equivalent to the Sleeper bracket format, with match IDs,
    round numbers, and team_from relationships linking each round to the previous one.

    Bye matchups (team_b_id empty) are skipped — bye teams appear with null team_from
    in the next round, which the frontend uses to detect and render the bye card.

    Round numbers come from the winners-bracket rows' ``playoff_round_num`` (see
    ``annotate_playoff_rounds``), so they follow the league's settings rather than the
    weeks seen so far. Only games in the season's final round (``playoff_total_rounds``)
    get placements: WB final = 1 (championship); consolation finals = 3 or 5 based on
    whether both teams came from WB losses (3rd place) or consolation (5th place). A
    season whose total is unknown (in-progress fallback) gets no placements.

    Args:
        all_matchups: ESPN/Yahoo matchup dicts already annotated by
            ``annotate_playoff_rounds``.

    Returns:
        List of bracket entry dicts with match_id, round, team_1, team_2, winner, loser,
        position, team_1_from, team_2_from, and season.
    """
    playoff_types = {"WINNERS_BRACKET", "WINNERS_CONSOLATION_LADDER"}
    playoff_matchups = [
        m for m in all_matchups if m["playoff_tier_type"] in playoff_types
    ]

    by_season: dict[str, list[dict]] = defaultdict(list)
    for m in playoff_matchups:
        by_season[m["season"]].append(m)

    all_brackets: list[dict] = []
    for season, matchups in by_season.items():
        # Rounds come from the winners-bracket rows (annotate_playoff_rounds). Placement
        # games share their week's round; a placement week with no winners-bracket game
        # is offset from the earliest winners-bracket week.
        week_to_round: dict[int, int] = {}
        total_rounds: int | None = None
        for m in matchups:
            if m["playoff_tier_type"] == "WINNERS_BRACKET":
                week_to_round[int(m["week"])] = int(m["playoff_round_num"])
                total_rounds = m["playoff_total_rounds"]
        if not week_to_round:
            continue
        first_week = min(week_to_round)
        for m in matchups:
            week = int(m["week"])
            week_to_round.setdefault(
                week, week - first_week + week_to_round[first_week]
            )
        matchups.sort(key=lambda x: (int(x["week"]), str(x["team_a_id"])))

        match_id_counter = 1
        team_round_result: dict[tuple[str, int], tuple[int, str]] = {}
        match_id_to_type: dict[int, str] = {}
        bracket_entries: list[dict] = []

        for matchup in matchups:
            team_1 = str(matchup["team_a_id"])
            team_2 = str(matchup["team_b_id"])
            if not team_2:
                continue  # skip bye matchups — bye teams get null team_from in the next round

            round_num = week_to_round[int(matchup["week"])]
            match_id = match_id_counter
            match_id_counter += 1

            raw_winner = str(matchup["winner"])
            raw_loser = str(matchup["loser"])
            winner = raw_winner if raw_winner not in ("TIE", "") else None
            loser = raw_loser if raw_loser not in ("TIE", "") else None

            if winner == team_1:
                team_round_result[(team_1, round_num)] = (match_id, "w")
                team_round_result[(team_2, round_num)] = (match_id, "l")
            elif winner == team_2:
                team_round_result[(team_2, round_num)] = (match_id, "w")
                team_round_result[(team_1, round_num)] = (match_id, "l")

            is_wb = matchup["playoff_tier_type"] == "WINNERS_BRACKET"
            match_id_to_type[match_id] = "WB" if is_wb else "CONSOLATION"
            bracket_entries.append(
                {
                    "match_id": match_id,
                    "round": round_num,
                    "team_1": team_1,
                    "team_2": team_2,
                    "winner": winner,
                    "loser": loser,
                    "position": None if is_wb else 2,
                    "team_1_from": None,
                    "team_2_from": None,
                    "season": season,
                }
            )

        for entry in bracket_entries:
            if entry["round"] > 1:
                prev_round = entry["round"] - 1
                for team_key, from_key in [
                    ("team_1", "team_1_from"),
                    ("team_2", "team_2_from"),
                ]:
                    team_id = entry[team_key]
                    if team_id:
                        result = team_round_result.get((team_id, prev_round))
                        if result:
                            prev_match_id, outcome = result
                            entry[from_key] = json.dumps({outcome: prev_match_id})

        # Only the season's final round carries placements, so a partly-played bracket
        # (or an in-progress one whose total is unknown) has no championship match.
        if total_rounds is not None:
            for entry in bracket_entries:
                if entry["round"] != total_rounds:
                    continue
                if entry["position"] is None:
                    entry["position"] = 1  # WB final = championship
                else:
                    # Consolation final: 3rd place if both teams came from WB losses, else 5th
                    from_types = []
                    for from_key in ("team_1_from", "team_2_from"):
                        from_str = entry.get(from_key)
                        if from_str:
                            parsed = json.loads(from_str)
                            mid = parsed.get("w") or parsed.get("l")
                            # from_str is always a {"w"|"l": match_id} object with a
                            # positive match id, so mid is never None here; the guard
                            # is defensive only.
                            if mid is None:  # pragma: no cover
                                continue
                            from_types.append(match_id_to_type.get(mid, "CONSOLATION"))
                    entry["position"] = (
                        3 if from_types and all(t == "WB" for t in from_types) else 5
                    )

        all_brackets.extend(bracket_entries)

    return all_brackets


def build_espn_team_map(
    all_members: list[dict], all_teams: list[dict]
) -> dict[str, dict[str, dict]]:
    """
    Build a season → team_id → {team_name, display_name} lookup for ESPN leagues.

    ESPN transactions reference teams by numeric ``teamId`` only; this resolves each
    team to its name and its primary owner's display name (the same
    ``primaryOwner → member`` join the ESPN TEAMS view performs) so transactions can
    be shown with human-readable team labels.

    Args:
        all_members: ESPN member rows (each with id, displayName, season).
        all_teams: ESPN team rows (each with id, name, primaryOwner, season).

    Returns:
        Mapping of season → team_id (str) → {"team_name", "display_name"}.
    """
    display_by_season: dict[tuple[str, str], str | None] = {}
    for member in all_members:
        display_by_season[(member["season"], member.get("id"))] = member.get(
            "displayName"
        )

    team_map: dict[str, dict[str, dict]] = defaultdict(dict)
    for team in all_teams:
        season = team["season"]
        team_id = str(team["id"])
        team_map[season][team_id] = {
            "team_name": team.get("name"),
            "display_name": display_by_season.get((season, team.get("primaryOwner"))),
        }
    return team_map


# ESPN transaction ``type`` → the transaction ``type`` the shared view stores (matching
# compile_sleeper_transactions and the frontend TransactionItem union). Only EXECUTED
# FREEAGENT/WAIVER/TRADE_UPHOLD/TRADE_ACCEPT records reach here; other ESPN types are
# dropped upstream.
_ESPN_TRANSACTION_TYPE_MAP = {
    "FREEAGENT": "free_agent",
    "WAIVER": "waiver",
    "TRADE_UPHOLD": "trade",
    "TRADE_ACCEPT": "trade",
}


def _resolve_espn_transaction_player(
    player_id: Any, roster_id: Any, player_by_id: dict
) -> dict:
    """
    Resolve one ESPN transaction item into a player row.

    Args:
        player_id: ESPN ``playerId`` from the transaction item.
        roster_id: The ESPN team the player moved to (add) or from (drop).
        player_by_id: Mapping of ESPN player_id → {player_name, position}.

    Returns:
        Dict with player_id, player_name (None if unknown), position, and roster_id
        (all ids stringified, matching the Sleeper row shape).
    """
    meta = player_by_id.get(player_id, {})
    return {
        "player_id": str(player_id),
        "player_name": meta.get("player_name") or None,
        "position": meta.get("position"),
        "roster_id": str(roster_id),
    }


def _espn_trade_items(txn: dict, item_type: str = "TRADE") -> list[dict]:
    return [item for item in txn.get("items") or [] if item.get("type") == item_type]


def _espn_trade_group_key(txn: dict, season: str) -> tuple:
    """
    Identify the trade an ESPN trade record belongs to, independently of its ``id``.

    Current seasons link a trade's records (proposal, accept, uphold, and the
    player-card accept recovered by the onboarder) through ``relatedTransactionId``.
    Records with no link (e.g. 2018) fall back to the trade's content — its
    ``processDate`` and traded items, shared by a reviewed trade's accept and uphold —
    and, when they carry no traded items either, to their own ``id``.
    """
    related = txn.get("relatedTransactionId")
    if related:
        return (season, "related", related)
    trade_items = _espn_trade_items(txn)
    if trade_items:
        items = frozenset(
            (item.get("playerId"), item.get("fromTeamId"), item.get("toTeamId"))
            for item in trade_items
        )
        return (season, "content", txn.get("processDate"), items)
    return (season, "id", txn.get("id"))


def _espn_transaction_row(
    season: str,
    txn: dict,
    txn_type: str | None,
    items: list[dict],
    roster_ids: list[str],
    created: Any,
    team_map: dict[str, dict[str, dict]],
    player_by_id: dict,
) -> dict:
    """Build one shared-shape transaction row from resolved ESPN items.

    A ``TRADE`` item moves a player from its source team (a drop) to its destination
    team (an add), matching the Sleeper/Yahoo trade shape.
    """
    season_teams = team_map.get(season, {})
    adds, drops = [], []
    for item in items:
        item_type = item.get("type")
        if item_type in ("ADD", "TRADE"):
            adds.append(
                _resolve_espn_transaction_player(
                    item.get("playerId"), item.get("toTeamId"), player_by_id
                )
            )
        if item_type in ("DROP", "TRADE"):
            drops.append(
                _resolve_espn_transaction_player(
                    item.get("playerId"), item.get("fromTeamId"), player_by_id
                )
            )
    return {
        "season": season,
        "transaction_id": txn.get("id"),
        "type": txn_type,
        "week": txn.get("scoringPeriodId"),
        "created": created,
        "roster_ids": roster_ids,
        "teams": [
            {
                "roster_id": rid,
                "team_name": season_teams.get(rid, {}).get("team_name"),
                "display_name": season_teams.get(rid, {}).get("display_name"),
            }
            for rid in roster_ids
        ],
        "adds": adds,
        "drops": drops,
        "draft_picks": [],
        "waiver_bid": txn.get("bidAmount"),
    }


def _compile_espn_trade(
    season: str,
    records: list[dict],
    team_map: dict[str, dict[str, dict]],
    player_by_id: dict,
) -> dict | None:
    """
    Build one trade row from all the records of a single ESPN trade.

    ``mTransactions2`` withholds the traded players of trades the requesting team is
    not part of, so the executed uphold/accept may carry no ``TRADE`` items; the
    onboarder recovers them as a player-card ``TRADE_ACCEPT`` in the same group. The
    traded players come from the record with the most ``TRADE`` items, plus any
    ``DROP`` items on the group's records (players released to make room). The row's
    id and date come from the uphold when present, otherwise the accept.

    Returns:
        The trade row, or None when no record supplies the traded players.
    """
    row_txn = next(
        (txn for txn in records if txn.get("type") == "TRADE_UPHOLD"), records[0]
    )
    trade_items = max((_espn_trade_items(txn) for txn in records), key=len)
    if not trade_items:
        logger.warning(
            "Skipping ESPN trade with no recoverable players: season=%s "
            "transaction_id=%s related_transaction_id=%s",
            season,
            row_txn.get("id"),
            row_txn.get("relatedTransactionId"),
        )
        return None
    drop_items = list(
        {
            (item.get("playerId"), item.get("fromTeamId")): item
            for txn in records
            for item in _espn_trade_items(txn, "DROP")
        }.values()
    )
    items = trade_items + drop_items
    # A trade's parties come from its items: an uphold's teamId is the team that
    # upheld it, not a trading team.
    roster_ids = list(
        dict.fromkeys(
            str(item.get(key))
            for item in trade_items
            for key in ("toTeamId", "fromTeamId")
        )
    )
    created = (
        row_txn.get("processDate")
        or row_txn.get("acceptedDate")
        or row_txn.get("proposedDate")
    )
    return _espn_transaction_row(
        season, row_txn, "trade", items, roster_ids, created, team_map, player_by_id
    )


def compile_espn_transactions(
    raw_transactions: list[tuple[dict, str]],
    team_map: dict[str, dict[str, dict]],
    player_by_id: dict,
) -> list[dict]:
    """
    Build resolved transaction rows from raw ESPN transaction payloads.

    Only EXECUTED FREEAGENT/WAIVER transactions and trade records (TRADE_UPHOLD /
    TRADE_ACCEPT, including player-card accepts recovered by the onboarder) are passed
    in (others are filtered upstream in the ESPN client). Player IDs are resolved to
    names/positions and team IDs to team labels. Produces the same row shape as
    compile_sleeper_transactions, with ``draft_picks`` always empty. A trade's records
    are grouped and stored as one row (see _compile_espn_trade); a trade whose players
    cannot be recovered is left out.

    Args:
        raw_transactions: List of (transaction payload, season) tuples.
        team_map: season → team_id → {team_name, display_name} (see build_espn_team_map).
        player_by_id: Mapping of ESPN player_id → {player_name, position}.

    Returns:
        List of resolved transaction row dicts.
    """
    rows = []
    # Transactions are fetched per scoring period; a transaction can be returned by
    # more than one per-week request (ESPN echoes the current period's transactions
    # for any scoringPeriodId at or beyond it), so dedupe by (season, id) defensively
    # to guarantee each transaction is stored once regardless of fetch overlap.
    seen: set[tuple[str, str | None]] = set()
    trade_groups: dict[tuple, tuple[str, list[dict]]] = {}
    for txn, season in raw_transactions:
        txn_key = (season, txn.get("id"))
        if txn_key in seen:
            continue
        seen.add(txn_key)
        txn_type = _ESPN_TRANSACTION_TYPE_MAP.get(txn.get("type"))
        if txn_type == "trade":
            group_key = _espn_trade_group_key(txn, season)
            trade_groups.setdefault(group_key, (season, []))[1].append(txn)
            continue
        rows.append(
            _espn_transaction_row(
                season,
                txn,
                txn_type,
                txn.get("items") or [],
                [str(txn.get("teamId"))],
                # Waivers process asynchronously (processDate); free agents execute
                # immediately (proposedDate). Prefer the actual execution time.
                txn.get("processDate") or txn.get("proposedDate"),
                team_map,
                player_by_id,
            )
        )
    for season, records in trade_groups.values():
        trade_row = _compile_espn_trade(season, records, team_map, player_by_id)
        if trade_row is not None:
            rows.append(trade_row)
    return rows


def _register_espn_raw_data(
    raw_data: list[dict],
) -> dict[str, list[dict]]:
    """
    Parse raw ESPN API data into grouped lists ready for DuckDB registration.

    Extracts members and teams from 'users' records, builds cleaned matchup dicts
    (including starter/bench player stats) from 'matchups*' records, and compiles
    current-season transactions from 'transactions' records.

    Args:
        raw_data: List of dicts with keys: season, data_type, data.

    Returns:
        Dict with keys 'members', 'teams', 'matchups', 'brackets', 'draft_picks',
        'player_scoring_totals', and 'transactions', each mapping to a list of row dicts.
    """
    all_members, all_teams, all_matchups, all_draft_picks, all_player_scoring_totals = (
        [],
        [],
        [],
        [],
        [],
    )
    raw_transactions: list[tuple[dict, str]] = []
    league_name_by_season: dict[str, str] = {}
    league_settings_by_season: dict[str, dict] = {}
    for item in raw_data:
        if item["data_type"] == "users":
            for record in item["data"].get("members", []):
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                all_members.append(record_copy)
            for record in item["data"].get("teams", []):
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                all_teams.append(record_copy)
        elif item["data_type"] == "settings":
            settings = item["data"].get("settings", {})
            league_name = settings.get("name")
            if league_name:
                league_name_by_season[item["season"]] = league_name
            schedule_settings = settings.get("scheduleSettings", {})
            matchup_period_count = schedule_settings.get("matchupPeriodCount")
            league_settings_by_season[item["season"]] = build_league_settings_row(
                season=item["season"],
                num_playoff_teams=schedule_settings.get("playoffTeamCount"),
                regular_season_weeks=matchup_period_count,
                playoff_week_start=(
                    matchup_period_count + 1
                    if isinstance(matchup_period_count, int)
                    and matchup_period_count > 0
                    else None
                ),
            )
        elif item["data_type"].startswith("matchups"):
            for record in item["data"].get("matchups", []):
                team_a_id = record.get("home", {}).get("teamId", "")
                team_a_score = record.get("home", {}).get("totalPoints", "0.00")
                team_b_id = record.get("away", {}).get("teamId", "")
                team_b_score = record.get("away", {}).get("totalPoints", "0.00")
                playoff_tier_type = record.get("playoffTierType", "")
                week = record.get("matchupPeriodId", "")
                if float(team_a_score) > float(team_b_score):
                    winner = team_a_id
                    loser = team_b_id
                elif float(team_b_score) > float(team_a_score):
                    winner = team_b_id
                    loser = team_a_id
                else:
                    winner = "TIE"
                    loser = "TIE"

                team_a_starters = record.get("home", {}).get(
                    "rosterForMatchupPeriod", {}
                )
                team_a_bench = record.get("home", {}).get(
                    "rosterForCurrentScoringPeriod", {}
                )
                team_b_starters = record.get("away", {}).get(
                    "rosterForMatchupPeriod", {}
                )
                team_b_bench = record.get("away", {}).get(
                    "rosterForCurrentScoringPeriod", {}
                )
                team_a_slot_map = {
                    p["playerId"]: p["lineupSlotId"]
                    for p in team_a_bench.get("entries", [])
                }
                team_b_slot_map = {
                    p["playerId"]: p["lineupSlotId"]
                    for p in team_b_bench.get("entries", [])
                }
                team_a_starters_stats, team_a_starters_ids = compile_espn_starter_stats(
                    roster=team_a_starters, slot_map=team_a_slot_map
                )
                team_b_starters_stats, team_b_starters_ids = compile_espn_starter_stats(
                    roster=team_b_starters, slot_map=team_b_slot_map
                )
                team_a_bench_stats = compile_espn_bench_stats(
                    roster=team_a_bench, starter_ids=team_a_starters_ids
                )
                team_b_bench_stats = compile_espn_bench_stats(
                    roster=team_b_bench, starter_ids=team_b_starters_ids
                )

                all_matchups.append(
                    {
                        "team_a_id": team_a_id,
                        "team_a_score": team_a_score,
                        "team_a_starters": team_a_starters_stats,
                        "team_a_bench": team_a_bench_stats,
                        "team_b_id": team_b_id,
                        "team_b_score": team_b_score,
                        "team_b_starters": team_b_starters_stats,
                        "team_b_bench": team_b_bench_stats,
                        "playoff_tier_type": playoff_tier_type,
                        "winner": winner,
                        "loser": loser,
                        "week": week,
                        "season": item["season"],
                    }
                )
        elif item["data_type"] == "draft_picks":
            for record in item["data"].get("draft_picks", []):
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                # ESPN only attaches memberId to picks made in a live draft; offline
                # (commissioner-entered) drafts omit it. The DRAFT transform selects
                # memberId, so guarantee the column exists or DuckDB fails to bind.
                record_copy.setdefault("memberId", None)
                all_draft_picks.append(record_copy)
        elif item["data_type"] == "player_scoring_totals":
            for record in item["data"].get("player_scoring_totals", []):
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                record_copy["position"] = ESPN_POSITION_ID_MAPPING.get(
                    record["position"]
                )
                all_player_scoring_totals.append(record_copy)
        elif item["data_type"].startswith("transactions"):
            # ESPN transactions are fetched per scoring period (transactions_week{N}),
            # so collect every per-week item into the season's transaction list.
            for record in item["data"].get("transactions", []):
                raw_transactions.append((record, item["season"]))

    annotate_playoff_rounds(all_matchups, league_settings_by_season)
    brackets = _build_espn_brackets(all_matchups)
    # Resolve transaction player IDs from the season's scoring-totals view (the
    # kona_player_info fetch), matching how the Sleeper path resolves from cached
    # player metadata; an unknown player falls back to a null name (graceful).
    player_by_id = {
        record["player_id"]: {
            "player_name": record.get("player_name"),
            "position": record.get("position"),
        }
        for record in all_player_scoring_totals
    }
    transactions = compile_espn_transactions(
        raw_transactions=raw_transactions,
        team_map=build_espn_team_map(all_members, all_teams),
        player_by_id=player_by_id,
    )
    return {
        "members": all_members,
        "teams": all_teams,
        "matchups": all_matchups,
        "brackets": brackets,
        "draft_picks": all_draft_picks,
        "player_scoring_totals": all_player_scoring_totals,
        "transactions": transactions,
        "league_name_by_season": league_name_by_season,
        "league_settings_by_season": league_settings_by_season,
    }


# Yahoo positions largely match the app's convention; only team defense differs.
_YAHOO_POSITION_NORMALIZE = {"DEF": "D/ST"}
# Yahoo bench/IR lineup slots (everything else is a started lineup slot).
_YAHOO_BENCH_SLOTS = {"BN", "IR"}


def _norm_yahoo_position(position: Any) -> Any:
    """Normalize a Yahoo position to the app's convention (DEF → D/ST)."""
    return _YAHOO_POSITION_NORMALIZE.get(position, position)


def _to_float(value: Any) -> float:
    """Best-effort float coercion (Yahoo returns points as strings), defaulting to 0.0."""
    try:
        return float(value)
    except TypeError, ValueError:
        return 0.0


def _is_true(value: Any) -> bool:
    """Interpret Yahoo's ``"1"``/``1``/``true`` flags as boolean True."""
    return str(value).lower() in ("1", "true")


def compile_yahoo_player_scoring_totals(
    player_stats: dict, player_metadata: dict, seasons: set[str]
) -> list[dict]:
    """Build per-player per-season scoring rows from the Yahoo player-data cache.

    Args:
        player_stats: ``{player_key: {season: total_points}}`` (already league-scored by
            the Yahoo player-data refresher).
        player_metadata: ``{player_key: {"name", "position"}}``.
        seasons: The seasons being processed (rows for other seasons are skipped).

    Returns:
        Rows shaped like the ESPN/Sleeper ``player_scoring_totals`` view.
    """
    rows = []
    for player_key, season_totals in player_stats.items():
        meta = player_metadata.get(player_key, {})
        for season, total_points in season_totals.items():
            if seasons and season not in seasons:
                continue
            rows.append(
                {
                    "player_id": player_key,
                    "player_name": meta.get("name"),
                    "position": _norm_yahoo_position(meta.get("position")),
                    # Yahoo returns points as strings ("300.0"), so the cache stores them
                    # as strings. Coerce to float here (matching ESPN/Sleeper, which produce
                    # numeric totals) so the registered `player_scoring_totals` column stays
                    # numeric — the DRAFT transform does arithmetic on it (VORP:
                    # total_points - replacement_points), which binds VARCHAR - VARCHAR and
                    # crashes when the column is left as text.
                    "total_points": _to_float(total_points),
                    "season": season,
                }
            )
    return rows


def build_yahoo_team_map(
    all_members: list[dict], all_teams: list[dict]
) -> dict[str, dict[str, dict]]:
    """Build season → team_key → {team_name, display_name} for Yahoo transaction labels."""
    display_by_season: dict[tuple[str, Any], Any] = {
        (m["season"], m.get("id")): m.get("displayName") for m in all_members
    }
    team_map: dict[str, dict[str, dict]] = defaultdict(dict)
    for team in all_teams:
        team_map[team["season"]][str(team["id"])] = {
            "team_name": team.get("name"),
            "display_name": display_by_season.get(
                (team["season"], team.get("primaryOwner"))
            ),
        }
    return team_map


def _yahoo_roster_stat(row: dict) -> dict:
    """Shape one Yahoo roster row into the starter/bench stat dict the MATCHUPS view stores."""
    return {
        "player_id": row.get("player_key"),
        "full_name": row.get("player_name"),
        "points_scored": _to_float(row.get("points")),
        "position": _norm_yahoo_position(row.get("position")),
        "fantasy_position": row.get("selected_position"),
    }


def _yahoo_lineups(
    roster_lookup: dict, season: str, team_key: str, week: str
) -> tuple[list[dict], list[dict]]:
    """Split a team's weekly roster rows into (starters, bench) stat dicts for the matchup."""
    rows = roster_lookup.get((season, team_key, week), [])
    starters = [
        _yahoo_roster_stat(r)
        for r in rows
        if r.get("selected_position") not in _YAHOO_BENCH_SLOTS
    ]
    bench = [
        _yahoo_roster_stat(r)
        for r in rows
        if r.get("selected_position") in _YAHOO_BENCH_SLOTS
    ]
    return starters, bench


def _classify_yahoo_playoff_tiers(matchups: list[dict]) -> list[str]:
    """Return the ESPN-style playoff tier for each Yahoo matchup (same order as the input).

    Yahoo only flags ``is_playoffs`` and ``is_consolation`` — and ``is_consolation`` marks the
    bracket for teams that *missed* the playoffs. Placement games between playoff teams (3rd, 5th
    place) come back as non-consolation playoff games, indistinguishable by flags from the title
    path. So tier by elimination, per season in week order: a non-consolation playoff game is
    ``WINNERS_BRACKET`` only while neither team has lost one yet (its loser is eliminated once the
    week completes); otherwise it is a ``WINNERS_CONSOLATION_LADDER`` placement game. Consolation
    games map to ESPN's ``LOSERS_CONSOLATION_LADDER``.
    """
    tiers = ["NONE"] * len(matchups)
    by_season_week: dict[str, dict[int, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for idx, matchup in enumerate(matchups):
        if not _is_true(matchup.get("is_playoffs")):
            continue
        if _is_true(matchup.get("is_consolation")):
            tiers[idx] = "LOSERS_CONSOLATION_LADDER"
            continue
        week = _int_or_none(matchup.get("week")) or 0
        by_season_week[matchup["season"]][week].append(idx)

    for weeks in by_season_week.values():
        eliminated: set[str] = set()
        for week in sorted(weeks):
            newly_eliminated = set()
            for idx in weeks[week]:
                matchup = matchups[idx]
                team_keys = [t.get("team_key") for t in matchup.get("teams", [])]
                if any(key in eliminated for key in team_keys):
                    tiers[idx] = "WINNERS_CONSOLATION_LADDER"
                    continue
                tiers[idx] = "WINNERS_BRACKET"
                winner = matchup.get("winner_team_key")
                newly_eliminated.update(k for k in team_keys if winner and k != winner)
            eliminated |= newly_eliminated
    return tiers


# Yahoo's stock team logos (e.g. ".../apiv2/default/nfl/nfl_5.png", "nfl_10_d.png") are shared by
# many unrelated teams, so they never identify a manager.
_YAHOO_DEFAULT_LOGO_RE = re.compile(r"/default/|/nfl_\d+(?:_d)?\.png$")
_YAHOO_HIDDEN_NICKNAME = "--hidden--"
# Identity-linking signals, strongest first (backend/data-processing-pipeline).
_YAHOO_IDENTITY_SIGNALS = ("guid", "nickname", "team_name", "logo")


def _yahoo_team_signals(team: dict, nickname: Any) -> dict[str, str | None]:
    """Normalize one raw Yahoo team row into its identity-linking signals.

    ``guid`` comes from the explicit field (rows written with backend/yahoo-stable-owner-identity)
    or, for legacy rows without it, from a non-numeric ``manager_id`` (an old guid-keyed row);
    a numeric ``manager_id`` is only a slot number and is never a signal.
    """
    if "guid" in team:
        guid = real_guid(team.get("guid"))
    else:
        manager_id = team.get("manager_id")
        guid = (
            real_guid(manager_id)
            if isinstance(manager_id, str) and not manager_id.isdigit()
            else None
        )
    nick = (nickname or "").strip().casefold() if isinstance(nickname, str) else ""
    name = team.get("name")
    name = name.strip().casefold() if isinstance(name, str) else ""
    logo = team.get("logo")
    logo = (
        logo.strip()
        if isinstance(logo, str) and not _YAHOO_DEFAULT_LOGO_RE.search(logo)
        else ""
    )
    return {
        "guid": guid,
        "nickname": nick if nick and nick != _YAHOO_HIDDEN_NICKNAME else None,
        "team_name": name or None,
        "logo": logo or None,
    }


def resolve_yahoo_owner_identities(
    teams_by_season: dict[str, dict],
) -> dict[tuple[str, str], str]:
    """Assign each person in a Yahoo league one owner id across all seasons.

    Yahoo usually masks manager guids, and its per-league ``manager_id`` is a team *slot* that is
    reassigned when managers come and go, so neither identifies a person across seasons. Teams
    are linked season by season (ascending) to identities seen in **any** earlier season, by
    real guid → nickname → team name → custom logo. A pass links a team only when exactly one
    unclaimed identity matches and no other team in the season proposes that same identity, and
    a value shared by two teams within one season is never used. An unmatched team starts a new
    identity whose id is its real guid, else its own team key — never renumbered as seasons are
    appended. Teams with no manager at all are left unmapped.

    Args:
        teams_by_season: season → the raw ``teams`` record data (``{"members", "teams"}``).

    Returns:
        ``{(season, team_key): owner_id}`` for every team with a manager.
    """
    identities: list[dict[str, Any]] = []
    owner_by_team: dict[tuple[str, str], str] = {}

    for season in sorted(teams_by_season, key=lambda s: _int_or_none(s) or 0):
        data = teams_by_season[season] or {}
        nickname_by_manager = {
            m.get("manager_id"): m.get("nickname") for m in data.get("members") or []
        }
        rows = []
        for team in data.get("teams") or []:
            team_key = team.get("team_key")
            if not team_key or (
                team.get("manager_id") is None and not real_guid(team.get("guid"))
            ):
                continue
            signals = _yahoo_team_signals(
                team, nickname_by_manager.get(team.get("manager_id"))
            )
            rows.append({"team_key": team_key, "signals": signals, "identity": None})

        # A value two teams share within this season can't tell them apart: drop it.
        for signal in _YAHOO_IDENTITY_SIGNALS:
            counts = defaultdict(int)
            for row in rows:
                if row["signals"][signal]:
                    counts[row["signals"][signal]] += 1
            for row in rows:
                if counts.get(row["signals"][signal], 0) > 1:
                    row["signals"][signal] = None

        claimed: set[int] = set()
        for signal in _YAHOO_IDENTITY_SIGNALS:
            proposals: dict[int, int] = {}
            for idx, row in enumerate(rows):
                value = row["signals"][signal]
                if row["identity"] is not None or not value:
                    continue
                candidates = [
                    i
                    for i, ident in enumerate(identities)
                    if i not in claimed and value in ident[signal]
                ]
                if len(candidates) == 1:
                    proposals[idx] = candidates[0]
            proposed_counts = defaultdict(int)
            for ident_idx in proposals.values():
                proposed_counts[ident_idx] += 1
            for idx, ident_idx in proposals.items():
                if proposed_counts[ident_idx] == 1:
                    rows[idx]["identity"] = ident_idx
                    claimed.add(ident_idx)

        for row in rows:
            if row["identity"] is None:
                identities.append(
                    {
                        "id": row["signals"]["guid"] or row["team_key"],
                        **{signal: set() for signal in _YAHOO_IDENTITY_SIGNALS},
                    }
                )
                row["identity"] = len(identities) - 1
            ident = identities[row["identity"]]
            for signal in _YAHOO_IDENTITY_SIGNALS:
                if row["signals"][signal]:
                    ident[signal].add(row["signals"][signal])
            owner_by_team[(season, row["team_key"])] = ident["id"]

    return owner_by_team


def _yahoo_week_for_timestamp(
    timestamp_s: int | None, calendar: list[tuple[int, str]]
) -> int | None:
    """Map a transaction's epoch-seconds time to its Yahoo week via the season's week calendar.

    ``calendar`` is ``[(week, end_date_iso)]`` sorted by week. The transaction belongs to the
    first week whose end date is on/after its US-Eastern date (fixed UTC−5, so no tz database is
    needed); earlier moves clamp to the first week, later ones to the last.
    """
    if timestamp_s is None or not calendar:
        return None
    local_date = (
        (
            datetime.datetime.fromtimestamp(timestamp_s, tz=datetime.UTC)
            - datetime.timedelta(hours=5)
        )
        .date()
        .isoformat()
    )
    for week, end_date in calendar:
        if local_date <= end_date:
            return week
    return calendar[-1][0]


def compile_yahoo_transactions(
    raw_transactions: list[tuple[dict, str]],
    team_map: dict[str, dict[str, dict]],
    player_by_key: dict,
    week_calendar_by_season: dict[str, list[tuple[int, str]]] | None = None,
) -> list[dict]:
    """Build resolved transaction rows (shared view shape) from Yahoo transaction payloads.

    A trade item moves a player from its source team (a drop) to its destination team (an add),
    matching the Sleeper trade shape. ``created`` is epoch milliseconds like ESPN/Sleeper, and
    ``week`` is resolved from the season's week calendar when available.
    """
    week_calendar_by_season = week_calendar_by_season or {}

    def _resolve(player_key: Any, team_key: Any) -> dict:
        meta = player_by_key.get(player_key, {})
        return {
            "player_id": player_key,
            "player_name": meta.get("name") or None,
            "position": _norm_yahoo_position(meta.get("position")),
            "roster_id": str(team_key) if team_key else None,
        }

    rows = []
    for txn, season in raw_transactions:
        season_teams = team_map.get(season, {})
        adds, drops, roster_ids = [], [], []
        for item in txn.get("items") or []:
            item_type = item.get("type")
            if item_type in ("add", "trade"):
                dest = item.get("destination_team_key")
                adds.append(_resolve(item.get("player_key"), dest))
                if dest:
                    roster_ids.append(str(dest))
            if item_type in ("drop", "trade"):
                src = item.get("source_team_key")
                drops.append(_resolve(item.get("player_key"), src))
                if src:
                    roster_ids.append(str(src))
        roster_ids = list(dict.fromkeys(roster_ids))
        if txn.get("type") == "trade":
            txn_type = "trade"
        else:
            txn_type = "waiver" if txn.get("faab_bid") is not None else "free_agent"
        timestamp_s = _int_or_none(txn.get("timestamp"))
        rows.append(
            {
                "season": season,
                "transaction_id": txn.get("transaction_key"),
                "type": txn_type,
                "week": _yahoo_week_for_timestamp(
                    timestamp_s, week_calendar_by_season.get(season, [])
                ),
                "created": timestamp_s * 1000 if timestamp_s is not None else None,
                "roster_ids": roster_ids,
                "teams": [
                    {
                        "roster_id": rid,
                        "team_name": season_teams.get(rid, {}).get("team_name"),
                        "display_name": season_teams.get(rid, {}).get("display_name"),
                    }
                    for rid in roster_ids
                ],
                "adds": adds,
                "drops": drops,
                "draft_picks": [],
                "waiver_bid": txn.get("faab_bid"),
            }
        )
    return rows


def _register_yahoo_raw_data(
    raw_data: list[dict],
    player_metadata: dict,
    player_stats: dict,
    identity_teams: dict[str, dict] | None = None,
) -> dict[str, list[dict]]:
    """Parse raw Yahoo API data into grouped lists ready for DuckDB registration.

    Yahoo rows are shaped to match the ESPN view schemas so the ESPN TEAMS/MATCHUPS/
    PLAYOFF_BRACKET transforms (and ``_build_espn_brackets``) can be reused; only DRAFT and
    the pre-compiled TRANSACTIONS view use Yahoo-specific handling. Player names/positions and
    season scoring come from the Yahoo player-data cache (``player_metadata``/``player_stats``).

    Owner ids are the stable cross-season identities from ``resolve_yahoo_owner_identities``,
    resolved over the ``teams`` records of every season: those in ``raw_data`` plus
    ``identity_teams`` (the league's other seasons, which an incremental run does not
    reprocess), so a manager keeps the id already written for earlier seasons.
    """
    all_members: list[dict] = []
    teams_records: dict[str, dict] = {}
    all_teams: list[dict] = []
    all_matchups: list[dict] = []
    all_draft_picks: list[dict] = []
    raw_transactions: list[tuple[dict, str]] = []
    league_name_by_season: dict[str, str] = {}
    league_settings_by_season: dict[str, dict] = {}
    rank_by_season: dict[tuple[str, str], Any] = {}
    # (season, team_key, week) -> list of roster rows, used to attach matchup lineups.
    roster_lookup: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    matchup_items: list[dict] = []
    # season -> [(week, end_date_iso)] sorted by week, used to place transactions in weeks.
    week_calendar_by_season: dict[str, list[tuple[int, str]]] = {}

    for item in raw_data:
        season = item["season"]
        data_type = item["data_type"]
        data = item["data"]
        if data_type == "settings":
            if data.get("name"):
                league_name_by_season[season] = data["name"]
            league_settings_by_season[season] = build_league_settings_row(
                season=season,
                num_playoff_teams=_int_or_none(data.get("num_playoff_teams")),
                playoff_week_start=_int_or_none(data.get("playoff_start_week")),
                regular_season_weeks=(
                    _int_or_none(data.get("playoff_start_week")) - 1
                    if _int_or_none(data.get("playoff_start_week"))
                    else None
                ),
            )
        elif data_type == "standings":
            for row in data.get("standings", []):
                rank_by_season[(season, row.get("team_key"))] = _int_or_none(
                    row.get("rank")
                )
        elif data_type == "teams":
            teams_records[season] = data
            for member in data.get("members", []):
                all_members.append(
                    {
                        "id": member.get("manager_id"),
                        "displayName": member.get("nickname"),
                        "season": season,
                    }
                )
            for team in data.get("teams", []):
                all_teams.append(
                    {
                        "id": team.get("team_key"),
                        "name": team.get("name"),
                        "logo": team.get("logo"),
                        "season": season,
                        "owners": [team.get("manager_id")],
                        "primaryOwner": team.get("manager_id"),
                    }
                )
        elif data_type.startswith("rosters"):
            week = str(
                item["data"].get("_week") or data_type.removeprefix("rosters_week")
            )
            for row in data.get("rosters", []):
                roster_lookup[
                    (season, row.get("team_key"), row.get("week") or week)
                ].append(row)
        elif data_type.startswith("matchups"):
            for matchup in data.get("matchups", []):
                matchup["season"] = season
                matchup_items.append(matchup)
        elif data_type == "draft_picks":
            for pick in data.get("draft_picks", []):
                pick_copy = dict(pick)
                pick_copy["season"] = season
                all_draft_picks.append(pick_copy)
        elif data_type == "transactions":
            for txn in data.get("transactions", []):
                raw_transactions.append((txn, season))
        elif data_type == "game_weeks":
            week_calendar_by_season[season] = sorted(
                (_int_or_none(w.get("week")), str(w.get("end")))
                for w in data.get("game_weeks", [])
                if _int_or_none(w.get("week")) is not None and w.get("end")
            )

    # Replace per-season owner ids (a guid or, usually, a reassignable slot number) with each
    # person's stable cross-season id, and key the member rows the same way so the TEAMS join
    # (primaryOwner = member id) still resolves each team's display name for its season.
    owner_by_team = resolve_yahoo_owner_identities(
        {**(identity_teams or {}), **teams_records}
    )
    raw_owner_by_team = {
        (season, team.get("team_key")): team.get("manager_id")
        for season, record in teams_records.items()
        for team in record.get("teams") or []
    }
    stable_owner_by_raw: dict[tuple[str, Any], str] = {}
    for team in all_teams:
        key = (team["season"], team["id"])
        owner = owner_by_team.get(key)
        if owner is not None:
            stable_owner_by_raw[(team["season"], raw_owner_by_team.get(key))] = owner
            team["owners"] = [owner]
            team["primaryOwner"] = owner
    for member in all_members:
        member["id"] = stable_owner_by_raw.get(
            (member["season"], member["id"]), member["id"]
        )
    # Per season: the onboarder's raw owner id (what the Yahoo members proxy returns) → stable
    # id, over every known season, so a migration mapping can be translated.
    yahoo_owner_ids_by_season: dict[str, dict[str, str]] = defaultdict(dict)
    for season, record in {**(identity_teams or {}), **teams_records}.items():
        for team in record.get("teams") or []:
            stable = owner_by_team.get((season, team.get("team_key")))
            if stable is not None and team.get("manager_id") is not None:
                yahoo_owner_ids_by_season[season][team["manager_id"]] = stable

    # Dedupe members by (id, season) so the TEAMS join is 1:1.
    seen_members = set()
    deduped_members = []
    for member in all_members:
        key = (member["id"], member["season"])
        if key not in seen_members:
            seen_members.add(key)
            deduped_members.append(member)
    all_members = deduped_members

    # Attach final ranks resolved from standings.
    for team in all_teams:
        team["rankCalculatedFinal"] = rank_by_season.get((team["season"], team["id"]))

    # Build ESPN-shaped matchup rows (with starter/bench lineups joined from rosters).
    tiers = _classify_yahoo_playoff_tiers(matchup_items)
    for matchup, tier in zip(matchup_items, tiers):
        teams = matchup.get("teams", [])
        if len(teams) < 2:
            continue  # bye week / incomplete matchup
        season = matchup["season"]
        week = str(matchup.get("week"))
        team_a, team_b = teams[0], teams[1]
        a_id, b_id = team_a.get("team_key"), team_b.get("team_key")
        a_score, b_score = (
            _to_float(team_a.get("points")),
            _to_float(team_b.get("points")),
        )
        winner_key = matchup.get("winner_team_key")
        if winner_key:
            winner, loser = winner_key, (b_id if winner_key == a_id else a_id)
        elif a_score > b_score:
            winner, loser = a_id, b_id
        elif b_score > a_score:
            winner, loser = b_id, a_id
        else:
            winner = loser = "TIE"

        a_starters, a_bench = _yahoo_lineups(roster_lookup, season, a_id, week)
        b_starters, b_bench = _yahoo_lineups(roster_lookup, season, b_id, week)
        all_matchups.append(
            {
                "team_a_id": a_id,
                "team_a_score": a_score,
                "team_a_starters": a_starters,
                "team_a_bench": a_bench,
                "team_b_id": b_id,
                "team_b_score": b_score,
                "team_b_starters": b_starters,
                "team_b_bench": b_bench,
                "playoff_tier_type": tier,
                "winner": winner,
                "loser": loser,
                "week": week,
                "season": season,
            }
        )

    annotate_playoff_rounds(all_matchups, league_settings_by_season)
    brackets = _build_espn_brackets(all_matchups)
    seasons = {item["season"] for item in raw_data}
    player_scoring_totals = compile_yahoo_player_scoring_totals(
        player_stats, player_metadata, seasons
    )
    player_by_key = {
        key: {"name": meta.get("name"), "position": meta.get("position")}
        for key, meta in player_metadata.items()
    }
    transactions = compile_yahoo_transactions(
        raw_transactions=raw_transactions,
        team_map=build_yahoo_team_map(all_members, all_teams),
        player_by_key=player_by_key,
        week_calendar_by_season=week_calendar_by_season,
    )
    return {
        "members": all_members,
        "teams": all_teams,
        "matchups": all_matchups,
        "brackets": brackets,
        "draft_picks": all_draft_picks,
        "player_scoring_totals": player_scoring_totals,
        "transactions": transactions,
        "league_name_by_season": league_name_by_season,
        "league_settings_by_season": league_settings_by_season,
        "yahoo_owner_ids_by_season": dict(yahoo_owner_ids_by_season),
    }


def _int_or_none(value: Any) -> int | None:
    """Best-effort int coercion returning None on failure (Yahoo returns numbers as strings)."""
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _trace_sleeper_championship_path(entries: list[dict]) -> set | None:
    """
    Identify the match IDs on the championship path of a Sleeper winners bracket.

    The championship game (position == 1) and every match feeding into it via the
    t1_from/t2_from links form the championship path. All other winners-bracket
    games are consolation games (3rd place, 5th place, etc.), analogous to ESPN's
    WINNERS_CONSOLATION_LADDER tier.

    Args:
        entries: Winners-bracket entry dicts, each with m, p, t1_from, and t2_from.

    Returns:
        The set of match IDs on the championship path, or None if the championship
        game (position == 1) is absent and the path cannot be determined.
    """
    by_id = {e["m"]: e for e in entries if e.get("m") is not None}
    final = next((e for e in entries if e.get("p") == 1), None)
    if final is None or final.get("m") is None:
        return None
    path: set = set()
    stack = [final["m"]]
    while stack:
        match_id = stack.pop()
        if match_id is None or match_id in path or match_id not in by_id:
            continue
        path.add(match_id)
        for from_key in ("t1_from", "t2_from"):
            ref = by_id[match_id].get(from_key)
            if isinstance(ref, dict):
                stack.extend(ref.values())
    return path


def _backfill_sleeper_from_links(entries: list[dict]) -> None:
    """
    Reconstruct missing ``t1_from``/``t2_from`` feeder links on Sleeper winners-bracket entries.

    Some Sleeper leagues only populate ``t1_from``/``t2_from`` on the final round,
    leaving earlier rounds with concrete roster IDs and no feeder links. Both the
    championship-path trace and the frontend's bracket visual rely on a complete
    chain of links, so this fills the gaps by matching each team to the prior-round
    game it came from — mirroring how :func:`_build_espn_brackets` derives ESPN
    feeder links from round + winner/loser membership.

    A team on a bye has no prior-round game, so its side is left without a link —
    exactly what the frontend uses to render a bye card and what the trace treats as
    a path terminus. Links Sleeper already provided are preserved (never
    overwritten), keeping any loser-fed consolation links intact.

    Args:
        entries: Winners-bracket entry dicts for a single season, each with m, r,
            t1, t2, w, l (and optionally t1_from/t2_from). Mutated in place.
    """
    # (team_id, round) -> {"w"|"l": match_id}: how that team exited that round.
    team_round_result: dict[tuple, dict] = {}
    for entry in entries:
        match_id, round_num = entry.get("m"), entry.get("r")
        if match_id is None or round_num is None:
            continue
        winner, loser = entry.get("w"), entry.get("l")
        if winner is not None and winner != "TIE":
            team_round_result[(winner, round_num)] = {"w": match_id}
        if loser is not None and loser != "TIE":
            team_round_result[(loser, round_num)] = {"l": match_id}

    for entry in entries:
        round_num = entry.get("r")
        if round_num is None or round_num <= 1:
            continue
        for team_key, from_key in (("t1", "t1_from"), ("t2", "t2_from")):
            if from_key in entry:
                continue  # preserve links Sleeper already provided
            prev = team_round_result.get((entry.get(team_key), round_num - 1))
            if prev is not None:
                entry[from_key] = prev


def _register_sleeper_raw_data(
    raw_data: list[dict],
    player_metadata: dict,
    player_stats: dict | None = None,
) -> dict[str, list[dict]]:
    """
    Parse raw Sleeper API data into grouped lists ready for DuckDB registration.

    Args:
        raw_data: List of dicts with keys: season, data_type, data.
        player_metadata: Mapping of Sleeper player ID to metadata dict (full_name, position, etc.).
        player_stats: Mapping of player_id → season → stat_name → value (from S3).

    Returns:
        Dict with keys 'users', 'rosters', 'matchups', 'brackets', 'draft_picks', and
        'player_scoring_totals', each mapping to a list of row dicts.
    """
    bracket_by_season: dict[str, dict[frozenset, dict]] = defaultdict(dict)
    all_brackets: list[dict] = []
    # Winners-bracket entries per season, collected so we can trace the
    # championship path and flag off-path games as winners consolation games.
    winners_entries_by_season: dict[str, list[dict]] = defaultdict(list)
    # Total winners-bracket rounds per season. Sleeper lists every round up front (later
    # rounds before their teams are known), so this is read before unseeded entries are
    # skipped and stays correct mid-playoffs.
    winners_total_rounds_by_season: dict[str, int] = {}
    for item in raw_data:
        if item["data_type"] in ("playoff_bracket", "losers_bracket"):
            # A season with no playoffs yet carries an empty (or absent) bracket;
            # `or []` guards against a null payload so it yields no rows, not a crash.
            for entry in item["data"] or []:
                round_num = _int_or_none(entry.get("r"))
                if item["data_type"] == "playoff_bracket" and round_num is not None:
                    winners_total_rounds_by_season[item["season"]] = max(
                        winners_total_rounds_by_season.get(item["season"], 0), round_num
                    )
                t1, t2 = entry.get("t1"), entry.get("t2")
                if t1 is None or t2 is None:
                    continue
                if item["data_type"] == "losers_bracket":
                    bracket_by_season[item["season"]][frozenset([t1, t2])] = {
                        "tier": "LOSERS_BRACKET",
                    }
                    all_brackets.append(
                        {
                            "match_id": entry.get("m"),
                            "round": entry.get("r"),
                            "team_1": t1,
                            "team_2": t2,
                            "winner": entry.get("w"),
                            "loser": entry.get("l"),
                            "position": entry.get("p"),
                            "bracket_type": "LOSERS_BRACKET",
                            "team_1_from": json.dumps(entry["t1_from"])
                            if "t1_from" in entry
                            else None,
                            "team_2_from": json.dumps(entry["t2_from"])
                            if "t2_from" in entry
                            else None,
                            "season": item["season"],
                        }
                    )
                else:
                    # Winners-bracket rows are emitted after the from-link backfill
                    # below so both the rows and the championship-path trace see a
                    # complete feeder chain, even when Sleeper omits early-round links.
                    winners_entries_by_season[item["season"]].append(entry)

    # Classify winners-bracket games: those on the championship path are
    # WINNERS_BRACKET; the rest (3rd place, 5th place, etc.) are
    # WINNERS_CONSOLATION_LADDER, mirroring ESPN's consolation tier.
    for season, entries in winners_entries_by_season.items():
        _backfill_sleeper_from_links(entries)
        championship_ids = _trace_sleeper_championship_path(entries)
        for entry in entries:
            all_brackets.append(
                {
                    "match_id": entry.get("m"),
                    "round": entry.get("r"),
                    "team_1": entry["t1"],
                    "team_2": entry["t2"],
                    "winner": entry.get("w"),
                    "loser": entry.get("l"),
                    "position": entry.get("p"),
                    "bracket_type": "WINNERS_BRACKET",
                    "team_1_from": json.dumps(entry["t1_from"])
                    if "t1_from" in entry
                    else None,
                    "team_2_from": json.dumps(entry["t2_from"])
                    if "t2_from" in entry
                    else None,
                    "season": season,
                }
            )
            if championship_ids is None:
                # Championship game not yet known; fall back to position heuristic.
                position = entry.get("p")
                on_path = position is None or position == 1
            else:
                on_path = entry.get("m") in championship_ids
            tier = "WINNERS_BRACKET" if on_path else "WINNERS_CONSOLATION_LADDER"
            bracket_by_season[season][frozenset([entry["t1"], entry["t2"]])] = {
                "tier": tier,
                "round": _int_or_none(entry.get("r")),
            }

    # Pre-pass: collect roster_positions and the playoff start week per season so
    # matchup processing can assign the correct slot label (e.g. "FLEX") to each
    # starter and classify regular-season vs. playoff games. A pre-pass is needed
    # because league_settings items can appear after matchups items in raw_data.
    roster_positions_by_season: dict[str, list[str]] = {}
    playoff_week_start_by_season: dict[str, int] = {}
    num_playoff_teams_by_season: dict[str, int] = {}
    settings_seasons: set[str] = set()
    for item in raw_data:
        if item["data_type"] == "league_settings":
            settings_seasons.add(item["season"])
            rp = item["data"].get("roster_positions")
            if rp:
                roster_positions_by_season[item["season"]] = rp
            settings = item["data"].get("settings", {})
            pws = settings.get("playoff_week_start")
            if isinstance(pws, int) and pws > 0:
                playoff_week_start_by_season[item["season"]] = pws
            npt = settings.get("playoff_teams")
            if isinstance(npt, int) and npt > 0:
                num_playoff_teams_by_season[item["season"]] = npt

    all_users, all_rosters, all_matchups, all_draft_picks = [], [], [], []
    # Completed transactions paired with their season, resolved after the loop once
    # all_users/all_rosters are fully built (needed for roster → team resolution).
    raw_transactions: list[tuple[dict, str]] = []
    league_name_by_season: dict[str, str] = {}
    scoring_settings_by_season: dict[str, dict] = {}
    for item in raw_data:
        if item["data_type"] == "users":
            for record in item["data"]:
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                all_users.append(record_copy)
        elif item["data_type"] == "rosters":
            for record in item["data"]:
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                all_rosters.append(record_copy)
        elif item["data_type"].startswith("matchups"):
            bracket = bracket_by_season[item["season"]]
            season = item["season"]
            week = int(item["data_type"].split("week")[1])
            paired: dict[int, list[dict]] = defaultdict(list)
            for entry in item["data"]:
                paired[entry["matchup_id"]].append(entry)
            for teams in paired.values():
                if len(teams) != 2:
                    continue
                team_a, team_b = teams[0], teams[1]
                team_a_score = team_a.get("points", 0.0)
                team_b_score = team_b.get("points", 0.0)
                if float(team_a_score) > float(team_b_score):
                    winner = team_a["roster_id"]
                    loser = team_b["roster_id"]
                elif float(team_b_score) > float(team_a_score):
                    winner = team_b["roster_id"]
                    loser = team_a["roster_id"]
                else:
                    winner = "TIE"
                    loser = "TIE"
                pair = frozenset([team_a["roster_id"], team_b["roster_id"]])
                # Use the league's configured playoff start week; fall back to the
                # historical default when the setting is unavailable.
                default_start = 15 if int(season) >= 2021 else 14
                playoff_week_start = playoff_week_start_by_season.get(
                    season, default_start
                )
                if int(week) < playoff_week_start:
                    playoff_tier_type = "NONE"
                elif not bracket:
                    # No playoff bracket recorded for this season (e.g. a Sleeper season
                    # whose winners/losers bracket endpoints returned null). Without a
                    # bracket we can't tell which games are playoff games, so leave them
                    # regular rather than defaulting every playoff-week game to
                    # LOSERS_BRACKET.
                    playoff_tier_type = "NONE"
                else:
                    bracket_entry = bracket.get(pair)
                    playoff_tier_type = (
                        bracket_entry["tier"] if bracket_entry else "LOSERS_BRACKET"
                    )
                # Winners-bracket games take their round from the Sleeper bracket, which
                # already accounts for multi-week rounds (backend/data-processing-pipeline).
                playoff_round_num = playoff_total_rounds = None
                if playoff_tier_type == "WINNERS_BRACKET":
                    playoff_round_num = bracket_entry["round"]
                    playoff_total_rounds = winners_total_rounds_by_season.get(season)
                team_a_starters_stats, team_a_starter_ids = (
                    compile_sleeper_starter_stats(
                        starters=team_a.get("starters", []),
                        starters_points=team_a.get("starters_points", []),
                        player_metadata=player_metadata,
                        roster_positions=roster_positions_by_season.get(season),
                    )
                )
                team_b_starters_stats, team_b_starter_ids = (
                    compile_sleeper_starter_stats(
                        starters=team_b.get("starters", []),
                        starters_points=team_b.get("starters_points", []),
                        player_metadata=player_metadata,
                        roster_positions=roster_positions_by_season.get(season),
                    )
                )
                team_a_bench_stats = compile_sleeper_bench_stats(
                    players=team_a.get("players", []),
                    players_points=team_a.get("players_points", {}),
                    starter_ids=team_a_starter_ids,
                    player_metadata=player_metadata,
                )
                team_b_bench_stats = compile_sleeper_bench_stats(
                    players=team_b.get("players", []),
                    players_points=team_b.get("players_points", {}),
                    starter_ids=team_b_starter_ids,
                    player_metadata=player_metadata,
                )
                all_matchups.append(
                    {
                        "team_a_roster_id": team_a["roster_id"],
                        "team_a_points": team_a_score,
                        "team_a_starters": team_a_starters_stats,
                        "team_a_bench": team_a_bench_stats,
                        "team_b_roster_id": team_b["roster_id"],
                        "team_b_points": team_b_score,
                        "team_b_starters": team_b_starters_stats,
                        "team_b_bench": team_b_bench_stats,
                        "playoff_tier_type": playoff_tier_type,
                        "playoff_round_num": playoff_round_num,
                        "playoff_total_rounds": playoff_total_rounds,
                        "winner": winner,
                        "loser": loser,
                        "team_a_week": week,
                        "team_a_season": item["season"],
                    }
                )
        elif item["data_type"].startswith("transactions"):
            # Only completed transactions are surfaced (backend/sleeper-transactions); failed waiver
            # claims and other non-complete records are dropped.
            for record in item["data"]:
                if record.get("status") == "complete":
                    raw_transactions.append((record, item["season"]))
        elif item["data_type"] == "draft_picks":
            for record in item["data"]:
                record_copy = record.copy()
                record_copy["season"] = item["season"]
                all_draft_picks.append(record_copy)
        elif item["data_type"] == "league_settings":
            league_name = item["data"].get("name")
            if league_name:
                league_name_by_season[item["season"]] = league_name
            scoring_settings_by_season[item["season"]] = item["data"].get(
                "scoring_settings", {}
            )

    player_scoring_totals = compile_sleeper_player_scoring_totals(
        player_stats=player_stats or {},
        scoring_settings_by_season=scoring_settings_by_season,
        player_metadata=player_metadata,
    )

    transactions = compile_sleeper_transactions(
        raw_transactions=raw_transactions,
        player_metadata=player_metadata,
        roster_team_map=build_sleeper_roster_team_map(all_users, all_rosters),
    )

    league_settings_by_season = {
        season: build_league_settings_row(
            season=season,
            playoff_week_start=playoff_week_start_by_season.get(season),
            num_playoff_teams=num_playoff_teams_by_season.get(season),
        )
        for season in settings_seasons
    }

    return {
        "users": all_users,
        "rosters": all_rosters,
        "matchups": all_matchups,
        "brackets": all_brackets,
        "draft_picks": all_draft_picks,
        "player_scoring_totals": player_scoring_totals,
        "transactions": transactions,
        "league_name_by_season": league_name_by_season,
        "league_settings_by_season": league_settings_by_season,
    }


# Column dtypes used to register an empty view when a grouped data_type has no rows.
# Only views that (a) can legitimately be empty for a valid league and (b) are still
# referenced by downstream DuckDB queries need an entry here. Without an entry, an empty
# grouped list becomes a 0-column DataFrame that DuckDB refuses to register ("Need a
# DataFrame with at least one column"), crashing the whole run. Numeric columns must be
# declared numeric where downstream arithmetic binds against the empty view (e.g. the
# seeding math in the TEAMS/PLAYOFF_BRACKET transforms reads `brackets.position`).
_EMPTY_VIEW_DTYPES: dict[str, dict[str, str]] = {
    "brackets": {
        "match_id": "float64",
        "round": "float64",
        "team_1": "float64",
        "team_2": "float64",
        "winner": "float64",
        "loser": "float64",
        "position": "float64",
        "bracket_type": "object",
        "team_1_from": "object",
        "team_2_from": "object",
        "season": "object",
    },
    # A Sleeper league whose onboarded seasons carry no completed transactions yields an
    # empty `transactions` list. The TRANSACTIONS transform is a `SELECT * FROM transactions`
    # passthrough (no arithmetic), so object columns suffice; it simply produces no rows and
    # writes no TRANSACTIONS#{season} item (backend/sleeper-transactions). Columns mirror the transaction row shape
    # built by compile_sleeper_transactions.
    "transactions": {
        "season": "object",
        "transaction_id": "object",
        "type": "object",
        "week": "object",
        "created": "object",
        "roster_ids": "object",
        "teams": "object",
        "adds": "object",
        "drops": "object",
        "draft_picks": "object",
        "waiver_bid": "object",
    },
    # A Sleeper league onboarded before its first games are played (e.g. a new season
    # created in the preseason) has no accumulated player stats in S3 yet, so
    # compile_sleeper_player_scoring_totals returns no rows. The DRAFT (SLEEPER)
    # transform still references `player_scoring_totals` — LEFT JOINing draft_picks
    # against it and doing arithmetic on `total_points` (VORP, RANK ... ORDER BY
    # total_points) — so register a typed, empty frame: `total_points` must stay
    # numeric for that math, the rest are string columns. DRAFT then binds and simply
    # yields draft rows with no scoring for that season. Columns mirror the row shape
    # built by compile_sleeper_player_scoring_totals.
    "player_scoring_totals": {
        "player_id": "object",
        "player_name": "object",
        "position": "object",
        "total_points": "float64",
        "season": "object",
    },
}


def register_raw_data(
    raw_data: list[dict],
    con: duckdb.DuckDBPyConnection,
    platform: str,
    player_metadata: dict | None = None,
    player_stats: dict | None = None,
    identity_teams: dict[str, dict] | None = None,
) -> dict[str, list[dict]]:
    """
    Register raw API response data as DuckDB views, grouped by data_type.

    Each view is named after its data_type (e.g. 'members', 'teams')
    and contains all seasons for that type.

    Args:
        raw_data: List of dicts with keys: season, data_type, data.
        con: A DuckDB connection object.
        platform: The fantasy platform the data originates from (e.g. 'ESPN', 'SLEEPER').
        player_metadata: Sleeper player ID → metadata mapping; only used when platform is SLEEPER.
        player_stats: Sleeper player ID → season → stat mapping; only used when platform is SLEEPER.
        identity_teams: Yahoo only — season → ``teams`` record data for the league's seasons not in
            ``raw_data``, so cross-season owner identities stay consistent on incremental runs.

    Returns:
        Dict containing the grouped data, including league_name_by_season for ESPN leagues.
    """
    if platform == "ESPN":
        grouped = _register_espn_raw_data(raw_data)
    elif platform == "SLEEPER":
        grouped = _register_sleeper_raw_data(
            raw_data,
            player_metadata=player_metadata or {},
            player_stats=player_stats or {},
        )
    elif platform == "YAHOO":
        grouped = _register_yahoo_raw_data(
            raw_data,
            player_metadata=player_metadata or {},
            player_stats=player_stats or {},
            identity_teams=identity_teams,
        )
    else:
        raise ValueError(f"Unsupported platform: {platform}")

    for data_type, rows in grouped.items():
        # Season-keyed metadata dicts (not row lists) are returned in `grouped` for the
        # writer, but they are not DuckDB views and must not be registered as such.
        if data_type in (
            "league_name_by_season",
            "league_settings_by_season",
            "yahoo_owner_ids_by_season",
        ):
            continue
        if not rows and data_type in _EMPTY_VIEW_DTYPES:
            # DuckDB cannot register a 0-column frame, and downstream queries reference
            # the `brackets` view by name (the TEAMS/PLAYOFF_BRACKET transforms) even when
            # a season legitimately has no playoff bracket. Register a typed, empty frame so
            # those queries bind (numeric columns must stay numeric for the seeding math)
            # and simply produce no rows -> no PLAYOFF_BRACKET item for that season.
            df = pd.DataFrame(
                {
                    col: pd.Series(dtype=dt)
                    for col, dt in _EMPTY_VIEW_DTYPES[data_type].items()
                }
            )
        else:
            if not rows:
                # An empty grouped list becomes a 0-column DataFrame that DuckDB refuses
                # to register ("Need a DataFrame with at least one column"), which crashes
                # the whole run. Log the offending view up front so the failure is
                # attributable without reconstructing it from the raw payload; the fix is
                # to add the view to _EMPTY_VIEW_DTYPES if it can legitimately be empty.
                logger.error(
                    "No rows for view '%s'; registering it as a 0-column DataFrame will "
                    "fail. Add it to _EMPTY_VIEW_DTYPES if this view can legitimately be "
                    "empty for a valid league.",
                    data_type,
                )
            df = pd.DataFrame(rows)
        try:
            con.register(data_type, df)
        except duckdb.InvalidInputException:
            logger.error(
                "Failed to register view '%s' with DuckDB (%d columns, %d rows).",
                data_type,
                len(df.columns),
                len(df),
            )
            raise

    return grouped


# Per-item payload cap for chunked views. DynamoDB's hard limit is 400 KB (keys +
# attribute names + values); 300 KB leaves generous headroom for the PK/SK strings,
# attribute names, and DynamoDB's numeric/string encoding overhead.
MAX_ITEM_DATA_BYTES = 300 * 1024


def _row_size_bytes(row: dict) -> int:
    """Approximate serialized byte size of a sanitized row.

    ``sanitize_value`` turns floats into ``Decimal``, which the default JSON encoder
    cannot serialize, so ``default=str`` renders those (and any other exotic value) as
    a conservative string proxy. The value only needs to be a stable, slightly-generous
    estimate — the cap already carries headroom.
    """
    return len(json.dumps(row, default=str).encode("utf-8"))


def split_rows_into_chunks(rows: list[dict]) -> list[list[dict]]:
    """Pack rows into chunks whose serialized payload stays under ``MAX_ITEM_DATA_BYTES``.

    Rows are kept in order and never dropped or duplicated. Every chunk holds at least
    one row; a single row larger than the cap becomes its own chunk (DynamoDB then
    rejects that one row, which is the correct, visible failure rather than an infinite
    loop). An empty input yields no chunks.

    Args:
        rows: Sanitized row dicts for a single sort key.

    Returns:
        A list of row-lists, each destined for one DynamoDB item.
    """
    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_size = 0
    for row in rows:
        size = _row_size_bytes(row)
        if current and current_size + size > MAX_ITEM_DATA_BYTES:
            chunks.append(current)
            current = []
            current_size = 0
        current.append(row)
        current_size += size
    if current:
        chunks.append(current)
    return chunks


def dataframe_to_dynamo_items(
    rel: duckdb.DuckDBPyRelation,
    schema: KeySchema,
) -> list[dict]:
    """
    Convert a DuckDB relation to a list of DynamoDB-ready items.

    Args:
        rel: A DuckDB relation (query result).
        schema: The KeySchema defining how PK/SK are constructed.

    Returns:
        List of dicts ready for boto3 put_item / batch_writer.
    """
    rows = rel.fetchall()
    columns = [desc[0] for desc in rel.description]
    row_dicts = [dict(zip(columns, row)) for row in rows]
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row_dict in row_dicts:
        sk = schema.sk(row_dict)
        grouped[sk].append({k: sanitize_value(v) for k, v in row_dict.items()})

    items = []
    for sk, group_rows in grouped.items():
        if schema.chunked:
            # A large sort key (transactions) is split across size-bounded items with a
            # zero-padded chunk index so lexical SK order matches numeric order and the
            # begins_with read returns the chunks in order.
            for index, chunk in enumerate(split_rows_into_chunks(group_rows)):
                items.append(
                    {
                        "PK": schema.pk,
                        "SK": f"{sk}#{index:04d}",
                        "data": chunk,
                    }
                )
        else:
            items.append(
                {
                    "PK": schema.pk,
                    "SK": sk,
                    "data": group_rows,
                }
            )

    return items


# Set on a PLATFORM_MIGRATION#<from>#YAHOO item once its destination owner ids are translated.
YAHOO_MIGRATION_RESOLVED_ATTR = "yahoo_owner_ids_resolved"
# Platforms a league can migrate *to* Yahoo from. The mapping keys are known, so they are read
# with GetItem (the processor role is not granted dynamodb:Query).
_YAHOO_MIGRATION_SOURCES = ("ESPN", "SLEEPER")


def translate_yahoo_migration_mappings(
    canonical_league_id: str, stable_owner_by_raw_id: dict[str, str]
) -> None:
    """Rewrite an untranslated Yahoo migration mapping onto stable owner ids, once.

    The migration's ``newPlatformOwnerId`` values come from the Yahoo members proxy, i.e. the
    per-season raw owner id (usually a slot number) of the destination season. Each is mapped
    through ``stable_owner_by_raw_id`` (that season's raw → stable ids); ``__not_returning__``
    and unknown ids are left unchanged. The item is then flagged so later runs, whose latest
    season may have reassigned slots, never translate it again (backend/data-processing-pipeline).
    """
    if not stable_owner_by_raw_id:
        return
    pk = f"LEAGUE#{canonical_league_id}"
    for source in _YAHOO_MIGRATION_SOURCES:
        sk = f"PLATFORM_MIGRATION#{source}#YAHOO"
        item = table.get_item(Key={"PK": pk, "SK": sk}).get("Item")
        if not item or item.get(YAHOO_MIGRATION_RESOLVED_ATTR):
            continue
        translated = [
            {
                **entry,
                "newPlatformOwnerId": stable_owner_by_raw_id.get(
                    entry.get("newPlatformOwnerId"), entry.get("newPlatformOwnerId")
                ),
            }
            for entry in item.get("data") or []
        ]
        try:
            table.update_item(
                Key={"PK": pk, "SK": sk},
                UpdateExpression="SET #d = :d, #r = :t",
                ConditionExpression="attribute_not_exists(#r)",
                ExpressionAttributeNames={
                    "#d": "data",
                    "#r": YAHOO_MIGRATION_RESOLVED_ATTR,
                },
                ExpressionAttributeValues={":d": translated, ":t": True},
            )
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            continue
        logger.info("Translated Yahoo migration mapping %s to stable owner ids", sk)


def write_items(
    items: list[dict],
) -> None:
    """
    Batch-write items to DynamoDB, handling the 25-item limit automatically.

    Args:
        items: List of dicts from dataframe_to_dynamo_items().
    """
    with table.batch_writer() as writer:
        for item in items:
            writer.put_item(Item=item)

    logger.info("Wrote %d items to %s", len(items), table.name)


def delete_items(pk: str, sks: list[str]) -> None:
    """
    Batch-delete items by PK/SK, handling the 25-item limit automatically.

    Deleting a non-existent key is a harmless no-op, so callers may pass keys that
    may or may not exist.

    Args:
        pk: The partition key shared by every key to delete.
        sks: The sort keys to delete under ``pk``.
    """
    if not sks:
        return
    with table.batch_writer() as writer:
        for sk in sks:
            writer.delete_item(Key={"PK": pk, "SK": sk})

    logger.info("Deleted %d items from %s", len(sks), table.name)


def write_metadata_items(
    league_id: str, refresh: bool, league_name: str | None = None
) -> None:
    """
    Persists league METADATA (name, last refresh time) and marks the job COMPLETED.

    Job status lives in the JOB_STATUS item (keyed by correlation_id), so the
    success signal is written there; this function only updates the durable
    METADATA attributes (league_name, last_refresh_at).

    Args:
        league_id: The league ID for which the metadata is being written.
        refresh: Whether this is a refresh operation (vs initial onboarding).
        league_name: Optional league name to include in the metadata.
    """
    update_parts = []
    expression_values: dict[str, Any] = {}
    if refresh:
        now_iso = datetime.datetime.now(datetime.UTC).isoformat()
        update_parts.append("last_refresh_at = :lra")
        expression_values[":lra"] = {"S": now_iso}
    if league_name:
        update_parts.append("league_name = :league_name")
        expression_values[":league_name"] = {"S": league_name}

    if update_parts:
        ddb_client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": table.name,
                        "Key": {
                            "PK": {"S": f"LEAGUE#{league_id}"},
                            "SK": {"S": "METADATA"},
                        },
                        "UpdateExpression": "SET " + ", ".join(update_parts),
                        "ExpressionAttributeValues": expression_values,
                    }
                }
            ]
        )

    write_job_status(correlation_id_var.get(), "COMPLETED")


def lambda_handler(event, context) -> None:
    """
    Main handler function for processing raw API data fetched by onboarder.

    Args:
        event: The event data that triggered the Lambda function.
        context: The context in which the Lambda function is running.
    """
    logger.info("Starting league onboarding process execution.")
    logger.info("Event data: %s", event)
    logger.info("Context data: %s", context)

    try:
        _lambda_handler_impl(event, context)
    except Exception as e:
        publish_failure(str(e))
        # correlation_id is set from the manifest metadata once it is read; if the
        # failure happened before then it is empty and the write is skipped.
        write_job_status(correlation_id_var.get(), "FAILED", failure_code="PROCESSING")
        raise


def _lambda_handler_impl(event, context) -> None:
    try:
        record = event["Records"][0]
        put_request_principal = record["userIdentity"]["principalId"].split(":")[-1]
        bucket = record["s3"]["bucket"]["name"]
        key = record["s3"]["object"]["key"]
        # The exact manifest version this event is for. Another writer (the Yahoo lineup
        # backfill's self-copy) can replace the manifest before this run reads it, so the run
        # must read its own version or it would act on the other write's metadata.
        version_id = record["s3"]["object"].get("versionId")
    except (KeyError, IndexError) as e:
        raise ValueError(f"Unexpected S3 event structure: missing key {e}") from e

    logger.info("Put request principal: %s", put_request_principal)
    if put_request_principal == "s3-replication":
        logger.info(
            "Lambda triggered by replication event, no further processing needed."
        )
        return
    canonical_league_id = key.split("/")[1]

    previous_version_id = get_previous_version_id(
        bucket=bucket, key=key, version_id=version_id
    )
    logger.info(
        "Triggering version ID for %s: %s; previous version ID: %s",
        key,
        version_id,
        previous_version_id,
    )

    get_kwargs = {"Bucket": bucket, "Key": key}
    if version_id:
        get_kwargs["VersionId"] = version_id
    manifest_response = s3_client.get_object(**get_kwargs)
    manifest = json.loads(manifest_response["Body"].read().decode("utf-8"))
    logger.info("Successfully read manifest file")

    manifest_metadata = manifest_response.get("Metadata", {})
    correlation_id_var.set(manifest_metadata.get("correlation_id", ""))
    # A backfill re-onboard (backend/sleeper-transactions) sets reprocess_all so every season in the manifest
    # is rebuilt from the raw season files already in S3, rather than only the latest
    # season the normal refresh diff would select.
    reprocess_all = manifest_metadata.get("reprocess_all") == "true"
    # The Yahoo lineup backfill (backend/yahoo-lineup-backfill) re-triggers the processor for
    # exactly the season(s) whose lineups it just filled in.
    reprocess_seasons = [
        s for s in manifest_metadata.get("reprocess_seasons", "").split(",") if s
    ]

    # Continue the onboarder's trace across the S3 event (backend/otel-tracing): the heavy
    # processing and its DynamoDB/S3 child spans hang off this span. A no-op when
    # tracing is disabled.
    with traced_handler("processor.handle", carrier=manifest_metadata):
        _process_manifest(
            bucket=bucket,
            key=key,
            canonical_league_id=canonical_league_id,
            previous_version_id=previous_version_id,
            manifest=manifest,
            reprocess_all=reprocess_all,
            reprocess_seasons=reprocess_seasons,
        )


def _process_manifest(
    *,
    bucket: str,
    key: str,
    canonical_league_id: str,
    previous_version_id: str | None,
    manifest: dict,
    reprocess_all: bool,
    reprocess_seasons: list[str] | None = None,
) -> None:
    """Build and persist every precomputed view for the onboarded league.

    Split out from :func:`_lambda_handler_impl` so the work runs inside the
    ``processor.handle`` span that continues the onboarder's trace (backend/otel-tracing).
    """
    platform = next(iter(manifest))
    all_seasons = manifest[platform]
    prefix = "/".join(key.split("/")[:2])

    if reprocess_seasons:
        seasons_to_process = [s for s in all_seasons if s in set(reprocess_seasons)]
    else:
        previous_seasons = None
        if previous_version_id and not reprocess_all:
            previous_manifest = read_s3_object(
                bucket=bucket, key=key, version_id=previous_version_id
            )
            previous_seasons = previous_manifest.get(platform, [])

        seasons_to_process = resolve_seasons_to_process(
            current_seasons=all_seasons,
            previous_seasons=previous_seasons,
        )
    logger.info(
        "Seasons to process: %s (all seasons in manifest: %s)",
        seasons_to_process,
        all_seasons,
    )

    raw_data: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=10) as executor:
        future_to_season = {
            executor.submit(read_s3_object, bucket, f"{prefix}/{s}.json"): s
            for s in seasons_to_process
        }
        failed_seasons = []
        for future in as_completed(future_to_season):
            season = future_to_season[future]
            try:
                season_data = future.result()
                raw_data.extend(season_data)
                logger.info("Successfully processed season %s", season)
            except Exception as exc:  # noqa: BLE001 — isolate one season's failure
                logger.error("Season %s generated an exception: %s", season, exc)
                failed_seasons.append(season)

    if failed_seasons:
        raise RuntimeError(f"Failed to load seasons from S3: {failed_seasons}")

    # Yahoo owner identities are resolved across every season, so an incremental run also needs
    # the teams records of the seasons it is not rebuilding (backend/data-processing-pipeline).
    identity_teams: dict[str, dict] = {}
    if platform == "YAHOO":
        identity_teams = read_yahoo_identity_teams(
            bucket,
            prefix,
            [s for s in all_seasons if s not in set(seasons_to_process)],
        )

    if platform == "YAHOO":
        raw_data = merge_yahoo_lineup_stores(
            raw_data,
            {
                season: read_yahoo_lineup_store(bucket, prefix, season)
                for season in seasons_to_process
            },
        )

    player_metadata: dict = {}
    player_stats: dict = {}
    # Sleeper and Yahoo both resolve player names/scoring from a platform-specific S3 cache
    # produced by a separate refresher; ESPN resolves inline and needs no cache.
    _player_cache_keys = {
        "SLEEPER": (
            "player-metadata/sleeper_nfl_players.json",
            "player-stats/sleeper_nfl_player_stats.json",
        ),
        "YAHOO": (
            "player-metadata/yahoo_nfl_players.json",
            "player-stats/yahoo_nfl_player_stats.json",
        ),
    }
    if platform in _player_cache_keys:
        metadata_key, stats_key = _player_cache_keys[platform]
        try:
            player_metadata = read_s3_object(bucket=bucket, key=metadata_key)
            logger.info(
                "Loaded %s player metadata (%d players)", platform, len(player_metadata)
            )
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
                logger.warning(
                    "%s player metadata not found in S3; player names/positions will be null",
                    platform,
                )
            else:
                raise

        try:
            player_stats = read_s3_object(bucket=bucket, key=stats_key)
            logger.info(
                "Loaded %s player stats (%d players)", platform, len(player_stats)
            )
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
                logger.warning(
                    "%s player stats not found in S3; draft scoring totals will be unavailable",
                    platform,
                )
            else:
                raise

    con = duckdb.connect()
    grouped = register_raw_data(
        raw_data=raw_data,
        con=con,
        platform=platform,
        player_metadata=player_metadata,
        player_stats=player_stats,
        identity_teams=identity_teams,
    )

    if platform == "YAHOO":
        latest_season = max(all_seasons, key=lambda s: _int_or_none(s) or 0)
        translate_yahoo_migration_mappings(
            canonical_league_id,
            (grouped.get("yahoo_owner_ids_by_season") or {}).get(latest_season, {}),
        )

    # Extract league name from most recent season
    league_name = None
    if "league_name_by_season" in grouped:
        league_name_by_season = grouped["league_name_by_season"]
        if league_name_by_season:
            most_recent_season = max(league_name_by_season.keys())
            league_name = league_name_by_season[most_recent_season]

    TEAMS_SCHEMA = KeySchema(
        pk=f"LEAGUE#{canonical_league_id}",
        sk=lambda row: f"TEAMS#{row['season']}",
        entity_type=EntityType.TEAMS,
    )

    MATCHUPS_SCHEMA = KeySchema(
        pk=f"LEAGUE#{canonical_league_id}",
        sk=lambda row: f"MATCHUPS#{row['season']}#WEEK#{int(row['week']):02d}",
        entity_type=EntityType.MATCHUPS,
    )

    STANDINGS_SCHEMA = KeySchema(
        pk=f"LEAGUE#{canonical_league_id}",
        sk=lambda row: f"STANDINGS#{row['season']}",
        entity_type=EntityType.STANDINGS,
    )

    PLAYOFF_BRACKET_SCHEMA = KeySchema(
        pk=f"LEAGUE#{canonical_league_id}",
        sk=lambda row: f"PLAYOFF_BRACKET#{row['season']}",
        entity_type=EntityType.PLAYOFF_BRACKET,
    )

    WEEKLY_STANDINGS_SCHEMA = KeySchema(
        pk=f"LEAGUE#{canonical_league_id}",
        sk=lambda row: f"WEEKLY_STANDINGS#{row['season']}",
        entity_type=EntityType.WEEKLY_STANDINGS,
    )

    DRAFT_SCHEMA = KeySchema(
        pk=f"LEAGUE#{canonical_league_id}",
        sk=lambda row: f"DRAFT#{row['season']}",
        entity_type=EntityType.DRAFT,
    )

    schemas = [
        TEAMS_SCHEMA,
        MATCHUPS_SCHEMA,
        STANDINGS_SCHEMA,
        WEEKLY_STANDINGS_SCHEMA,
        PLAYOFF_BRACKET_SCHEMA,
        DRAFT_SCHEMA,
    ]

    platform_specific_schemas = [
        TEAMS_SCHEMA,
        MATCHUPS_SCHEMA,
        PLAYOFF_BRACKET_SCHEMA,
        DRAFT_SCHEMA,
    ]

    # Transactions are built for both Sleeper (backend/sleeper-transactions) and ESPN
    # (backend/espn-transactions); the compile step is what's platform-specific. The view
    # is skipped when a league has no transactions, so it is built conditionally.
    if grouped.get("transactions"):
        TRANSACTIONS_SCHEMA = KeySchema(
            pk=f"LEAGUE#{canonical_league_id}",
            sk=lambda row: f"TRANSACTIONS#{row['season']}",
            entity_type=EntityType.TRANSACTIONS,
            # A season's transactions are unbounded and can exceed the DynamoDB per-item
            # size limit, so they are split across chunked TRANSACTIONS#{season}#{chunk}
            # items (see split_rows_into_chunks / dataframe_to_dynamo_items).
            chunked=True,
        )
        schemas.append(TRANSACTIONS_SCHEMA)
        platform_specific_schemas.append(TRANSACTIONS_SCHEMA)

    for schema in schemas:
        logger.info("Converting %s data to DynamoDB items.", schema.entity_type)
        if schema in platform_specific_schemas:
            rel = con.sql(QUERIES[schema.entity_type.value][platform])
        else:
            rel = con.sql(QUERIES[schema.entity_type.value])
        con.register(f"{schema.entity_type.value}_output", rel)
        if schema.chunked:
            # Delete any legacy bare {ENTITY}#{season} item (written before chunking)
            # before writing this run's chunks, so a reprocessed league never holds a
            # bare item alongside chunk items — the prefix read matches both and would
            # otherwise double the season's rows. Only the seasons being rewritten in
            # this run (seasons_to_process) are touched; other seasons' items are left
            # untouched and keep resolving through the backward-compatible prefix read.
            delete_items(
                pk=schema.pk,
                sks=[
                    f"{schema.entity_type.value}#{season}"
                    for season in seasons_to_process
                ],
            )
        write_items(
            items=dataframe_to_dynamo_items(rel=rel, schema=schema),
        )

    # LEAGUE_SETTINGS is a tiny per-season key/value view extracted directly from the
    # platform settings blob (not a DuckDB transform), so it is written on its own.
    league_settings_by_season = grouped.get("league_settings_by_season", {})
    if league_settings_by_season:
        write_items(
            items=[
                {
                    "PK": f"LEAGUE#{canonical_league_id}",
                    "SK": f"LEAGUE_SETTINGS#{season}",
                    "data": [
                        {
                            k: sanitize_value(v)
                            for k, v in row.items()
                            if k not in _PRIVATE_SETTINGS_KEYS
                        }
                    ],
                }
                for season, row in league_settings_by_season.items()
            ],
        )

    # A lineup-backfill rebuild of an older season is not a data refresh: it must not bump
    # last_refresh_at (which drives the refresh cooldown) or rename the league after that
    # older season.
    write_metadata_items(
        league_id=canonical_league_id,
        refresh=previous_version_id is not None and not reprocess_seasons,
        league_name=None if reprocess_seasons else league_name,
    )
