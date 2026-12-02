"""Tests for onboarder/handler.py."""

import json
from unittest.mock import ANY, MagicMock, patch

import pytest
import requests


class TestTraceContextPropagation:
    """The handler continues the upstream trace carried in the event (backend/otel-tracing)."""

    def test_handler_continues_trace_from_event_carrier(self, onboarder_handler):
        event = {"trace_context": {"traceparent": "00-abc-def-01"}}
        with (
            patch.object(
                onboarder_handler, "_handle", return_value={"statusCode": 200}
            ) as impl,
            patch.object(onboarder_handler, "traced_handler") as th,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result == {"statusCode": 200}
        th.assert_called_once_with(
            "onboarder.handle", carrier={"traceparent": "00-abc-def-01"}
        )
        impl.assert_called_once_with(event, ANY)

    def test_handler_passes_none_carrier_when_absent(self, onboarder_handler):
        with (
            patch.object(
                onboarder_handler, "_handle", return_value={"statusCode": 200}
            ),
            patch.object(onboarder_handler, "traced_handler") as th,
        ):
            onboarder_handler.lambda_handler({}, MagicMock())
        th.assert_called_once_with("onboarder.handle", carrier=None)


class TestLambdaHandlerMissingFields:
    def test_missing_body_returns_400(self, onboarder_handler):
        result = onboarder_handler.lambda_handler(
            {"requestType": "ONBOARD"}, MagicMock()
        )
        assert result["statusCode"] == 400
        assert "Missing required event field" in json.loads(result["body"])["error_msg"]

    def test_missing_request_type_returns_400(self, onboarder_handler):
        result = onboarder_handler.lambda_handler(
            {"body": {"leagueId": "123"}}, MagicMock()
        )
        assert result["statusCode"] == 400


class TestLambdaHandlerSleeperRefreshNoCanonicalId:
    def test_canonical_id_resolved_successfully(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "body": {"leagueId": "new-lg", "platform": "SLEEPER"},
        }
        mock_svc = MagicMock()
        mock_svc.canonical_league_id = "canonical-abc"

        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value="canonical-abc",
            ),
            patch.object(
                onboarder_handler,
                "OnboardingService",
                return_value=mock_svc,
            ),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200

    def test_canonical_id_not_found_returns_404(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "body": {"leagueId": "new-lg", "platform": "SLEEPER"},
        }
        with patch.object(
            onboarder_handler,
            "resolve_sleeper_canonical_league_id",
            return_value=None,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 404

    def test_http_error_in_canonical_resolution_returns_502(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "body": {"leagueId": "new-lg", "platform": "SLEEPER"},
        }
        with patch.object(
            onboarder_handler,
            "resolve_sleeper_canonical_league_id",
            side_effect=requests.exceptions.HTTPError("err"),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502

    def test_generic_error_in_canonical_resolution_returns_500(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "body": {"leagueId": "new-lg", "platform": "SLEEPER"},
        }
        with patch.object(
            onboarder_handler,
            "resolve_sleeper_canonical_league_id",
            side_effect=RuntimeError("unexpected"),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 500


class TestLambdaHandlerSleeperOnboardRenewal:
    """A Sleeper ONBOARD walks the previous_league_id chain too: a renewal of an
    already-onboarded league must reuse the existing canonical (no duplicate METADATA),
    while a genuinely new league mints a fresh one."""

    def test_onboard_renewal_reuses_existing_canonical_as_refresh(
        self, onboarder_handler
    ):
        # Onboarding a renewed Sleeper season whose prior season is already onboarded
        # resolves the existing canonical and is folded into the new-season-refresh path.
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "new-season-lg", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value="canonical-abc",
            ),
            patch.object(
                onboarder_handler, "OnboardingService", return_value=svc
            ) as mock_cls,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["canonical_league_id"] == "canonical-abc"
        assert kwargs["is_new_season_refresh"] is True
        # Folded into the refresh write path so the original METADATA is preserved.
        assert kwargs["request_type"] == "REFRESH"

    def test_onboard_new_league_mints_fresh_canonical(self, onboarder_handler):
        # No prior season resolves, so ONBOARD proceeds as a brand-new league: the
        # canonical is minted inside OnboardingService, not reused, and it stays ONBOARD.
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "brand-new-lg", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "minted-uuid"
        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value=None,
            ),
            patch.object(
                onboarder_handler, "OnboardingService", return_value=svc
            ) as mock_cls,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["canonical_league_id"] is None
        assert kwargs["is_new_season_refresh"] is False
        assert kwargs["request_type"] == "ONBOARD"

    def test_onboard_renewal_not_started_registers_pending_and_noops(
        self, onboarder_handler
    ):
        # A renewed season still in the offseason (no started seasons) resolves the
        # existing canonical and, folded into REFRESH, is a no-op success rather than a
        # NOT_STARTED failure — but the new league ID is registered as pending so the
        # auto-refresh can attach the season once it flips to in_season.
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "new-season-lg", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.client.get_seasons.return_value = []
        svc.client.get_pending_season.return_value = "2026"
        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value="canonical-abc",
            ),
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
            patch.object(
                onboarder_handler, "write_pending_league_lookup"
            ) as mock_pending,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        assert json.loads(result["body"])["status"] == "succeeded"
        svc.run.assert_not_called()
        assert mock_wjs.call_args.args[1] == "COMPLETED"
        mock_pending.assert_called_once_with(
            league_id="new-season-lg",
            platform="SLEEPER",
            canonical_league_id="canonical-abc",
            pending_season="2026",
        )

    def test_pending_refresh_poll_not_yet_started_leaves_record_untouched(
        self, onboarder_handler
    ):
        # The auto-refresh polls an already-pending ID by passing the canonical in, so
        # the chain walk is skipped (is_new_season_refresh stays False). While the season
        # is still not started it is a no-op that must NOT rewrite the pending lookup.
        event = {
            "requestType": "REFRESH",
            "correlation_id": "corr-1",
            "canonicalLeagueId": "canonical-abc",
            "body": {"leagueId": "new-season-lg", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.client.get_seasons.return_value = []
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
            patch.object(
                onboarder_handler, "write_pending_league_lookup"
            ) as mock_pending,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        assert mock_wjs.call_args.args[1] == "COMPLETED"
        mock_pending.assert_not_called()

    def test_renewal_not_started_without_pending_season_skips_registration(
        self, onboarder_handler
    ):
        # Defensive: if the skipped season carried no resolvable season number, no
        # pending lookup is written (its marker requires a value) — still a no-op success.
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "new-season-lg", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.client.get_seasons.return_value = []
        svc.client.get_pending_season.return_value = None
        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value="canonical-abc",
            ),
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status"),
            patch.object(
                onboarder_handler, "write_pending_league_lookup"
            ) as mock_pending,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        mock_pending.assert_not_called()


class TestLambdaHandlerServiceInitErrors:
    def test_key_error_in_init_returns_400(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        with patch.object(
            onboarder_handler, "OnboardingService", side_effect=KeyError("leagueId")
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 400

    def test_value_error_in_init_returns_400(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "YAHOO"},
        }
        with patch.object(
            onboarder_handler,
            "OnboardingService",
            side_effect=ValueError("Unsupported platform"),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 400

    def test_http_error_in_init_returns_502(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "ESPN", "season": "2024"},
        }
        with patch.object(
            onboarder_handler,
            "OnboardingService",
            side_effect=requests.exceptions.HTTPError("403"),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502

    def test_runtime_error_in_init_returns_502(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        with patch.object(
            onboarder_handler,
            "OnboardingService",
            side_effect=RuntimeError("API failure"),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502


class TestLambdaHandlerRunErrors:
    def _make_service_mock(self, run_side_effect):
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.run.side_effect = run_side_effect
        return svc

    def test_key_error_during_run_returns_500(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = self._make_service_mock(KeyError("S3_BUCKET_NAME"))
        with patch.object(onboarder_handler, "OnboardingService", return_value=svc):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 500

    def test_runtime_error_during_run_returns_502(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = self._make_service_mock(RuntimeError("S3 error"))
        with patch.object(onboarder_handler, "OnboardingService", return_value=svc):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502

    def test_http_error_during_run_returns_502(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "ESPN", "season": "2024"},
        }
        err = requests.exceptions.HTTPError("503")
        err.response = MagicMock(status_code=503)
        svc = self._make_service_mock(err)
        with patch.object(onboarder_handler, "OnboardingService", return_value=svc):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502

    def test_generic_exception_during_run_returns_500(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = self._make_service_mock(Exception("unexpected"))
        with patch.object(onboarder_handler, "OnboardingService", return_value=svc):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 500

    def test_reprocess_all_forwarded_to_service(self, onboarder_handler):
        # backend/sleeper-transactions: the backfill flag on the invoke payload reaches OnboardingService.
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "canonical-abc",
            "reprocessAll": True,
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        with patch.object(
            onboarder_handler, "OnboardingService", return_value=svc
        ) as mock_cls:
            onboarder_handler.lambda_handler(event, MagicMock())
        assert mock_cls.call_args.kwargs["reprocess_all"] is True

    def test_refetch_all_forwarded_on_refresh_and_forces_reprocess(
        self, onboarder_handler
    ):
        # backend/league-refresh: a refetch-all REFRESH re-fetches every season and must
        # rebuild every season's views even without reprocessAll on the payload.
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "canonical-abc",
            "refetchAll": True,
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        with patch.object(
            onboarder_handler, "OnboardingService", return_value=svc
        ) as mock_cls:
            onboarder_handler.lambda_handler(event, MagicMock())
        assert mock_cls.call_args.kwargs["refetch_all"] is True
        assert mock_cls.call_args.kwargs["reprocess_all"] is True

    def test_refetch_all_defaults_false(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "canonical-abc",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        with patch.object(
            onboarder_handler, "OnboardingService", return_value=svc
        ) as mock_cls:
            onboarder_handler.lambda_handler(event, MagicMock())
        assert mock_cls.call_args.kwargs["refetch_all"] is False
        assert mock_cls.call_args.kwargs["reprocess_all"] is False

    @pytest.mark.parametrize("request_type", ["ONBOARD", "MIGRATE"])
    def test_refetch_all_ignored_outside_refresh(self, onboarder_handler, request_type):
        event = {
            "requestType": request_type,
            "canonicalLeagueId": "canonical-abc",
            "refetchAll": True,
            "body": {"leagueId": "123", "platform": "ESPN", "season": "2024"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        with patch.object(
            onboarder_handler, "OnboardingService", return_value=svc
        ) as mock_cls:
            onboarder_handler.lambda_handler(event, MagicMock())
        assert mock_cls.call_args.kwargs["refetch_all"] is False
        assert mock_cls.call_args.kwargs["reprocess_all"] is False


class TestLambdaHandlerNoStartedSeasons:
    """A league that resolves to no started seasons (only pre_draft/drafting) is a
    user error for ONBOARD and a no-op success for REFRESH/MIGRATE."""

    def _make_service_mock(self):
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.client.get_seasons.return_value = []
        return svc

    def test_onboard_no_started_seasons_returns_400_not_started(
        self, onboarder_handler
    ):
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = self._make_service_mock()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 400
        svc.run.assert_not_called()
        args, kwargs = mock_wjs.call_args
        assert args[1] == "FAILED"
        assert kwargs["failure_code"] == "NOT_STARTED"

    def test_refresh_no_started_seasons_returns_200_completed(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "correlation_id": "corr-1",
            "canonicalLeagueId": "canonical-abc",
            "body": {"leagueId": "league-2026", "platform": "SLEEPER"},
        }
        svc = self._make_service_mock()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 200
        assert json.loads(result["body"])["status"] == "succeeded"
        svc.run.assert_not_called()
        assert mock_wjs.call_args.args[1] == "COMPLETED"

    def test_espn_onboard_undrafted_only_season_returns_400_not_started(
        self, onboarder_handler
    ):
        # A brand-new ESPN league whose only season has not drafted resolves to no
        # seasons and hits the same platform-generic NOT_STARTED path as Sleeper.
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "ESPN", "latestSeason": "2026"},
        }
        svc = self._make_service_mock()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 400
        svc.run.assert_not_called()
        args, kwargs = mock_wjs.call_args
        assert args[1] == "FAILED"
        assert kwargs["failure_code"] == "NOT_STARTED"

    def test_espn_refresh_undrafted_season_returns_200_completed(
        self, onboarder_handler
    ):
        # A refresh of an undrafted ESPN current season resolves to no seasons and
        # is a no-op success that leaves existing data untouched.
        event = {
            "requestType": "REFRESH",
            "correlation_id": "corr-1",
            "canonicalLeagueId": "canonical-abc",
            "body": {"leagueId": "123", "platform": "ESPN", "latestSeason": "2026"},
        }
        svc = self._make_service_mock()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 200
        assert json.loads(result["body"])["status"] == "succeeded"
        svc.run.assert_not_called()
        assert mock_wjs.call_args.args[1] == "COMPLETED"


class TestLambdaHandlerRecordsJobStatus:
    """Failure branches must record a FAILED JOB_STATUS with the right code."""

    def _assert_failed(self, mock_wjs, expected_code):
        mock_wjs.assert_called_once()
        args, kwargs = mock_wjs.call_args
        assert args[1] == "FAILED"
        assert kwargs["failure_code"] == expected_code

    def test_espn_http_error_records_espn_auth(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "ESPN", "season": "2024"},
        }
        err = requests.exceptions.HTTPError("403")
        err.response = MagicMock(status_code=403)
        with (
            patch.object(onboarder_handler, "OnboardingService", side_effect=err),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502
        self._assert_failed(mock_wjs, "ESPN_AUTH")

    def test_value_error_records_invalid_input(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "YAHOO"},
        }
        with (
            patch.object(
                onboarder_handler,
                "OnboardingService",
                side_effect=ValueError("Unsupported platform"),
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 400
        self._assert_failed(mock_wjs, "INVALID_INPUT")

    def test_sleeper_not_found_records_not_found(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "correlation_id": "corr-1",
            "body": {"leagueId": "new-lg", "platform": "SLEEPER"},
        }
        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value=None,
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 404
        self._assert_failed(mock_wjs, "NOT_FOUND")

    def test_runtime_error_during_run_records_upstream(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.run.side_effect = RuntimeError("S3 error")
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        assert result["statusCode"] == 502
        self._assert_failed(mock_wjs, "UPSTREAM")


class TestLambdaHandlerSystemicAlerting:
    """publish_failure (SNS alert) fires only for systemic failure codes, not for
    expected user errors — recorded for the user but not paged on."""

    def test_espn_auth_user_error_does_not_publish(self, onboarder_handler):
        """An ESPN 403 -> ESPN_AUTH is the user's expired cookies; no alert."""
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "ESPN", "season": "2024"},
        }
        err = requests.exceptions.HTTPError("403")
        err.response = MagicMock(status_code=403)
        with (
            patch.object(onboarder_handler, "OnboardingService", side_effect=err),
            patch.object(onboarder_handler, "write_job_status"),
            patch.object(onboarder_handler, "publish_failure") as mock_pub,
        ):
            onboarder_handler.lambda_handler(event, MagicMock())
        mock_pub.assert_not_called()

    def test_not_found_user_error_does_not_publish(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "correlation_id": "corr-1",
            "body": {"leagueId": "new-lg", "platform": "SLEEPER"},
        }
        with (
            patch.object(
                onboarder_handler,
                "resolve_sleeper_canonical_league_id",
                return_value=None,
            ),
            patch.object(onboarder_handler, "write_job_status"),
            patch.object(onboarder_handler, "publish_failure") as mock_pub,
        ):
            onboarder_handler.lambda_handler(event, MagicMock())
        mock_pub.assert_not_called()

    def test_upstream_systemic_error_publishes(self, onboarder_handler):
        """A RuntimeError during run -> UPSTREAM is our/the platform's problem; alert."""
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.run.side_effect = RuntimeError("S3 error")
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status"),
            patch.object(onboarder_handler, "publish_failure") as mock_pub,
        ):
            onboarder_handler.lambda_handler(event, MagicMock())
        mock_pub.assert_called_once()
        assert "S3 error" in mock_pub.call_args.args[0]
        # Platform and league ID from the event body ride along for triage.
        assert mock_pub.call_args.kwargs["platform"] == "SLEEPER"
        assert mock_pub.call_args.kwargs["league_id"] == "123"

    def test_record_failure_systemic_without_detail_uses_fallback(
        self, onboarder_handler
    ):
        """Defensive: a systemic code with no error_detail still publishes a
        meaningful message rather than None."""
        with (
            patch.object(onboarder_handler, "write_job_status"),
            patch.object(onboarder_handler, "publish_failure") as mock_pub,
        ):
            onboarder_handler._record_failure("ONBOARD", "INTERNAL")
        mock_pub.assert_called_once()
        assert "INTERNAL" in mock_pub.call_args.args[0]


class TestLambdaHandlerSuccess:
    def test_returns_200_with_canonical_id(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        mock_svc = MagicMock()
        mock_svc.canonical_league_id = "canonical-abc"
        mock_svc.run = MagicMock()

        with patch.object(
            onboarder_handler, "OnboardingService", return_value=mock_svc
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["status"] == "succeeded"
        assert body["canonical_league_id"] == "canonical-abc"

    def test_espn_onboard_with_season(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "body": {
                "leagueId": "456",
                "platform": "ESPN",
                "season": "2024",
                "s2": "abc",
                "swid": "{xyz}",
            },
        }
        mock_svc = MagicMock()
        mock_svc.canonical_league_id = "espn-id"
        mock_svc.run = MagicMock()

        with patch.object(
            onboarder_handler, "OnboardingService", return_value=mock_svc
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200

    def test_sleeper_refresh_with_existing_canonical_id(self, onboarder_handler):
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "existing-canonical",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        mock_svc = MagicMock()
        mock_svc.canonical_league_id = "existing-canonical"
        mock_svc.run = MagicMock()

        with patch.object(
            onboarder_handler, "OnboardingService", return_value=mock_svc
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200


class TestLambdaHandlerEspnAutoRefresh:
    """ESPN opt-in auto-refresh: cookie storage on opt-in and stored-cookie reuse on the
    scheduled path (backend/league-onboarding, backend/espn-credential-storage)."""

    def _running_service(self):
        svc = MagicMock()
        svc.canonical_league_id = "espn-canon"
        # Truthy seasons so the handler proceeds past the no-op guard into run().
        svc.client.get_seasons.return_value = ["2026"]
        return svc

    def test_scheduled_refresh_uses_stored_cookies(self, onboarder_handler):
        # A scheduled ESPN REFRESH arrives with the owner id and no cookies; the handler
        # fetches/decrypts the owner's stored cookies and passes them to OnboardingService.
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "espn-canon",
            "ownerUserId": "user-7",
            "body": {"leagueId": "e-2026", "platform": "ESPN", "season": "2026"},
        }
        svc = self._running_service()
        cred_client = MagicMock()
        cred_client.get_stored_credentials.return_value = ("swid-val", "s2-val", 1700)
        with (
            patch.object(
                onboarder_handler, "OnboardingService", return_value=svc
            ) as mock_cls,
            patch.object(
                onboarder_handler,
                "espn_credentials_from_env",
                return_value=cred_client,
            ),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        cred_client.get_stored_credentials.assert_called_once_with("user-7")
        cred_client.mark_auth_failed.assert_not_called()
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["swid_cookie"] == "swid-val"
        assert kwargs["espn_s2_cookie"] == "s2-val"
        # A scheduled refresh does not re-store cookies (autoRefresh absent → None).
        cred_client.store_credentials.assert_not_called()

    def test_scheduled_refresh_missing_cookies_records_espn_auth(
        self, onboarder_handler
    ):
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "espn-canon",
            "ownerUserId": "user-7",
            "body": {"leagueId": "e-2026", "platform": "ESPN", "season": "2026"},
        }
        cred_client = MagicMock()
        cred_client.get_stored_credentials.side_effect = (
            onboarder_handler.ESPNReauthRequired("none")
        )
        with (
            patch.object(onboarder_handler, "OnboardingService") as mock_cls,
            patch.object(
                onboarder_handler,
                "espn_credentials_from_env",
                return_value=cred_client,
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 401
        # No fetch is attempted without cookies.
        mock_cls.assert_not_called()
        # The failure is recorded as the non-paging ESPN_AUTH re-link signal.
        assert mock_wjs.call_args.kwargs["failure_code"] == "ESPN_AUTH"

    def _scheduled_event(self):
        return {
            "requestType": "REFRESH",
            "canonicalLeagueId": "espn-canon",
            "ownerUserId": "user-7",
            "body": {"leagueId": "e-2026", "platform": "ESPN", "season": "2026"},
        }

    def _stored_cred_client(self):
        cred_client = MagicMock()
        cred_client.get_stored_credentials.return_value = ("swid-val", "s2-val", 1700)
        return cred_client

    def test_scheduled_refresh_discovery_401_flags_stored_cookies(
        self, onboarder_handler
    ):
        # Season discovery (sync requests) is rejected: ESPN_AUTH and the exact stored
        # version is flagged for the owner.
        err = requests.exceptions.HTTPError("401")
        err.response = MagicMock(status_code=401)
        cred_client = self._stored_cred_client()
        with (
            patch.object(onboarder_handler, "OnboardingService", side_effect=err),
            patch.object(
                onboarder_handler, "espn_credentials_from_env", return_value=cred_client
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
            patch.object(onboarder_handler, "publish_failure") as mock_pub,
        ):
            onboarder_handler.lambda_handler(self._scheduled_event(), MagicMock())

        assert mock_wjs.call_args.kwargs["failure_code"] == "ESPN_AUTH"
        cred_client.mark_auth_failed.assert_called_once_with("user-7", 1700)
        mock_pub.assert_not_called()

    def test_scheduled_refresh_run_http_401_flags_stored_cookies(
        self, onboarder_handler
    ):
        err = requests.exceptions.HTTPError("401")
        err.response = MagicMock(status_code=401)
        svc = self._running_service()
        svc.run.side_effect = err
        cred_client = self._stored_cred_client()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(
                onboarder_handler, "espn_credentials_from_env", return_value=cred_client
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            onboarder_handler.lambda_handler(self._scheduled_event(), MagicMock())

        assert mock_wjs.call_args.kwargs["failure_code"] == "ESPN_AUTH"
        cred_client.mark_auth_failed.assert_called_once_with("user-7", 1700)

    @pytest.mark.parametrize("during", ["init", "run"])
    def test_scheduled_refresh_all_fetches_rejected_flags_and_does_not_page(
        self, onboarder_handler, during
    ):
        # Every async per-week fetch 401s: UpstreamAuthError -> ESPN_AUTH, no alert.
        err = onboarder_handler.UpstreamAuthError("Credentials rejected")
        svc = self._running_service()
        if during == "run":
            svc.run.side_effect = err
            service_patch = {"return_value": svc}
        else:
            service_patch = {"side_effect": err}
        cred_client = self._stored_cred_client()
        with (
            patch.object(onboarder_handler, "OnboardingService", **service_patch),
            patch.object(
                onboarder_handler, "espn_credentials_from_env", return_value=cred_client
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
            patch.object(onboarder_handler, "publish_failure") as mock_pub,
        ):
            result = onboarder_handler.lambda_handler(
                self._scheduled_event(), MagicMock()
            )

        assert result["statusCode"] == 502
        assert mock_wjs.call_args.kwargs["failure_code"] == "ESPN_AUTH"
        cred_client.mark_auth_failed.assert_called_once_with("user-7", 1700)
        mock_pub.assert_not_called()

    def test_scheduled_refresh_upstream_error_does_not_flag(self, onboarder_handler):
        svc = self._running_service()
        svc.run.side_effect = RuntimeError("ESPN down")
        cred_client = self._stored_cred_client()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(
                onboarder_handler, "espn_credentials_from_env", return_value=cred_client
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
            patch.object(onboarder_handler, "publish_failure"),
        ):
            onboarder_handler.lambda_handler(self._scheduled_event(), MagicMock())

        assert mock_wjs.call_args.kwargs["failure_code"] == "UPSTREAM"
        cred_client.mark_auth_failed.assert_not_called()

    def test_flag_failure_does_not_change_recorded_failure(self, onboarder_handler):
        err = requests.exceptions.HTTPError("401")
        err.response = MagicMock(status_code=401)
        cred_client = self._stored_cred_client()
        cred_client.mark_auth_failed.side_effect = RuntimeError("dynamo down")
        with (
            patch.object(onboarder_handler, "OnboardingService", side_effect=err),
            patch.object(
                onboarder_handler, "espn_credentials_from_env", return_value=cred_client
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(
                self._scheduled_event(), MagicMock()
            )

        assert result["statusCode"] == 502
        assert mock_wjs.call_args.kwargs["failure_code"] == "ESPN_AUTH"

    def test_user_supplied_cookies_rejected_are_not_flagged(self, onboarder_handler):
        event = self._scheduled_event()
        event["body"] = {**event["body"], "swid": "{S}", "s2": "s2"}
        err = requests.exceptions.HTTPError("401")
        err.response = MagicMock(status_code=401)
        cred_client = self._stored_cred_client()
        with (
            patch.object(onboarder_handler, "OnboardingService", side_effect=err),
            patch.object(
                onboarder_handler, "espn_credentials_from_env", return_value=cred_client
            ),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            onboarder_handler.lambda_handler(event, MagicMock())

        assert mock_wjs.call_args.kwargs["failure_code"] == "ESPN_AUTH"
        cred_client.get_stored_credentials.assert_not_called()
        cred_client.mark_auth_failed.assert_not_called()

    def test_upstream_auth_error_on_non_espn_stays_upstream(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "correlation_id": "corr-1",
            "body": {"leagueId": "123", "platform": "SLEEPER"},
        }
        svc = MagicMock()
        svc.canonical_league_id = "canonical-abc"
        svc.run.side_effect = onboarder_handler.UpstreamAuthError("rejected")
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
            patch.object(onboarder_handler, "publish_failure"),
        ):
            onboarder_handler.lambda_handler(event, MagicMock())
        assert mock_wjs.call_args.kwargs["failure_code"] == "UPSTREAM"

    def test_optin_onboard_stores_cookies(self, onboarder_handler):
        # A user-initiated ESPN onboard that opts in stores the supplied cookies after a
        # successful fetch so the scheduled refresh can reuse them.
        event = {
            "requestType": "ONBOARD",
            "ownerUserId": "user-7",
            "body": {
                "leagueId": "e-2026",
                "platform": "ESPN",
                "season": "2026",
                "s2": "s2-val",
                "swid": "swid-val",
                "autoRefresh": True,
            },
        }
        svc = self._running_service()
        cred_client = MagicMock()
        with (
            patch.object(
                onboarder_handler, "OnboardingService", return_value=svc
            ) as mock_cls,
            patch.object(
                onboarder_handler,
                "espn_credentials_from_env",
                return_value=cred_client,
            ),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        # The opt-in choice is threaded into the service (which writes the METADATA flag).
        assert mock_cls.call_args.kwargs["auto_refresh"] is True
        cred_client.store_credentials.assert_called_once_with(
            "user-7", "swid-val", "s2-val"
        )
        # Cookies were supplied in the body, so no stored-cookie fetch is needed.
        cred_client.get_credentials.assert_not_called()

    def test_optout_onboard_does_not_store_cookies(self, onboarder_handler):
        event = {
            "requestType": "ONBOARD",
            "ownerUserId": "user-7",
            "body": {
                "leagueId": "e-2026",
                "platform": "ESPN",
                "season": "2026",
                "s2": "s2-val",
                "swid": "swid-val",
                "autoRefresh": False,
            },
        }
        svc = self._running_service()
        cred_client = MagicMock()
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(
                onboarder_handler,
                "espn_credentials_from_env",
                return_value=cred_client,
            ),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200
        cred_client.store_credentials.assert_not_called()

    def test_store_failure_does_not_fail_the_refresh(self, onboarder_handler):
        # Persisting cookies is best-effort: a storage error is logged but the refresh
        # the user just ran still succeeds.
        event = {
            "requestType": "REFRESH",
            "canonicalLeagueId": "espn-canon",
            "ownerUserId": "user-7",
            "body": {
                "leagueId": "e-2026",
                "platform": "ESPN",
                "season": "2026",
                "s2": "s2-val",
                "swid": "swid-val",
                "autoRefresh": True,
            },
        }
        svc = self._running_service()
        cred_client = MagicMock()
        cred_client.store_credentials.side_effect = RuntimeError("kms down")
        with (
            patch.object(onboarder_handler, "OnboardingService", return_value=svc),
            patch.object(
                onboarder_handler,
                "espn_credentials_from_env",
                return_value=cred_client,
            ),
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())

        assert result["statusCode"] == 200


class TestLambdaHandlerYahooOnboardRenewal:
    """A Yahoo ONBOARD walks the renew chain: a renewal of an already-onboarded league reuses
    the existing canonical (no duplicate METADATA); anything else behaves as before."""

    def _event(self, **extra):
        return {
            "requestType": "ONBOARD",
            "ownerUserId": "user_1",
            "body": {"leagueId": "200", "platform": "YAHOO"},
            **extra,
        }

    def _run(self, onboarder_handler, event, resolver):
        svc = MagicMock()
        svc.canonical_league_id = "whatever"
        with (
            patch.object(
                onboarder_handler, "resolve_yahoo_canonical_league_id", resolver
            ),
            patch.object(
                onboarder_handler, "OnboardingService", return_value=svc
            ) as mock_cls,
            patch.object(onboarder_handler, "write_job_status") as mock_wjs,
        ):
            result = onboarder_handler.lambda_handler(event, MagicMock())
        return result, mock_cls, mock_wjs

    def test_renewal_reuses_existing_canonical_as_refresh(self, onboarder_handler):
        resolver = MagicMock(return_value="canonical-abc")
        result, mock_cls, _ = self._run(onboarder_handler, self._event(), resolver)

        assert result["statusCode"] == 200
        resolver.assert_called_once_with(league_id="200", owner_user_id="user_1")
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["canonical_league_id"] == "canonical-abc"
        assert kwargs["is_new_season_refresh"] is True
        assert kwargs["request_type"] == "REFRESH"

    def test_no_match_mints_fresh_canonical(self, onboarder_handler):
        result, mock_cls, _ = self._run(
            onboarder_handler, self._event(), MagicMock(return_value=None)
        )
        assert result["statusCode"] == 200
        kwargs = mock_cls.call_args.kwargs
        assert kwargs["canonical_league_id"] is None
        assert kwargs["is_new_season_refresh"] is False
        assert kwargs["request_type"] == "ONBOARD"

    def test_league_not_in_users_leagues_falls_through(self, onboarder_handler):
        # The resolver's ValueError is not fatal: OnboardingService reports it as before.
        result, mock_cls, _ = self._run(
            onboarder_handler,
            self._event(),
            MagicMock(side_effect=ValueError("not among the linked user's leagues")),
        )
        assert result["statusCode"] == 200
        assert mock_cls.call_args.kwargs["request_type"] == "ONBOARD"

    def test_refresh_does_not_resolve(self, onboarder_handler):
        resolver = MagicMock()
        event = self._event(requestType="REFRESH", canonicalLeagueId="canon-1")
        self._run(onboarder_handler, event, resolver)
        resolver.assert_not_called()

    def test_onboard_with_canonical_does_not_resolve(self, onboarder_handler):
        resolver = MagicMock()
        self._run(onboarder_handler, self._event(canonicalLeagueId="canon-1"), resolver)
        resolver.assert_not_called()

    def test_missing_owner_does_not_resolve(self, onboarder_handler):
        resolver = MagicMock()
        event = self._event()
        del event["ownerUserId"]
        self._run(onboarder_handler, event, resolver)
        resolver.assert_not_called()

    def test_other_platform_does_not_resolve(self, onboarder_handler):
        resolver = MagicMock()
        event = self._event()
        event["body"]["platform"] = "ESPN"
        event["body"]["season"] = "2026"
        event["body"]["s2"] = "s2"
        event["body"]["swid"] = "{swid}"
        self._run(onboarder_handler, event, resolver)
        resolver.assert_not_called()

    def test_revoked_link_records_yahoo_auth(self, onboarder_handler):
        from common.yahoo_tokens import YahooReauthRequired

        result, mock_cls, mock_wjs = self._run(
            onboarder_handler,
            self._event(),
            MagicMock(side_effect=YahooReauthRequired("revoked")),
        )
        assert result["statusCode"] == 401
        mock_cls.assert_not_called()
        assert mock_wjs.call_args.args[1] == "FAILED"
        assert mock_wjs.call_args.kwargs["failure_code"] == "YAHOO_AUTH"

    def test_http_error_classified_as_upstream(self, onboarder_handler):
        import requests

        result, mock_cls, mock_wjs = self._run(
            onboarder_handler,
            self._event(),
            MagicMock(side_effect=requests.exceptions.HTTPError("boom")),
        )
        assert result["statusCode"] == 502
        mock_cls.assert_not_called()
        assert mock_wjs.call_args.kwargs["failure_code"] == "UPSTREAM"

    def test_dynamodb_error_recorded_as_internal(self, onboarder_handler):
        import botocore.exceptions

        err = botocore.exceptions.ClientError(
            {"Error": {"Code": "InternalError", "Message": "x"}}, "GetItem"
        )
        with patch.object(onboarder_handler, "publish_failure"):
            result, mock_cls, mock_wjs = self._run(
                onboarder_handler, self._event(), MagicMock(side_effect=err)
            )
        assert result["statusCode"] == 502
        mock_cls.assert_not_called()
        assert mock_wjs.call_args.kwargs["failure_code"] == "INTERNAL"
