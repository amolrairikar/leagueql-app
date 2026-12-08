"""
Read-only check for leagues that were re-onboarded as new leagues.

Lists recently onboarded leagues with their onboard time, and flags any that share a
name or owner with another league.

Usage:
    uv run python scripts/utility_scripts/check_recent_onboards.py --env prod --days 42
"""

import argparse
import datetime
from collections import Counter, defaultdict

import boto3
from boto3.dynamodb.conditions import Key


def query_all(table, **kwargs) -> list[dict]:
    items: list[dict] = []
    while True:
        response = table.query(**kwargs)
        items.extend(response["Items"])
        if "LastEvaluatedKey" not in response:
            return items
        kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", choices=("dev", "prod"), default="dev")
    parser.add_argument("--days", type=int, default=42)
    args = parser.parse_args()

    table = boto3.resource("dynamodb").Table(f"leagueql-table-{args.env}")
    leagues = query_all(
        table, IndexName="GSI3", KeyConditionExpression=Key("SK").eq("METADATA")
    )

    by_name: dict[str, list[str]] = defaultdict(list)
    by_owner: dict[str, list[str]] = defaultdict(list)
    for league in leagues:
        canonical_id = league["PK"].removeprefix("LEAGUE#")
        if name := league.get("league_name", "").strip().casefold():
            by_name[name].append(canonical_id)
        if owner := league.get("owner_user_id"):
            by_owner[owner].append(canonical_id)

    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=args.days)
    weekdays: Counter[str] = Counter()

    print(f"{len(leagues)} leagues total. Onboarded in the last {args.days} days:\n")
    for league in sorted(leagues, key=lambda item: item["onboarded_at"]):
        onboarded = datetime.datetime.fromisoformat(league["onboarded_at"])
        if onboarded < cutoff:
            continue
        canonical_id = league["PK"].removeprefix("LEAGUE#")
        weekdays[onboarded.astimezone().strftime("%a")] += 1

        lookups = query_all(
            table,
            IndexName="GSI1",
            KeyConditionExpression=Key("canonical_league_id").eq(canonical_id),
        )
        ids = [item["PK"].removeprefix("LEAGUE#") for item in lookups]
        same_name = by_name.get(league.get("league_name", "").strip().casefold(), [])
        same_owner = by_owner.get(league.get("owner_user_id"), [])

        print(f"{onboarded:%a %Y-%m-%d %H:%M} UTC  {league.get('league_name')!r}")
        print(f"    canonical={canonical_id} owner={league.get('owner_user_id')}")
        print(f"    lookups={ids or 'NONE (orphan)'}")
        for label, matches in (("name", same_name), ("owner", same_owner)):
            if others := [m for m in matches if m != canonical_id]:
                print(f"    SAME {label.upper()} as: {others}")

    print(f"\nNew leagues by local weekday: {dict(weekdays)}")


if __name__ == "__main__":
    main()
