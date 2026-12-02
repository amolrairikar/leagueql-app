import json
import uuid

import botocore.exceptions
import requests
from onboarding_service import OnboardingService
from sleeper_client import resolve_sleeper_canonical_league_id
from utils import UpstreamAuthError, correlation_id_var, logger, publish_failure
from writer import write_pending_league_lookup
from yahoo_client import resolve_yahoo_canonical_league_id

from common.espn_credentials import ESPNReauthRequired
from common.espn_credentials import from_env as espn_credentials_from_env
from common.job_status import (
    SYSTEMIC_FAILURE_CODES,
    classify_http_error,
    write_job_status,
)
from common.tracing import init_tracing, traced_handler
from common.yahoo_tokens import YahooReauthRequired

# Continue the trace started upstream (API or league refresh) → Better Stack (backend/otel-tracing).
# A no-op unless tracing is configured, so tests / unconfigured envs are unaffected.
init_tracing("leagueql-onboarder")


def _classify_runtime_error(exc: RuntimeError, body: dict) -> str:
    """Map a fetch ``RuntimeError`` to a failure code.

    ``UpstreamAuthError`` (every season rejected with 401/403) on an ESPN league means the
    cookies were rejected, so it is the non-paging ``ESPN_AUTH``; anything else is ``UPSTREAM``
    (backend/league-onboarding).
    """
    if isinstance(exc, UpstreamAuthError) and body.get("platform") == "ESPN":
        return "ESPN_AUTH"
    return "UPSTREAM"


def _flag_rejected_stored_credentials(
    failure_code: str, stored_credentials: tuple[str, int | None] | None
) -> None:
    """Flag the owner's stored ESPN cookies when this run used them and ESPN rejected them.

    ``stored_credentials`` is ``(owner_user_id, updated_at)`` for a scheduled refresh that used
    stored cookies, else ``None`` (user-supplied cookies are never flagged). Best-effort: a
    failure is logged and never changes the recorded failure (backend/espn-credential-storage).
    """
    if failure_code != "ESPN_AUTH" or stored_credentials is None:
        return
    owner_user_id, version = stored_credentials
    try:
        if espn_credentials_from_env().mark_auth_failed(owner_user_id, version):
            logger.warning("Flagged stored ESPN credentials as rejected by ESPN")
    except Exception as e:  # noqa: BLE001 — best-effort flag
        logger.error("Failed to flag rejected ESPN credentials: %s", e)


def _record_failure(
    request_type: str,
    failure_code: str,
    body: dict | None = None,
    canonical_league_id: str | None = None,
    error_detail: str | None = None,
    stored_credentials: tuple[str, int | None] | None = None,
) -> None:
    """Write a FAILED JOB_STATUS item so the failure reaches the user (best-effort).

    Systemic failure codes (see ``SYSTEMIC_FAILURE_CODES`` — our fault / actionable)
    additionally publish an SNS alert. Expected user errors (INVALID_INPUT,
    ESPN_AUTH, NOT_FOUND) are recorded for the user but never page us. Centralizing
    the decision here keeps it keyed off the classified ``failure_code``, so an
    HTTPError classified as ESPN_AUTH/NOT_FOUND no longer triggers an alert. An ESPN_AUTH
    from a run that used stored cookies also flags those cookies as rejected.
    """
    body = body or {}
    league_id = body.get("leagueId")
    _flag_rejected_stored_credentials(failure_code, stored_credentials)
    write_job_status(
        correlation_id_var.get(),
        "FAILED",
        request_type or "ONBOARD",
        failure_code=failure_code,
        league_id=str(league_id) if league_id else None,
        platform=body.get("platform"),
        canonical_league_id=canonical_league_id,
    )
    if failure_code in SYSTEMIC_FAILURE_CODES:
        publish_failure(
            error_detail or f"{request_type or 'ONBOARD'} failed: {failure_code}",
            platform=body.get("platform"),
            league_id=str(league_id) if league_id else None,
        )


def lambda_handler(event, context) -> dict[str, str | int]:
    """Entry point: continue the upstream trace (backend/otel-tracing), then run the onboarder.

    Wraps :func:`_handle` in a span that continues the trace carried in
    ``event["trace_context"]`` (a no-op when tracing is disabled) and force-flushes
    spans before returning, since the Lambda freezes between invocations.

    Args:
        event: The event data that triggered the Lambda function.
        context: The context in which the Lambda function is running.

    Returns:
        dict: A response indicating the success of the operation.
    """
    with traced_handler("onboarder.handle", carrier=event.get("trace_context")):
        return _handle(event, context)


def _handle(event, context) -> dict[str, str | int]:
    """
    Main handler function for league onboarder.

    Args:
        event: The event data that triggered the Lambda function.
        context: The context in which the Lambda function is running.

    Returns:
        dict: A response indicating the success of the operation.
    """
    correlation_id = event.get("correlation_id") or str(uuid.uuid4())
    correlation_id_var.set(correlation_id)

    try:
        body = event["body"]
        request_type = event["requestType"]
    except KeyError as e:
        logger.error("Missing required field in event: %s", e)
        return {
            "statusCode": 400,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": f"Missing required event field: {e}",
                }
            ),
        }
    # NOTE: We cannot log the event due to the potential for sensitive ESPN cookies
    logger.info(
        "Starting league onboarding: request_type=%s platform=%s league_id=%s",
        event.get("requestType"),
        event.get("body", {}).get("platform"),
        event.get("body", {}).get("leagueId"),
    )
    logger.info("Context data: %s", context)

    canonical_league_id = event.get("canonicalLeagueId")
    is_new_season_refresh = False

    # Sleeper renews a league each season under a brand-new league ID linked back to the
    # prior season via previous_league_id. When we don't already know the canonical league
    # — for either an ONBOARD or a REFRESH — walk that chain to see whether this ID is a
    # renewal of a league we have already onboarded (backend/league-onboarding / backend/league-refresh):
    #   * chain resolves an existing canonical -> the league is already onboarded and this
    #     is just a new season to register, so fold it into the new-season-refresh path
    #     (register the new league ID's LEAGUE_LOOKUP against the existing canonical and
    #     never write a second METADATA record);
    #   * no match on ONBOARD -> a genuinely new league; fall through and mint a canonical;
    #   * no match on REFRESH -> the league was never onboarded; 404 as before.
    if (
        request_type in ("ONBOARD", "REFRESH")
        and not canonical_league_id
        and body.get("platform") == "SLEEPER"
    ):
        logger.info(
            "Sleeper %s received with no canonical league ID; walking previous_league_id chain for league %s",
            request_type,
            body.get("leagueId"),
        )
        try:
            canonical_league_id = resolve_sleeper_canonical_league_id(
                new_league_id=str(body["leagueId"])
            )
        except requests.exceptions.HTTPError as e:
            logger.error("HTTP error resolving Sleeper canonical league ID: %s", e)
            _record_failure(
                request_type, classify_http_error(e), body, error_detail=str(e)
            )
            return {
                "statusCode": 502,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": "An upstream service error occurred.",
                    }
                ),
            }
        except Exception as e:  # noqa: BLE001 — surface any failure as a handled error
            logger.error(
                "Unexpected error resolving Sleeper canonical league ID: %s", e
            )
            _record_failure(request_type, "INTERNAL", body, error_detail=str(e))
            return {
                "statusCode": 500,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": "An internal server error occurred.",
                    }
                ),
            }

        if canonical_league_id:
            # Already-onboarded league, new season. Reuse the existing canonical and take
            # the new-season-refresh write path so the original METADATA (owner, members,
            # onboarded_at) is preserved instead of overwritten — an ONBOARD of a renewal
            # is handled exactly like a refresh.
            is_new_season_refresh = True
            request_type = "REFRESH"
            logger.info(
                "Resolved canonical_league_id=%s for new Sleeper season; handling as new-season refresh (is_new_season_refresh=True)",
                canonical_league_id,
            )
        elif request_type == "REFRESH":
            logger.warning(
                "Could not resolve canonical league ID for Sleeper league %s; league has not been onboarded",
                body.get("leagueId"),
            )
            _record_failure(request_type, "NOT_FOUND", body)
            return {
                "statusCode": 404,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": f"League {body.get('leagueId')} has not been onboarded on SLEEPER platform",
                    }
                ),
            }
        else:
            logger.info(
                "Sleeper league %s is not a renewal of an onboarded league; proceeding as a new onboard",
                body.get("leagueId"),
            )

    owner_user_id = event.get("ownerUserId")

    # Yahoo issues a new league ID each season, linking seasons via the ``renew`` pointer. An
    # ONBOARD of a league ID we don't know yet may be a renewal of an already-onboarded league
    # (backend/league-onboarding): walk its renew chain against LEAGUE_LOOKUP using the owner's
    # linked token. A hit is folded into the new-season-refresh path exactly like a Sleeper
    # renewal (the owner of the existing canonical league is intentionally not compared); a miss
    # falls through and mints a brand-new league.
    if (
        request_type == "ONBOARD"
        and not canonical_league_id
        and body.get("platform") == "YAHOO"
        and owner_user_id
    ):
        logger.info(
            "Yahoo ONBOARD received with no canonical league ID; walking renew chain for league %s",
            body.get("leagueId"),
        )
        try:
            canonical_league_id = resolve_yahoo_canonical_league_id(
                league_id=str(body["leagueId"]), owner_user_id=owner_user_id
            )
        except YahooReauthRequired as e:
            logger.warning(
                "Yahoo link missing or revoked while resolving renewal for league %s: %s",
                body.get("leagueId"),
                e,
            )
            _record_failure(request_type, "YAHOO_AUTH", body)
            return {
                "statusCode": 401,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": "Yahoo account must be re-linked.",
                    }
                ),
            }
        except ValueError as e:
            # Entered league isn't among the user's Yahoo leagues: not a renewal we can resolve.
            # Fall through so OnboardingService raises the same error and records the failure
            # exactly as it did before renewal resolution existed.
            logger.warning("Could not resolve Yahoo renewal, continuing: %s", e)
        except (
            requests.exceptions.HTTPError,
            botocore.exceptions.ClientError,
        ) as e:
            logger.error("Error resolving Yahoo canonical league ID: %s", e)
            code = (
                classify_http_error(e)
                if isinstance(e, requests.exceptions.HTTPError)
                else "INTERNAL"
            )
            _record_failure(request_type, code, body, error_detail=str(e))
            return {
                "statusCode": 502,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": "An upstream service error occurred.",
                    }
                ),
            }

        if canonical_league_id:
            is_new_season_refresh = True
            request_type = "REFRESH"
            logger.info(
                "Resolved canonical_league_id=%s for new Yahoo season; handling as new-season refresh (is_new_season_refresh=True)",
                canonical_league_id,
            )

    auto_refresh = body.get("autoRefresh")

    # ESPN scheduled auto-refresh path: the league_refresh Lambda invokes an ESPN REFRESH with
    # the owner id but no cookies. Resolve the owner's stored (encrypted) ESPN cookies so the
    # fetch can proceed without the user re-entering them. A user-initiated onboard/refresh
    # supplies the cookies in the body and skips this (backend/espn-credential-storage). No stored
    # cookies (or a re-auth signal) surfaces as the non-paging ESPN_AUTH failure.
    espn_s2_cookie = body.get("s2")
    swid_cookie = body.get("swid")
    # (owner_user_id, updated_at) of the stored cookies this run used, so an ESPN rejection can
    # flag exactly that version for the owner (backend/espn-credential-storage).
    stored_credentials: tuple[str, int | None] | None = None
    if (
        body.get("platform") == "ESPN"
        and not espn_s2_cookie
        and not swid_cookie
        and owner_user_id
    ):
        try:
            swid_cookie, espn_s2_cookie, stored_version = (
                espn_credentials_from_env().get_stored_credentials(owner_user_id)
            )
            stored_credentials = (owner_user_id, stored_version)
        except ESPNReauthRequired as e:
            logger.warning(
                "No stored ESPN cookies for owner of league %s; recording ESPN_AUTH: %s",
                body.get("leagueId"),
                e,
            )
            _record_failure(request_type, "ESPN_AUTH", body, canonical_league_id)
            return {
                "statusCode": 401,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": "ESPN credentials are required and were not found.",
                    }
                ),
            }

    # Backfill refetch-all (backend/league-refresh): honored only on a REFRESH (after Sleeper
    # renewal resolution). It re-fetches every season, so it always reprocesses every season.
    refetch_all = bool(event.get("refetchAll")) and request_type == "REFRESH"
    if refetch_all:
        logger.info("refetchAll set: re-fetching every season of the league's history")

    try:
        onboarding_service = OnboardingService(
            league_id=str(body["leagueId"]),
            platform=body["platform"],
            latest_season=body.get("season"),
            espn_s2_cookie=espn_s2_cookie,
            swid_cookie=swid_cookie,
            request_type=request_type,
            canonical_league_id=canonical_league_id,
            is_new_season_refresh=is_new_season_refresh,
            owner_user_id=owner_user_id,
            reprocess_all=bool(event.get("reprocessAll")) or refetch_all,
            auto_refresh=auto_refresh,
            refetch_all=refetch_all,
        )
    except KeyError as e:
        logger.error("Missing required field in request body: %s", e)
        _record_failure(request_type, "INVALID_INPUT", body, canonical_league_id)
        return {
            "statusCode": 400,
            "body": json.dumps({"status": "failed", "error_msg": str(e)}),
        }
    except ValueError as e:
        logger.error(
            "Incorrect value error while initializing onboarding service: %s", e
        )
        _record_failure(request_type, "INVALID_INPUT", body, canonical_league_id)
        return {
            "statusCode": 400,
            "body": json.dumps({"status": "failed", "error_msg": str(e)}),
        }
    except requests.exceptions.HTTPError as e:
        logger.error(
            "Request error occurred fetching data while initializing onboarding service: %s",
            e,
        )
        _record_failure(
            request_type,
            classify_http_error(e),
            body,
            canonical_league_id,
            error_detail=str(e),
            stored_credentials=stored_credentials,
        )
        return {
            "statusCode": 502,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": "An upstream service error occurred.",
                }
            ),
        }
    except RuntimeError as e:
        logger.error(
            "Runtime error occurred while initializing onboarding service: %s", e
        )
        _record_failure(
            request_type,
            _classify_runtime_error(e, body),
            body,
            canonical_league_id,
            error_detail=str(e),
            stored_credentials=stored_credentials,
        )
        return {
            "statusCode": 502,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": "An upstream service error occurred.",
                }
            ),
        }

    logger.info(
        "OnboardingService initialized: canonical_league_id=%s",
        onboarding_service.canonical_league_id,
    )

    # A Sleeper league whose only resolvable season(s) have not started yet
    # (pre_draft/drafting) yields no usable seasons — see sleeper_client. There is
    # nothing to fetch, process, or write. For ONBOARD this is a user error (the
    # league hasn't begun); for REFRESH/MIGRATE it is a no-op success (the league
    # keeps its existing data).
    if not onboarding_service.client.get_seasons():
        league_id = body.get("leagueId")
        if request_type == "ONBOARD":
            logger.warning(
                "ONBOARD for league %s resolved no started seasons; nothing to onboard",
                league_id,
            )
            _record_failure(
                request_type,
                "NOT_STARTED",
                body,
                onboarding_service.canonical_league_id,
            )
            return {
                "statusCode": 400,
                "body": json.dumps(
                    {
                        "status": "failed",
                        "error_msg": "League has not started a season yet.",
                    }
                ),
            }
        # Renewed Sleeper season resolved to an existing league but hasn't started yet.
        # Persist the new league ID as a pending LEAGUE_LOOKUP so the scheduled
        # auto-refresh (backend/scheduled-sleeper-auto-refresh) can poll it and attach the season automatically once it
        # begins — Sleeper only links seasons backwards, so without this the new ID would
        # be forgotten. Only on first discovery (is_new_season_refresh); a later poll of
        # an already-pending ID passes the canonical in and leaves the record untouched.
        pending_season = (
            onboarding_service.client.get_pending_season()
            if is_new_season_refresh
            else None
        )
        if is_new_season_refresh and pending_season:
            write_pending_league_lookup(
                league_id=str(league_id),
                platform=body["platform"],
                canonical_league_id=onboarding_service.canonical_league_id,
                pending_season=pending_season,
            )
        logger.info(
            "%s for league %s resolved no started seasons; treating as no-op success",
            request_type,
            league_id,
        )
        write_job_status(
            correlation_id_var.get(),
            "COMPLETED",
            request_type,
            league_id=str(league_id) if league_id else None,
            platform=body.get("platform"),
            canonical_league_id=onboarding_service.canonical_league_id,
        )
        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "status": "succeeded",
                    "canonical_league_id": onboarding_service.canonical_league_id,
                }
            ),
        }

    try:
        onboarding_service.run()
    except KeyError as e:
        logger.error("Missing required environment variable: %s", e)
        _record_failure(
            request_type,
            "INTERNAL",
            body,
            onboarding_service.canonical_league_id,
            error_detail=str(e),
        )
        return {
            "statusCode": 500,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": "An internal server error occurred.",
                }
            ),
        }
    except requests.exceptions.HTTPError as e:
        logger.error("HTTP error occurred while running onboarding service: %s", e)
        _record_failure(
            request_type,
            classify_http_error(e),
            body,
            onboarding_service.canonical_league_id,
            error_detail=str(e),
            stored_credentials=stored_credentials,
        )
        return {
            "statusCode": 502,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": "An upstream service error occurred.",
                }
            ),
        }
    except RuntimeError as e:
        logger.error("Runtime error occurred while running onboarding service: %s", e)
        _record_failure(
            request_type,
            _classify_runtime_error(e, body),
            body,
            onboarding_service.canonical_league_id,
            error_detail=str(e),
            stored_credentials=stored_credentials,
        )
        return {
            "statusCode": 502,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": "An upstream service error occurred.",
                }
            ),
        }
    except Exception as e:  # noqa: BLE001 — surface any failure as a handled error
        logger.error(
            "Unexpected error occurred while running onboarding service: %s", e
        )
        _record_failure(
            request_type,
            "INTERNAL",
            body,
            onboarding_service.canonical_league_id,
            error_detail=str(e),
        )
        return {
            "statusCode": 500,
            "body": json.dumps(
                {
                    "status": "failed",
                    "error_msg": "An internal server error occurred.",
                }
            ),
        }

    # Persist the owner's ESPN cookies for reuse by the scheduled refresh when they opted in
    # (backend/league-onboarding). Only on a user-initiated ESPN onboard/refresh that supplied
    # cookies (a scheduled refresh passes autoRefresh=None and reuses already-stored cookies).
    # Best-effort: a storage failure is logged but never fails the refresh the user just ran.
    if (
        auto_refresh
        and body.get("platform") == "ESPN"
        and owner_user_id
        and espn_s2_cookie
        and swid_cookie
    ):
        try:
            espn_credentials_from_env().store_credentials(
                owner_user_id, swid_cookie, espn_s2_cookie
            )
            logger.info("Stored ESPN credentials for scheduled auto-refresh")
        except Exception as e:  # noqa: BLE001 — best-effort credential persistence
            logger.error("Failed to store ESPN credentials for auto-refresh: %s", e)

    logger.info("Ending league onboarding process execution.")
    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "status": "succeeded",
                "canonical_league_id": onboarding_service.canonical_league_id,
            }
        ),
    }
