terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.75.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

locals {
  region     = element(split("-", var.aws_region), 1)
  account_id = data.aws_caller_identity.current.account_id

  # Role ARNs constructed from global role names
  onboarder_role_arn        = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-onboarder-role"
  processor_role_arn        = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-onboarding-processor-role"
  api_role_arn              = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-api-role"
  player_metadata_role_arn  = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-sleeper-player-metadata-fetcher-role"
  league_refresh_role_arn   = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-league-refresh-role"
  discord_notifier_role_arn = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-discord-notifier-role"
  lineup_backfill_role_arn  = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-lineup-backfill-role"
  admin_report_role_arn     = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-admin-report-role"
  league_reaper_role_arn    = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-league-reaper-role"

  # Sleeper player stats refresher runs as a Fargate task (see backend/sleeper-player-stats-refresher). Roles are
  # created in infrastructure/global; ARNs are reconstructed here from their names.
  sleeper_stats_task_role_arn      = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-sleeper-player-stats-refresher-task-role"
  sleeper_stats_task_exec_role_arn = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-sleeper-stats-task-exec-role"
  sleeper_stats_events_role_arn    = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-sleeper-stats-events-role"
  sleeper_stats_image              = "${local.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com/leagueql-sleeper-player-stats-refresher-${var.environment}:${var.image_tag}"

  # Yahoo player-data refresher runs as a Fargate task (see backend/yahoo-player-stats-refresher).
  # Roles are created in infrastructure/global; ARNs are reconstructed here from their names.
  yahoo_stats_task_role_arn      = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-yahoo-player-stats-refresher-task-role"
  yahoo_stats_task_exec_role_arn = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-yahoo-stats-task-exec-role"
  yahoo_stats_events_role_arn    = "arn:aws:iam::${local.account_id}:role/leagueql-${var.environment}-yahoo-stats-events-role"
  yahoo_stats_image              = "${local.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com/leagueql-yahoo-player-stats-refresher-${var.environment}:${var.image_tag}"

  # Browser origins allowed by CORS. Production trusts only the live site; dev
  # additionally trusts the local Vite dev server. Shared by the API Gateway CORS
  # config and the API Lambda (FastAPI middleware) so the two never diverge — in
  # particular so production never trusts the local dev origin.
  cors_allow_origins = var.environment == "dev" ? ["http://localhost:5173", "https://leagueql.com"] : ["https://leagueql.com"]

  # Better Stack OTLP traces endpoint (backend/otel-tracing). The ingesting host is non-sensitive
  # (auth is the Bearer source token, fetched from SSM at runtime), so it's committed
  # here rather than passed as a secret. Tracing runs in prod only (single free-tier
  # source); dev gets "" so common/tracing.py::is_enabled() short-circuits to a no-op.
  betterstack_otlp_traces_endpoint = var.environment == "prod" ? "https://s2655032.eu-central-1a.betterstackdata.com/v1/traces" : ""
}

module "onboarder_lambda" {
  source = "../modules/lambda"
  count  = local.region == "east" ? 1 : 0

  function_name        = "leagueql-onboarder-${var.environment}"
  function_description = "Lambda function for onboarding a fantasy football league"
  role_arn             = local.onboarder_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 2048
  # Yahoo full-history onboards make many per-week scoreboard/roster calls, so the onboarder
  # needs more than the 30s ESPN/Sleeper used; 300s stays well under Lambda's 900s max.
  timeout       = 300
  log_retention = 7
  s3_bucket     = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key        = "lambda-code-artifacts/onboarder-lambda.zip"

  environment_variables = {
    DYNAMODB_TABLE_NAME = "leagueql-table-${var.environment}"
    S3_BUCKET_NAME      = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
    SNS_TOPIC_ARN       = var.environment == "prod" ? aws_sns_topic.lambda_alerts[0].arn : ""

    # OpenTelemetry trace-context propagation → Better Stack (backend/otel-tracing). A no-op unless
    # set. The OTLP source token is fetched at runtime from SSM by *name* (value never
    # lands here / in TF state / in CI); the endpoint points at a per-env Better Stack
    # source so dev traffic never pollutes prod. ENVIRONMENT tags deployment.environment.
    ENVIRONMENT                        = var.environment
    OTEL_EXPORTER_TOKEN_SSM_PARAM      = "/leagueql/${var.environment}/betterstack/source_token"
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = local.betterstack_otlp_traces_endpoint

    # Yahoo data client (backend/league-onboarding): the onboarder obtains/refreshes the
    # onboarding owner's Yahoo token via the shared token engine. KMS is pinned to the key's
    # region for cross-region decrypt; the client id is read from SSM by name at runtime.
    YAHOO_CLIENT_ID_SSM_PARAM = "/leagueql/${var.environment}/yahoo/client_id"
    YAHOO_KMS_KEY_ID          = "arn:aws:kms:us-east-1:${local.account_id}:alias/leagueql-yahoo-token-${var.environment}"
    YAHOO_KMS_REGION          = "us-east-1"
    YAHOO_REDIRECT_URI        = var.yahoo_redirect_uri

    # ESPN cookie storage for opt-in scheduled auto-refresh (backend/espn-credential-storage):
    # the onboarder encrypts/decrypts the owner's stored SWID/espn_s2 cookies. These reuse the
    # SAME shared credential KMS key/region as Yahoo tokens (no separate key, no extra IAM grant).
    ESPN_KMS_KEY_ID = "arn:aws:kms:us-east-1:${local.account_id}:alias/leagueql-yahoo-token-${var.environment}"
    ESPN_KMS_REGION = "us-east-1"

    # Yahoo onboards/refreshes queue the paced lineup backfill (backend/yahoo-lineup-backfill).
    LINEUP_BACKFILL_QUEUE_URL = aws_sqs_queue.lineup_backfill[0].url
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Yahoo lineup backfill (backend/yahoo-lineup-backfill). Yahoo onboards/refreshes skip per-team
# weekly rosters (they trip Yahoo's 999 throttle) and queue a message here instead; a second
# Lambda from the onboarder package fills each season's lineups in at a paced, low rate,
# re-queuing itself with a delay when Yahoo throttles. Messages that keep erroring land in the DLQ.
resource "aws_sqs_queue" "lineup_backfill_dlq" {
  count                     = local.region == "east" ? 1 : 0
  name                      = "leagueql-yahoo-lineup-backfill-dlq-${var.environment}"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_sqs_queue" "lineup_backfill" {
  count = local.region == "east" ? 1 : 0
  name  = "leagueql-yahoo-lineup-backfill-${var.environment}"
  # Must be at least the consumer Lambda's timeout (900s) so an in-flight message isn't
  # redelivered to a second run mid-backfill.
  visibility_timeout_seconds = 960
  message_retention_seconds  = 1209600
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.lineup_backfill_dlq[0].arn
    maxReceiveCount     = 3
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "lineup_backfill_lambda" {
  source = "../modules/lambda"
  count  = local.region == "east" ? 1 : 0

  function_name        = "leagueql-yahoo-lineup-backfill-${var.environment}"
  function_description = "Paced Yahoo weekly lineup/player-points backfill (SQS consumer)"
  role_arn             = local.lineup_backfill_role_arn
  handler              = "lineup_backfill.lambda_handler"
  memory_size          = 512
  # A season is ~200 paced requests (~1/s); the handler checkpoints and re-queues itself when
  # under a minute remains, so a long season spans runs safely.
  timeout       = 900
  log_retention = 7
  s3_bucket     = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  # Same package as the onboarder: reuses its Yahoo roster parsing and the token engine.
  s3_key = "lambda-code-artifacts/onboarder-lambda.zip"

  environment_variables = {
    DYNAMODB_TABLE_NAME       = "leagueql-table-${var.environment}"
    S3_BUCKET_NAME            = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
    LINEUP_BACKFILL_QUEUE_URL = aws_sqs_queue.lineup_backfill[0].url
    # Seconds between Yahoo requests; raise it (no code change) if 999s stay frequent.
    LINEUP_BACKFILL_REQUEST_INTERVAL = "1.0"

    ENVIRONMENT                        = var.environment
    OTEL_EXPORTER_TOKEN_SSM_PARAM      = "/leagueql/${var.environment}/betterstack/source_token"
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = local.betterstack_otlp_traces_endpoint

    YAHOO_CLIENT_ID_SSM_PARAM = "/leagueql/${var.environment}/yahoo/client_id"
    YAHOO_KMS_KEY_ID          = "arn:aws:kms:us-east-1:${local.account_id}:alias/leagueql-yahoo-token-${var.environment}"
    YAHOO_KMS_REGION          = "us-east-1"
    YAHOO_REDIRECT_URI        = var.yahoo_redirect_uri
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_lambda_event_source_mapping" "lineup_backfill" {
  count            = local.region == "east" ? 1 : 0
  event_source_arn = aws_sqs_queue.lineup_backfill[0].arn
  function_name    = module.lineup_backfill_lambda[0].lambda_arn
  batch_size       = 1

  # At most two backfills run at once across all leagues, bounding total Yahoo traffic.
  scaling_config {
    maximum_concurrency = 2
  }
}

module "processor_lambda" {
  source = "../modules/lambda"
  count  = local.region == "east" ? 1 : 0

  function_name        = "leagueql-processor-${var.environment}"
  function_description = "Lambda function for processing raw fantasy football league data"
  role_arn             = local.processor_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 2048
  timeout              = 120
  log_retention        = 7
  s3_bucket            = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key               = "lambda-code-artifacts/processor-lambda.zip"

  environment_variables = {
    DYNAMODB_TABLE_NAME = "leagueql-table-${var.environment}"
    S3_BUCKET_NAME      = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
    SNS_TOPIC_ARN       = var.environment == "prod" ? aws_sns_topic.lambda_alerts[0].arn : ""

    # OpenTelemetry trace-context propagation → Better Stack (backend/otel-tracing). A no-op unless
    # set. The OTLP source token is fetched at runtime from SSM by *name* (value never
    # lands here / in TF state / in CI); the endpoint points at a per-env Better Stack
    # source so dev traffic never pollutes prod. ENVIRONMENT tags deployment.environment.
    ENVIRONMENT                        = var.environment
    OTEL_EXPORTER_TOKEN_SSM_PARAM      = "/leagueql/${var.environment}/betterstack/source_token"
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = local.betterstack_otlp_traces_endpoint
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "api_lambda" {
  source = "../modules/lambda"

  function_name        = "leagueql-api-${var.environment}-${local.region}"
  function_description = "Lambda function containing API handler for fantasy football recap app"
  role_arn             = local.api_role_arn
  handler              = "main.handler"
  # 2048 MB ≈ a full vCPU; cold-start init here is CPU-bound (imports), so more
  # CPU shortens both init and warm-request latency. Per-ms cost is higher but
  # duration drops, and the API runs well under its 15s timeout.
  memory_size   = 2048
  timeout       = 15
  log_retention = 7
  s3_bucket     = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key        = "lambda-code-artifacts/api-lambda.zip"

  environment_variables = {
    DYNAMODB_TABLE_NAME   = "leagueql-table-${var.environment}"
    ONBOARDER_LAMBDA_NAME = "leagueql-onboarder-${var.environment}"
    S3_BUCKET_NAME        = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
    SNS_TOPIC_ARN         = var.environment == "prod" ? aws_sns_topic.lambda_alerts[0].arn : ""

    # Browser origins the FastAPI CORS middleware trusts, kept in lockstep with the
    # API Gateway CORS config via the shared local (prod excludes the dev origin).
    CORS_ALLOW_ORIGINS = join(",", local.cors_allow_origins)

    # OpenTelemetry tracing → Better Stack (backend/otel-tracing). A no-op unless these are set, so
    # it's safe in every environment. The OTLP source token is fetched at runtime from
    # SSM by *name* (value never lands here / in TF state / in CI); the endpoint points
    # at a per-env Better Stack source so dev/test traffic never pollutes prod.
    # ENVIRONMENT tags spans' deployment.environment.
    ENVIRONMENT                        = var.environment
    OTEL_EXPORTER_TOKEN_SSM_PARAM      = "/leagueql/${var.environment}/betterstack/source_token"
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = local.betterstack_otlp_traces_endpoint

    # Feature flags via SSM Parameter Store (backend/feature-flags). Flags are resolved at runtime
    # from this parameter by *name* via ssm:GetParameter (IAM-role access, no secret);
    # the flag values are edited in the SSM console (runtime toggle, no redeploy). With
    # this unset, all flags default off.
    FEATURE_FLAGS_SSM_PARAM = "/leagueql/${var.environment}/feature-flags"

    # Yahoo OAuth (backend/yahoo-oauth). The Yahoo app is a PKCE public client, so only the
    # client_id is needed (no client_secret) — it's fetched at runtime from a SecureString SSM
    # parameter by *name* (value never lands here / in TF state / CI). The redirect_uri MUST
    # exactly match the callback registered in the Yahoo developer app; the return URLs are the
    # frontend pages the callback hands the result back to — the landing page (ONBOARD) and
    # /migrate_league on the same frontend origin (MIGRATE). Their origin is also the popup
    # postMessage target, so it MUST be the origin the frontend is served from. Tokens are
    # KMS-encrypted with a single key (see the global stack); the client is pinned to that key's
    # region so both regional API Lambdas share one key.
    YAHOO_CLIENT_ID_SSM_PARAM = "/leagueql/${var.environment}/yahoo/client_id"
    YAHOO_KMS_KEY_ID          = "arn:aws:kms:us-east-1:${local.account_id}:alias/leagueql-yahoo-token-${var.environment}"
    YAHOO_KMS_REGION          = "us-east-1"
    YAHOO_REDIRECT_URI        = var.yahoo_redirect_uri
    YAHOO_CONNECT_RETURN_URL  = var.yahoo_connect_return_url
    YAHOO_MIGRATE_RETURN_URL  = "${regex("^https?://[^/]+", var.yahoo_connect_return_url)}/migrate_league"

    # ESPN cookie storage for opt-in scheduled auto-refresh (backend/espn-credential-storage):
    # the API deletes a user's stored cookies when they opt out of their last ESPN league. Reuses
    # the SAME shared credential KMS key/region as Yahoo tokens (no separate key, no extra grant).
    ESPN_KMS_KEY_ID = "arn:aws:kms:us-east-1:${local.account_id}:alias/leagueql-yahoo-token-${var.environment}"
    ESPN_KMS_REGION = "us-east-1"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "player_metadata_lambda" {
  source = "../modules/lambda"
  count  = local.region == "east" ? 1 : 0

  function_name        = "leagueql-sleeper-player-metadata-${var.environment}"
  function_description = "Fetches and caches Sleeper NFL player metadata to S3"
  role_arn             = local.player_metadata_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 512
  timeout              = 30
  log_retention        = 7
  s3_bucket            = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key               = "lambda-code-artifacts/player_metadata-lambda.zip"

  environment_variables = {
    S3_BUCKET_NAME = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_rule" "player_metadata_schedule" {
  count               = local.region == "east" ? 1 : 0
  name                = "player-metadata-refresh-${var.environment}-${local.region}"
  schedule_expression = "cron(0 12 ? * TUE,THU *)"
  state               = "ENABLED"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "player_metadata_target" {
  count = local.region == "east" ? 1 : 0
  rule  = aws_cloudwatch_event_rule.player_metadata_schedule[0].name
  arn   = module.player_metadata_lambda[0].lambda_arn
}

resource "aws_lambda_permission" "allow_eventbridge_player_metadata" {
  count         = local.region == "east" ? 1 : 0
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = module.player_metadata_lambda[0].lambda_arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.player_metadata_schedule[0].arn
}

module "league_refresh_lambda" {
  source = "../modules/lambda"
  count  = local.region == "east" ? 1 : 0

  function_name        = "leagueql-league-refresh-${var.environment}"
  function_description = "Lambda function to schedule Sleeper and Yahoo league refreshes"
  role_arn             = local.league_refresh_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 512
  # Dispatches are paced with interval + jitter between same-platform onboarder
  # invokes (backend/scheduled-league-auto-refresh), so the run is dominated by
  # sleeps; allow ample headroom over the old 60s.
  timeout       = 900
  log_retention = 7
  s3_bucket     = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key        = "lambda-code-artifacts/league_refresh-lambda.zip"

  environment_variables = {
    DYNAMODB_TABLE_NAME   = "leagueql-table-${var.environment}"
    ONBOARDER_LAMBDA_NAME = "leagueql-onboarder-${var.environment}"

    # Pacing between consecutive same-platform onboarder dispatches (seconds):
    # a base interval plus up to this much random jitter.
    REFRESH_DISPATCH_INTERVAL_SECONDS = "3"
    REFRESH_DISPATCH_JITTER_SECONDS   = "5"

    # OpenTelemetry trace-context propagation → Better Stack (backend/otel-tracing). A no-op unless
    # set. The OTLP source token is fetched at runtime from SSM by *name* (value never
    # lands here / in TF state / in CI); the endpoint points at a per-env Better Stack
    # source so dev traffic never pollutes prod. ENVIRONMENT tags deployment.environment.
    ENVIRONMENT                        = var.environment
    OTEL_EXPORTER_TOKEN_SSM_PARAM      = "/leagueql/${var.environment}/betterstack/source_token"
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = local.betterstack_otlp_traces_endpoint
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_rule" "league_refresh_schedule" {
  count               = local.region == "east" ? 1 : 0
  name                = "league-refresh-schedule-${var.environment}-${local.region}"
  schedule_expression = "cron(0 13 ? * TUE *)"
  state               = "ENABLED"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "league_refresh_target" {
  count = local.region == "east" ? 1 : 0
  rule  = aws_cloudwatch_event_rule.league_refresh_schedule[0].name
  arn   = module.league_refresh_lambda[0].lambda_arn
}

resource "aws_lambda_permission" "allow_eventbridge_league_refresh" {
  count         = local.region == "east" ? 1 : 0
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = module.league_refresh_lambda[0].lambda_arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.league_refresh_schedule[0].arn
}

# Nightly admin onboarding report (backend/admin-onboarding-report). Prod-only (the data
# source and Discord channel are prod-only, matching the discord_notifier) and east-only
# (scheduled jobs run in a single region). Replaces the pull-based Streamlit admin dashboard.
module "admin_report_lambda" {
  source = "../modules/lambda"
  count  = var.environment == "prod" && local.region == "east" ? 1 : 0

  function_name        = "leagueql-admin-report-${var.environment}"
  function_description = "Nightly onboarding-health digest posted to the admin Discord channel"
  role_arn             = local.admin_report_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 256
  timeout              = 30
  log_retention        = 7
  s3_bucket            = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key               = "lambda-code-artifacts/admin_report-lambda.zip"

  environment_variables = {
    DYNAMODB_TABLE_NAME = "leagueql-table-${var.environment}"
    ENVIRONMENT         = var.environment

    # The Discord webhook URL is fetched at runtime from SSM by *name* (value never
    # lands here / in TF state / in CI). Same parameter as the discord_notifier lambda.
    DISCORD_WEBHOOK_URL_SSM_PARAM = "/leagueql/${var.environment}/discord/webhook_url"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_rule" "admin_report_schedule" {
  count               = var.environment == "prod" && local.region == "east" ? 1 : 0
  name                = "admin-report-schedule-${var.environment}-${local.region}"
  schedule_expression = "cron(0 8 * * ? *)"
  state               = "ENABLED"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "admin_report_target" {
  count = var.environment == "prod" && local.region == "east" ? 1 : 0
  rule  = aws_cloudwatch_event_rule.admin_report_schedule[0].name
  arn   = module.admin_report_lambda[0].lambda_arn
}

resource "aws_lambda_permission" "allow_eventbridge_admin_report" {
  count         = var.environment == "prod" && local.region == "east" ? 1 : 0
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = module.admin_report_lambda[0].lambda_arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.admin_report_schedule[0].arn
}

# Nightly unused-league reaper (backend/league-reaper): removes leagues nobody has opened for
# a year. Prod-only and east-only; global tables and bucket replication carry the deletes west.
module "league_reaper_lambda" {
  source = "../modules/lambda"
  count  = var.environment == "prod" && local.region == "east" ? 1 : 0

  function_name        = "leagueql-league-reaper-${var.environment}"
  function_description = "Nightly removal of leagues nobody has opened for a year"
  role_arn             = local.league_reaper_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 256
  timeout              = 900
  log_retention        = 30
  s3_bucket            = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key               = "lambda-code-artifacts/league_reaper-lambda.zip"

  # Two overlapping runs would race on the same leagues.
  reserved_concurrent_executions = 1

  environment_variables = {
    DYNAMODB_TABLE_NAME = "leagueql-table-${var.environment}"
    S3_BUCKET_NAME      = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
    ENVIRONMENT         = var.environment

    # Only "false" lets the reaper delete anything.
    LEAGUE_REAPER_DRY_RUN = tostring(var.league_reaper_dry_run)

    DISCORD_WEBHOOK_URL_SSM_PARAM = "/leagueql/${var.environment}/discord/webhook_url"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_rule" "league_reaper_schedule" {
  count               = var.environment == "prod" && local.region == "east" ? 1 : 0
  name                = "league-reaper-schedule-${var.environment}-${local.region}"
  schedule_expression = "cron(0 9 * * ? *)"
  state               = "ENABLED"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "league_reaper_target" {
  count = var.environment == "prod" && local.region == "east" ? 1 : 0
  rule  = aws_cloudwatch_event_rule.league_reaper_schedule[0].name
  arn   = module.league_reaper_lambda[0].lambda_arn
}

resource "aws_lambda_permission" "allow_eventbridge_league_reaper" {
  count         = var.environment == "prod" && local.region == "east" ? 1 : 0
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = module.league_reaper_lambda[0].lambda_arn
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.league_reaper_schedule[0].arn
}

module "backend_api" {
  source = "../modules/api-gw"

  api_name             = "leagueql-api-${var.environment}-${local.region}"
  api_description      = "API for fantasy football recap app"
  cors_allow_origins   = local.cors_allow_origins
  openapi_spec_path    = "${path.module}/../../docs/api/openapi_spec.yaml"
  stage_name           = "${var.environment}-${local.region}"
  lambda_function_name = split(":", module.api_lambda.lambda_arn)[6]
  log_retention_days   = 7
  clerk_issuer_url     = var.clerk_issuer_url
  clerk_jwt_audience   = var.clerk_jwt_audience

  openapi_vars = {
    # Must match api_name above: API Gateway names the HTTP API from the OpenAPI
    # info.title on (re)import, overriding the resource's name argument.
    api_name           = "leagueql-api-${var.environment}-${local.region}"
    aws_region         = var.aws_region
    lambda_arn         = module.api_lambda.lambda_arn
    clerk_issuer_url   = var.clerk_issuer_url
    clerk_jwt_audience = var.clerk_jwt_audience
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# ── Sleeper player stats refresher: Fargate task (backend/sleeper-player-stats-refresher) ─────────────────────
# A full active-roster refresh fans out one rate-limited request per player and
# regularly exceeds Lambda's 15-minute cap, so it runs as a scheduled Fargate task
# with no execution-time limit. East-only (matches the former Lambda).

# Shared outbound-only VPC discovered by tag (created in aws-account-management).
data "aws_vpc" "fargate" {
  count = local.region == "east" ? 1 : 0
  tags = {
    Name = "leagueql-fargate-vpc"
  }
}

data "aws_subnets" "fargate_public" {
  count = local.region == "east" ? 1 : 0
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.fargate[0].id]
  }
  tags = {
    tier = "public"
  }
}

data "aws_security_group" "fargate_task" {
  count = local.region == "east" ? 1 : 0
  tags = {
    Name = "leagueql-fargate-task-sg"
  }
}

resource "aws_ecs_cluster" "leagueql" {
  count = local.region == "east" ? 1 : 0
  name  = "leagueql-${var.environment}"

  setting {
    name  = "containerInsights"
    value = "disabled"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_log_group" "sleeper_player_stats_refresher" {
  count             = local.region == "east" ? 1 : 0
  name              = "/ecs/leagueql-sleeper-player-stats-refresher-${var.environment}"
  retention_in_days = 7

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_ecs_task_definition" "sleeper_player_stats_refresher" {
  count                    = local.region == "east" ? 1 : 0
  family                   = "leagueql-sleeper-player-stats-refresher-${var.environment}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = local.sleeper_stats_task_exec_role_arn
  task_role_arn            = local.sleeper_stats_task_role_arn

  container_definitions = jsonencode([
    {
      name      = "sleeper-player-stats-refresher"
      image     = local.sleeper_stats_image
      essential = true
      environment = [
        {
          name  = "S3_BUCKET_NAME"
          value = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
        }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.sleeper_player_stats_refresher[0].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "ecs"
        }
      }
    }
  ])

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Weekly schedule, 15 min after the Tuesday player-metadata refresh so metadata is
# fresh. CloudWatch Events cron is UTC. Replaces the former S3-event trigger.
resource "aws_cloudwatch_event_rule" "sleeper_player_stats_refresh_schedule" {
  count               = local.region == "east" ? 1 : 0
  name                = "sleeper-player-stats-refresh-${var.environment}-${local.region}"
  schedule_expression = "cron(15 12 ? * TUE *)"
  state               = "ENABLED"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "sleeper_player_stats_refresh_target" {
  count    = local.region == "east" ? 1 : 0
  rule     = aws_cloudwatch_event_rule.sleeper_player_stats_refresh_schedule[0].name
  arn      = aws_ecs_cluster.leagueql[0].arn
  role_arn = local.sleeper_stats_events_role_arn

  ecs_target {
    task_definition_arn = aws_ecs_task_definition.sleeper_player_stats_refresher[0].arn
    launch_type         = "FARGATE"
    task_count          = 1

    network_configuration {
      subnets          = data.aws_subnets.fargate_public[0].ids
      security_groups  = [data.aws_security_group.fargate_task[0].id]
      assign_public_ip = true
    }
  }
}

# --- Yahoo player-data refresher (backend/yahoo-player-stats-refresher) ---
# Fargate task that fetches Yahoo player metadata + season scoring using the service
# credential and caches them in S3 for the processor. Mirrors the Sleeper stats task.
resource "aws_cloudwatch_log_group" "yahoo_player_stats_refresher" {
  count             = local.region == "east" ? 1 : 0
  name              = "/ecs/leagueql-yahoo-player-stats-refresher-${var.environment}"
  retention_in_days = 7

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_ecs_task_definition" "yahoo_player_stats_refresher" {
  count                    = local.region == "east" ? 1 : 0
  family                   = "leagueql-yahoo-player-stats-refresher-${var.environment}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = local.yahoo_stats_task_exec_role_arn
  task_role_arn            = local.yahoo_stats_task_role_arn

  container_definitions = jsonencode([
    {
      name      = "yahoo-player-stats-refresher"
      image     = local.yahoo_stats_image
      essential = true
      environment = [
        {
          name  = "S3_BUCKET_NAME"
          value = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
        },
        {
          name  = "DYNAMODB_TABLE_NAME"
          value = "leagueql-table-${var.environment}"
        },
        # The service account whose linked Yahoo token authorizes the fetch, and its league
        # (whose season-specific scoring Yahoo applies to player_points). Both are read from SSM
        # by *name* at runtime (like the client_id below), so the values never land in TF state /
        # CI and the service account/league can be re-pointed in the SSM console without a
        # redeploy. Non-secret identifiers, so plain String parameters.
        {
          name  = "YAHOO_SERVICE_USER_ID_SSM_PARAM"
          value = "/leagueql/${var.environment}/yahoo/service_user_id"
        },
        {
          name  = "YAHOO_SERVICE_LEAGUE_KEY_SSM_PARAM"
          value = "/leagueql/${var.environment}/yahoo/service_league_key"
        },
        # Token engine config: KMS pinned to the key's region for cross-region decrypt; the
        # client id is read from SSM by name at runtime.
        {
          name  = "YAHOO_CLIENT_ID_SSM_PARAM"
          value = "/leagueql/${var.environment}/yahoo/client_id"
        },
        {
          name  = "YAHOO_KMS_KEY_ID"
          value = "arn:aws:kms:us-east-1:${local.account_id}:alias/leagueql-yahoo-token-${var.environment}"
        },
        {
          name  = "YAHOO_KMS_REGION"
          value = "us-east-1"
        },
        {
          name  = "YAHOO_REDIRECT_URI"
          value = var.yahoo_redirect_uri
        }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.yahoo_player_stats_refresher[0].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "ecs"
        }
      }
    }
  ])

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Weekly, offset from the Sleeper stats run to spread load. CloudWatch Events cron is UTC.
resource "aws_cloudwatch_event_rule" "yahoo_player_stats_refresh_schedule" {
  count               = local.region == "east" ? 1 : 0
  name                = "yahoo-player-stats-refresh-${var.environment}-${local.region}"
  schedule_expression = "cron(45 12 ? * TUE *)"
  state               = "ENABLED"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "yahoo_player_stats_refresh_target" {
  count    = local.region == "east" ? 1 : 0
  rule     = aws_cloudwatch_event_rule.yahoo_player_stats_refresh_schedule[0].name
  arn      = aws_ecs_cluster.leagueql[0].arn
  role_arn = local.yahoo_stats_events_role_arn

  ecs_target {
    task_definition_arn = aws_ecs_task_definition.yahoo_player_stats_refresher[0].arn
    launch_type         = "FARGATE"
    task_count          = 1

    network_configuration {
      subnets          = data.aws_subnets.fargate_public[0].ids
      security_groups  = [data.aws_security_group.fargate_task[0].id]
      assign_public_ip = true
    }
  }
}

resource "aws_sns_topic" "lambda_alerts" {
  count = var.environment == "prod" ? 1 : 0
  name  = "leagueql-lambda-alerts-${var.environment}-${local.region}"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Infra/error alerts are forwarded to a private Discord channel by a small Lambda
# subscriber (below) instead of email. A Lambda is required because Discord webhooks
# accept only a specific JSON body and cannot complete SNS's HTTPS subscription
# confirmation handshake. Deployed per-region so each region's topic feeds Discord.
module "discord_notifier_lambda" {
  source = "../modules/lambda"
  count  = var.environment == "prod" ? 1 : 0

  function_name        = "leagueql-discord-notifier-${var.environment}-${local.region}"
  function_description = "Forwards SNS infra/error alerts to a Discord channel webhook"
  role_arn             = local.discord_notifier_role_arn
  handler              = "handler.lambda_handler"
  memory_size          = 256
  timeout              = 10
  log_retention        = 7
  s3_bucket            = "leagueql-${var.environment}-bucket-${local.region}-${local.account_id}"
  s3_key               = "lambda-code-artifacts/discord_notifier-lambda.zip"

  environment_variables = {
    # Discord webhook URL fetched at runtime from SSM by *name* (the value never
    # lands here / in TF state / in CI).
    DISCORD_WEBHOOK_URL_SSM_PARAM = "/leagueql/${var.environment}/discord/webhook_url"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_lambda_permission" "discord_notifier_sns_invoke" {
  count         = var.environment == "prod" ? 1 : 0
  statement_id  = "AllowSNSInvoke"
  action        = "lambda:InvokeFunction"
  function_name = module.discord_notifier_lambda[0].lambda_arn
  principal     = "sns.amazonaws.com"
  source_arn    = aws_sns_topic.lambda_alerts[0].arn
}

resource "aws_sns_topic_subscription" "lambda_alerts_discord" {
  count     = var.environment == "prod" ? 1 : 0
  topic_arn = aws_sns_topic.lambda_alerts[0].arn
  protocol  = "lambda"
  endpoint  = module.discord_notifier_lambda[0].lambda_arn
}

# Dead-letter queue for onboarder async invocations. The API and the scheduled
# Sleeper refresh invoke the onboarder with InvocationType="Event" (fire-and-forget);
# when an event fails all of Lambda's async retries, AWS would otherwise drop it
# silently. Routing it here preserves the full payload (incl. correlation_id) so a
# poison/failed onboard or refresh can be inspected and replayed. 14-day retention
# is the SQS maximum.
resource "aws_sqs_queue" "onboarder_dlq" {
  count                     = local.region == "east" && var.environment == "prod" ? 1 : 0
  name                      = "leagueql-onboarder-dlq-${var.environment}"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Send onboarder async-invocation failures (after retries are exhausted) to the DLQ.
resource "aws_lambda_function_event_invoke_config" "onboarder" {
  count         = local.region == "east" && var.environment == "prod" ? 1 : 0
  function_name = "leagueql-onboarder-${var.environment}"
  # Lambda's default async retry count; transient failures still get retried twice
  # before an event is treated as poison and routed to the DLQ.
  maximum_retry_attempts = 2

  destination_config {
    on_failure {
      destination = aws_sqs_queue.onboarder_dlq[0].arn
    }
  }

  depends_on = [module.onboarder_lambda]
}

# Any message landing in the DLQ means an onboard/refresh was permanently dropped.
# Messages persist (no consumer), so the alarm stays in ALARM until the queue is
# drained, and clears (ok_actions) once the dropped events are handled/replayed.
resource "aws_cloudwatch_metric_alarm" "onboarder_dlq_messages" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-onboarder-dlq-${var.environment}-messages"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "An onboarder async invocation was dropped to the DLQ after exhausting retries"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    QueueName = aws_sqs_queue.onboarder_dlq[0].name
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# A lineup backfill message that errored on 3 deliveries was moved to the DLQ.
resource "aws_cloudwatch_metric_alarm" "lineup_backfill_dlq_messages" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-yahoo-lineup-backfill-dlq-${var.environment}-messages"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "A Yahoo lineup backfill message failed repeatedly and was moved to the DLQ"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    QueueName = aws_sqs_queue.lineup_backfill_dlq[0].name
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "onboarder_errors" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-onboarder-${var.environment}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "Onboarder Lambda error detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = "leagueql-onboarder-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "processor_errors" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-processor-${var.environment}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "Processor Lambda error detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = "leagueql-processor-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "league_refresh_errors" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-league-refresh-${var.environment}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "League refresh Lambda error detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = "leagueql-league-refresh-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "league_reaper_errors" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-league-reaper-${var.environment}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "League reaper Lambda error detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = "leagueql-league-reaper-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "player_metadata_errors" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-sleeper-player-metadata-${var.environment}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "Player metadata Lambda error detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = "leagueql-sleeper-player-metadata-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# A one-shot Fargate task emits no per-run "Errors" metric, so failure monitoring is
# event-based: match ECS Task State Change events for this task definition that stopped
# either with a non-zero container exit code or a start failure (image pull, networking,
# etc., where no exitCode is emitted), and notify via the existing alerts topic.
resource "aws_cloudwatch_event_rule" "sleeper_stats_task_failed" {
  count       = local.region == "east" && var.environment == "prod" ? 1 : 0
  name        = "leagueql-sleeper-player-stats-refresher-${var.environment}-task-failed"
  description = "Sleeper player stats refresher Fargate task failed"

  event_pattern = jsonencode({
    source      = ["aws.ecs"]
    detail-type = ["ECS Task State Change"]
    detail = {
      clusterArn        = [aws_ecs_cluster.leagueql[0].arn]
      taskDefinitionArn = [{ prefix = "${aws_ecs_task_definition.sleeper_player_stats_refresher[0].arn_without_revision}:" }]
      lastStatus        = ["STOPPED"]
      "$or" = [
        { containers = { exitCode = [{ "anything-but" = 0 }] } },
        { stopCode = ["TaskFailedToStart"] }
      ]
    }
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "sleeper_stats_task_failed_sns" {
  count = local.region == "east" && var.environment == "prod" ? 1 : 0
  rule  = aws_cloudwatch_event_rule.sleeper_stats_task_failed[0].name
  arn   = aws_sns_topic.lambda_alerts[0].arn
}

resource "aws_cloudwatch_event_rule" "yahoo_stats_task_failed" {
  count       = local.region == "east" && var.environment == "prod" ? 1 : 0
  name        = "leagueql-yahoo-player-stats-refresher-${var.environment}-task-failed"
  description = "Yahoo player-data refresher Fargate task failed"

  event_pattern = jsonencode({
    source      = ["aws.ecs"]
    detail-type = ["ECS Task State Change"]
    detail = {
      clusterArn        = [aws_ecs_cluster.leagueql[0].arn]
      taskDefinitionArn = [{ prefix = "${aws_ecs_task_definition.yahoo_player_stats_refresher[0].arn_without_revision}:" }]
      lastStatus        = ["STOPPED"]
      "$or" = [
        { containers = { exitCode = [{ "anything-but" = 0 }] } },
        { stopCode = ["TaskFailedToStart"] }
      ]
    }
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_event_target" "yahoo_stats_task_failed_sns" {
  count = local.region == "east" && var.environment == "prod" ? 1 : 0
  rule  = aws_cloudwatch_event_rule.yahoo_stats_task_failed[0].name
  arn   = aws_sns_topic.lambda_alerts[0].arn
}

# Unlike CloudWatch alarm actions, EventBridge must be explicitly granted publish on
# the topic, otherwise the notification silently fails to deliver.
resource "aws_sns_topic_policy" "lambda_alerts_eventbridge" {
  count = local.region == "east" && var.environment == "prod" ? 1 : 0
  arn   = aws_sns_topic.lambda_alerts[0].arn

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowEventBridgePublish"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "SNS:Publish"
        Resource  = aws_sns_topic.lambda_alerts[0].arn
        Condition = {
          ArnEquals = {
            "aws:SourceArn" = [
              aws_cloudwatch_event_rule.sleeper_stats_task_failed[0].arn,
              aws_cloudwatch_event_rule.yahoo_stats_task_failed[0].arn,
            ]
          }
        }
      }
    ]
  })
}

resource "aws_cloudwatch_metric_alarm" "api_lambda_errors" {
  count               = var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-api-${var.environment}-${local.region}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "API Lambda error detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = "leagueql-api-${var.environment}-${local.region}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "api_gw_5xx" {
  count               = var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-api-gw-${var.environment}-${local.region}-5xx"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "5XXError"
  namespace           = "AWS/ApiGateway"
  period              = 300
  statistic           = "Sum"
  threshold           = 3
  alarm_description   = "API Gateway 5xx errors exceeded threshold"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    ApiId = module.backend_api.api_id
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "dynamodb_write_spike" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-dynamodb-${var.environment}-write-spike"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ConsumedWriteCapacityUnits"
  namespace           = "AWS/DynamoDB"
  period              = 300
  statistic           = "Sum"
  threshold           = 30000
  alarm_description   = "DynamoDB write capacity spike detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    TableName = "leagueql-table-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_metric_alarm" "dynamodb_read_spike" {
  count               = local.region == "east" && var.environment == "prod" ? 1 : 0
  alarm_name          = "leagueql-dynamodb-${var.environment}-read-spike"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ConsumedReadCapacityUnits"
  namespace           = "AWS/DynamoDB"
  period              = 300
  statistic           = "Sum"
  threshold           = 25000
  alarm_description   = "DynamoDB read capacity spike detected"
  alarm_actions       = [aws_sns_topic.lambda_alerts[0].arn]
  ok_actions          = [aws_sns_topic.lambda_alerts[0].arn]
  treat_missing_data  = "notBreaching"

  dimensions = {
    TableName = "leagueql-table-${var.environment}"
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_cloudwatch_log_resource_policy" "apigateway_log_delivery" {
  policy_name = "api-gateway-log-delivery-${var.environment}"

  policy_document = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "AllowLogDeliveryService"
        Effect = "Allow"
        Principal = {
          Service = "delivery.logs.amazonaws.com"
        }
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${local.account_id}:log-group:/aws/apigateway/leagueql-api-${var.environment}-east:*",
          "arn:aws:logs:us-west-2:${local.account_id}:log-group:/aws/apigateway/leagueql-api-${var.environment}-west:*"
        ]
      }
    ]
  })
}

resource "aws_acm_certificate" "api_subdomain_cert" {
  count             = var.environment == "prod" ? 1 : 0
  domain_name       = "api.leagueql.com"
  validation_method = "DNS"

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_apigatewayv2_domain_name" "api_subdomain" {
  count       = var.environment == "prod" ? 1 : 0
  domain_name = "api.leagueql.com"

  domain_name_configuration {
    certificate_arn = aws_acm_certificate.api_subdomain_cert[0].arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }
}

resource "aws_apigatewayv2_api_mapping" "api_subdomain_mapping" {
  count       = var.environment == "prod" ? 1 : 0
  api_id      = module.backend_api.api_id
  domain_name = aws_apigatewayv2_domain_name.api_subdomain[0].id
  stage       = "$default"
}

