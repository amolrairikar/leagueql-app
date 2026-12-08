terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.75.0"
    }
  }
}

provider "aws" {
  alias  = "primary"
  region = "us-east-1"
}

provider "aws" {
  alias  = "replica"
  region = "us-west-2"
}

locals {
  primary_bucket_arn   = "arn:aws:s3:::leagueql-${var.environment}-bucket-east-${var.account_id}"
  secondary_bucket_arn = "arn:aws:s3:::leagueql-${var.environment}-bucket-west-${var.account_id}"
}

module "dynamodb" {
  source = "../../modules/dynamodb"

  providers = {
    aws.primary = aws.primary
    aws.replica = aws.replica
  }

  table_name      = "leagueql-table-${var.environment}"
  hash_key        = "PK"
  range_key       = "SK"
  replica_regions = ["us-west-2"]

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# backend/yahoo-oauth: a single KMS key (us-east-1) encrypting the per-user Yahoo OAuth
# token items at rest. Both regional API Lambdas target this one key (pinned via the
# YAHOO_KMS_REGION env var) so a token encrypted in either region is decryptable from the
# other. The alias gives the Lambda a stable KeyId across key rotation/rebuild.
resource "aws_kms_key" "yahoo_tokens" {
  provider                = aws.primary
  description             = "Encrypts Yahoo OAuth access/refresh tokens at rest (leagueql ${var.environment})"
  enable_key_rotation     = true
  deletion_window_in_days = 30

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_kms_alias" "yahoo_tokens" {
  provider      = aws.primary
  name          = "alias/leagueql-yahoo-token-${var.environment}"
  target_key_id = aws_kms_key.yahoo_tokens.key_id
}

module "s3-replication-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-s3-${var.environment}-replication-role"
  role_description = "IAM role for replicating objects between east & west Fantasy Football Recap project S3 buckets."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "s3.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "AllowBucketLevelPermissions"
        Effect = "Allow"
        Action = [
          "s3:GetReplicationConfiguration",
          "s3:ListBucket"
        ]
        Resource = [
          local.primary_bucket_arn,
          local.secondary_bucket_arn
        ]
      },
      {
        Sid    = "AllowObjectLevelPermissions"
        Effect = "Allow"
        Action = [
          "s3:GetObjectVersionForReplication",
          "s3:GetObjectVersionAcl",
          "s3:GetObjectVersionTagging",
          "s3:ReplicateObject",
          "s3:ReplicateDelete",
          "s3:ReplicateTags"
        ]
        Resource = [
          "${local.primary_bucket_arn}/*",
          "${local.secondary_bucket_arn}/*"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "s3-bidirectional-replication" {
  source = "../../modules/s3"

  providers = {
    aws.primary = aws.primary
    aws.replica = aws.replica
  }

  bucket_prefix        = "leagueql-${var.environment}-bucket"
  account_id           = var.account_id
  primary_aws_region   = "us-east-1"
  secondary_aws_region = "us-west-2"
  versioning_enabled   = true
  replication_role_arn = module.s3-replication-role.role_arn

  lifecycle_rules = [
    {
      rule_name       = "expire-noncurrent-objects"
      prefix          = "lambda-code-artifacts/"
      noncurrent_days = 2
    },
    {
      rule_name       = "expire-noncurrent-api-data"
      prefix          = "raw-api-data/"
      noncurrent_days = 2
    },
    {
      rule_name       = "expire-noncurrent-player-metadata"
      prefix          = "player-metadata/"
      noncurrent_days = 2
    },
    {
      rule_name       = "expire-noncurrent-player-stats"
      prefix          = "player-stats/"
      noncurrent_days = 2
    }
  ]

  # The player stats refresher no longer triggers off player-metadata puts — it runs
  # on a weekly CloudWatch Events schedule as a Fargate task (see backend/sleeper-player-stats-refresher / regional).
  primary_event_notifications = [
    {
      lambda_function_arn = "arn:aws:lambda:us-east-1:${var.account_id}:function:leagueql-processor-${var.environment}"
      events              = ["s3:ObjectCreated:*"]
      filter_prefix       = "raw-api-data/"
      filter_suffix       = "manifest.json"
    }
  ]

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "onboarding-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-onboarder-role"
  role_description = "Execution role for onboarding lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-onboarder-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-onboarder-${var.environment}:*"
        ]
      },
      {
        # backend/otel-tracing: the chain Lambdas continue the OTel trace and export to Better Stack;
        # the OTLP source token is a SecureString SSM parameter (out-of-band, never in TF state).
        Sid    = "ReadOtelTokenSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token"
        ]
      },
      {
        Sid    = "S3ListBucket"
        Effect = "Allow"
        Action = [
          "s3:ListBucket",
          "s3:ListBucketVersions"
        ],
        Resource = [
          local.primary_bucket_arn
        ]
      },
      {
        Sid    = "ReadFromS3RawPrefix"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
        ]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*"
        ]
      },
      {
        Sid    = "WriteToS3RawPrefix"
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:PutObjectAcl"
        ]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*"
        ]
      },
      {
        Sid    = "ReadWriteDynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem",
          "dynamodb:UpdateItem",
        ]
        Resource = [
          module.dynamodb.primary_table_arn
        ]
      },
      {
        Sid    = "PublishSNSFailureAlerts"
        Effect = "Allow"
        Action = [
          "sns:Publish"
        ]
        Resource = [
          "arn:aws:sns:us-east-1:${var.account_id}:leagueql-lambda-alerts-${var.environment}-east"
        ]
      },
      {
        # Lambda's async on-failure destination requires the *execution role* to be
        # able to send to the DLQ defined in infrastructure/regional/main.tf.
        Sid    = "SendToOnboarderDLQ"
        Effect = "Allow"
        Action = [
          "sqs:SendMessage"
        ]
        Resource = [
          "arn:aws:sqs:us-east-1:${var.account_id}:leagueql-onboarder-dlq-${var.environment}"
        ]
      },
      {
        # backend/league-onboarding (Yahoo): the onboarder reads the Yahoo Consumer Key
        # (client_id) SecureString to refresh the onboarding owner's token.
        Sid    = "ReadYahooClientIdSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id"
        ]
      },
      {
        # backend/league-onboarding (Yahoo): decrypt the owner's stored Yahoo token (and
        # re-encrypt on refresh) with the single us-east-1 KMS key (via YAHOO_KMS_REGION).
        Sid    = "EncryptDecryptYahooTokens"
        Effect = "Allow"
        Action = [
          "kms:Encrypt",
          "kms:Decrypt"
        ]
        Resource = [
          aws_kms_key.yahoo_tokens.arn
        ]
      },
      {
        # backend/yahoo-lineup-backfill: Yahoo onboards/refreshes queue the lineup backfill.
        Sid    = "QueueYahooLineupBackfill"
        Effect = "Allow"
        Action = [
          "sqs:SendMessage"
        ]
        Resource = [
          "arn:aws:sqs:us-east-1:${var.account_id}:leagueql-yahoo-lineup-backfill-${var.environment}"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# backend/yahoo-lineup-backfill: the SQS-driven Lambda (onboarder package) that fills in Yahoo
# weekly lineups. It reads/writes raw season data + the lineup store, self-copies the manifest to
# re-trigger the processor, maintains METADATA lineup bookkeeping + its lease, re-queues itself,
# and refreshes/decrypts the owner's Yahoo token.
module "lineup-backfill-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-lineup-backfill-role"
  role_description = "Execution role for the Yahoo lineup backfill lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-yahoo-lineup-backfill-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-yahoo-lineup-backfill-${var.environment}:*"
        ]
      },
      {
        Sid    = "ReadOtelTokenSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token"
        ]
      },
      {
        # ListBucket lets a missing lineup store surface as NoSuchKey (not AccessDenied).
        Sid    = "S3ListBucket"
        Effect = "Allow"
        Action = [
          "s3:ListBucket"
        ],
        Resource = [
          local.primary_bucket_arn
        ]
      },
      {
        # GetObject + PutObject on the same keys also covers the manifest self-copy.
        Sid    = "ReadWriteS3RawPrefix"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject"
        ]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*"
        ]
      },
      {
        # Cleans up lineup stores checkpointed after the league was deleted mid-run.
        Sid    = "DeleteOrphanedLineupStores"
        Effect = "Allow"
        Action = [
          "s3:DeleteObject"
        ]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*/yahoo_rosters/*"
        ]
      },
      {
        # METADATA bookkeeping/lease, plus the token engine storing a refreshed Yahoo token.
        Sid    = "ReadWriteDynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem",
          "dynamodb:UpdateItem"
        ]
        Resource = [
          module.dynamodb.primary_table_arn
        ]
      },
      {
        Sid    = "ConsumeAndRequeueBackfillMessages"
        Effect = "Allow"
        Action = [
          "sqs:ReceiveMessage",
          "sqs:DeleteMessage",
          "sqs:GetQueueAttributes",
          "sqs:SendMessage"
        ]
        Resource = [
          "arn:aws:sqs:us-east-1:${var.account_id}:leagueql-yahoo-lineup-backfill-${var.environment}"
        ]
      },
      {
        Sid    = "ReadYahooClientIdSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id"
        ]
      },
      {
        Sid    = "EncryptDecryptYahooTokens"
        Effect = "Allow"
        Action = [
          "kms:Encrypt",
          "kms:Decrypt"
        ]
        Resource = [
          aws_kms_key.yahoo_tokens.arn
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "processing-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-onboarding-processor-role"
  role_description = "Execution role for data processing lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-processor-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-processor-${var.environment}:*"
        ]
      },
      {
        # backend/otel-tracing: the chain Lambdas continue the OTel trace and export to Better Stack;
        # the OTLP source token is a SecureString SSM parameter (out-of-band, never in TF state).
        Sid    = "ReadOtelTokenSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token"
        ]
      },
      {
        Sid    = "WriteDynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem",
          "dynamodb:BatchWriteItem",
          "dynamodb:UpdateItem",
          "dynamodb:GetItem"
        ]
        Resource = [
          module.dynamodb.primary_table_arn
        ]
      },
      {
        Sid    = "S3ListBucket"
        Effect = "Allow"
        Action = [
          "s3:ListBucket",
          "s3:ListBucketVersions"
        ],
        Resource = [
          local.primary_bucket_arn
        ]
      },
      {
        Sid    = "ReadFromS3RawPrefix"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:GetObjectVersion",
        ]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*"
        ]
      },
      {
        Sid    = "ReadFromS3PlayerMetadataPrefix"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
        ]
        Resource = [
          "${local.primary_bucket_arn}/player-metadata/*"
        ]
      },
      {
        Sid    = "ReadFromS3PlayerStatsPrefix"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
        ]
        Resource = [
          "${local.primary_bucket_arn}/player-stats/*"
        ]
      },
      {
        Sid    = "PublishSNSFailureAlerts"
        Effect = "Allow"
        Action = [
          "sns:Publish"
        ]
        Resource = [
          "arn:aws:sns:us-east-1:${var.account_id}:leagueql-lambda-alerts-${var.environment}-east"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "player-metadata-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-sleeper-player-metadata-fetcher-role"
  role_description = "Execution role for Sleeper player data fetcher lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-sleeper-player-metadata-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-sleeper-player-metadata-${var.environment}:*"
        ]
      },
      {
        Sid    = "WriteToS3PlayerMetadataPrefix"
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:PutObjectAcl"
        ]
        Resource = [
          "${local.primary_bucket_arn}/player-metadata/*"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Feature-flag source of truth (backend/feature-flags / frontend/feature-flags) is an SSM Parameter Store parameter
# named `/leagueql/${var.environment}/feature-flags` in each region (each regional
# API Lambda reads its own region's copy), holding the flag JSON. Like the
# Better Stack/Discord SSM values, it is created and edited **out-of-band** in the SSM
# console (a standard-tier `String` — the flags are non-secret booleans) and is never
# managed in TF, so a toggle never needs a `terraform apply`. The Lambda code reads
# all flags off when the parameter is missing, so a fresh environment is safe until the
# value is set. Only the read grant lives in TF (below).

module "api-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-api-role"
  role_description = "Execution role for API lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-api-${var.environment}-east",
          "arn:aws:logs:us-west-2:${var.account_id}:log-group:/aws/lambda/leagueql-api-${var.environment}-west"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-api-${var.environment}-east:*",
          "arn:aws:logs:us-west-2:${var.account_id}:log-group:/aws/lambda/leagueql-api-${var.environment}-west:*"
        ]
      },
      {
        Sid    = "CRUDDynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem",
          "dynamodb:BatchWriteItem",
          "dynamodb:UpdateItem",
          "dynamodb:GetItem",
          "dynamodb:BatchGetItem",
          "dynamodb:Query",
          "dynamodb:DeleteItem",
          "dynamodb:ConditionCheckItem"
        ]
        Resource = [
          module.dynamodb.primary_table_arn,
          module.dynamodb.replica_table_arn,
          "${module.dynamodb.primary_table_arn}/index/GSI1",
          "${module.dynamodb.replica_table_arn}/index/GSI1",
          # GSI3 (sparse all-METADATA index): delete_league queries it to decide
          # whether an owner's last Yahoo league is gone before removing their
          # per-user YAHOO_OAUTH token item (backend/delete-league).
          "${module.dynamodb.primary_table_arn}/index/GSI3",
          "${module.dynamodb.replica_table_arn}/index/GSI3",
          # GSI4 (sparse per-user membership index): GET /me/leagues queries it to
          # list the caller's leagues (backend/user-leagues).
          "${module.dynamodb.primary_table_arn}/index/GSI4",
          "${module.dynamodb.replica_table_arn}/index/GSI4"
        ]
      },
      {
        Sid    = "InvokeOnboarderLambda"
        Effect = "Allow"
        Action = [
          "lambda:InvokeFunction"
        ]
        Resource = [
          "arn:aws:lambda:us-east-1:${var.account_id}:function:leagueql-onboarder-${var.environment}"
        ]
      },
      {
        Sid    = "S3ListBucket"
        Effect = "Allow"
        Action = ["s3:ListBucket"]
        Resource = [
          local.primary_bucket_arn,
          local.secondary_bucket_arn
        ]
      },
      {
        Sid    = "S3DeleteRawDataOnly"
        Effect = "Allow"
        Action = ["s3:DeleteObject"]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*",
          "${local.secondary_bucket_arn}/raw-api-data/*"
        ]
      },
      {
        Sid    = "PublishSNSFailureAlerts"
        Effect = "Allow"
        Action = [
          "sns:Publish"
        ]
        Resource = [
          "arn:aws:sns:us-east-1:${var.account_id}:leagueql-lambda-alerts-${var.environment}-east",
          "arn:aws:sns:us-west-2:${var.account_id}:leagueql-lambda-alerts-${var.environment}-west"
        ]
      },
      {
        # backend/otel-tracing: the API Lambda exports OpenTelemetry traces to Better Stack; the OTLP
        # source token is a SecureString SSM parameter (set out-of-band, never in TF state).
        Sid    = "ReadOtelTokenSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token"
        ]
      },
      {
        # backend/feature-flags: feature flags are resolved at runtime from an SSM Parameter Store
        # parameter (IAM-role access, no secret). The parameter is set out-of-band in
        # the SSM console, never in TF state. Grant read on both regions' copy.
        Sid    = "ReadFeatureFlagsSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/feature-flags",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/feature-flags"
        ]
      },
      {
        # backend/yahoo-oauth: the Yahoo Consumer Key (client_id) is a SecureString SSM
        # parameter (set out-of-band, never in TF state). The app is a PKCE public client, so
        # no client_secret is needed. Grant read on both regions' copies.
        Sid    = "ReadYahooClientIdSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id"
        ]
      },
      {
        # backend/yahoo-oauth: encrypt/decrypt the per-user Yahoo token items with the single
        # us-east-1 KMS key both regional Lambdas target (via YAHOO_KMS_REGION).
        Sid    = "EncryptDecryptYahooTokens"
        Effect = "Allow"
        Action = [
          "kms:Encrypt",
          "kms:Decrypt"
        ]
        Resource = [
          aws_kms_key.yahoo_tokens.arn
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Execution role for the SNS-to-Discord alert forwarder. It only consumes SNS (no
# sns:Publish) and reads the Discord webhook URL from a SecureString SSM parameter.
module "discord-notifier-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-discord-notifier-role"
  role_description = "Execution role for the SNS-to-Discord alert forwarder lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-discord-notifier-${var.environment}-east",
          "arn:aws:logs:us-west-2:${var.account_id}:log-group:/aws/lambda/leagueql-discord-notifier-${var.environment}-west"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-discord-notifier-${var.environment}-east:*",
          "arn:aws:logs:us-west-2:${var.account_id}:log-group:/aws/lambda/leagueql-discord-notifier-${var.environment}-west:*"
        ]
      },
      {
        # The Discord webhook URL lives as a SecureString SSM parameter (set
        # out-of-band, never in TF state). Grant read on both regions' copies; the
        # value is fetched by the Lambda at cold start.
        Sid    = "ReadDiscordWebhookSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/discord/webhook_url",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/discord/webhook_url"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "api-gateway-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-api-gateway-${var.environment}-role"
  role_description = "Role for API Gateway to write logs to Cloudwatch."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "apigateway.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup",
          "logs:DescribeLogGroups",
          "logs:FilterLogEvents",
          "logs:DescribeLogStreams",
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/apigateway/leagueql-api-${var.environment}-east",
          "arn:aws:logs:us-west-2:${var.account_id}:log-group:/aws/apigateway/leagueql-api-${var.environment}-west"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:GetLogEvents",
          "logs:PutLogEvents",
          "logs:FilterLogEvents",
          "logs:DescribeLogStreams"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/apigateway/leagueql-api-${var.environment}-east:*",
          "arn:aws:logs:us-west-2:${var.account_id}:log-group:/aws/apigateway/leagueql-api-${var.environment}-west:*"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Container image for the Sleeper player stats refresher Fargate task. Pushed by CI
# (deploy-fargate-image) before the regional task definition references it.
resource "aws_ecr_repository" "sleeper_player_stats_refresher" {
  provider             = aws.primary
  name                 = "leagueql-sleeper-player-stats-refresher-${var.environment}"
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_ecr_lifecycle_policy" "sleeper_player_stats_refresher" {
  provider   = aws.primary
  repository = aws_ecr_repository.sleeper_player_stats_refresher.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep only the last 10 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 10
        }
        action = {
          type = "expire"
        }
      }
    ]
  })
}

# Task role — the application identity the container assumes at runtime. Repurposed
# from the former Lambda execution role: trust is now ecs-tasks (not lambda) and the
# log-group statements are dropped (the execution role + Terraform-created log group
# handle logging). The S3 read/write statements are unchanged.
module "sleeper-player-stats-refresher-task-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-sleeper-player-stats-refresher-task-role"
  role_description = "Task role for Sleeper player stats refresher Fargate task."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Required so a GetObject on a not-yet-existing stats cache returns 404
        # NoSuchKey (handled as a fresh-start bootstrap) rather than 403 AccessDenied.
        Sid    = "ListBucket"
        Effect = "Allow"
        Action = [
          "s3:ListBucket"
        ]
        Resource = [
          local.primary_bucket_arn
        ]
      },
      {
        Sid    = "ReadPlayerMetadata"
        Effect = "Allow"
        Action = [
          "s3:GetObject"
        ]
        Resource = [
          "${local.primary_bucket_arn}/player-metadata/*"
        ]
      },
      {
        Sid    = "WritePlayerStats"
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:GetObject"
        ]
        Resource = [
          "${local.primary_bucket_arn}/player-stats/sleeper_nfl_player_stats.json"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Execution role — used by the ECS agent (not the app) to pull the image from ECR
# and ship container logs to the task's CloudWatch log group.
module "sleeper-stats-task-exec-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-sleeper-stats-task-exec-role"
  role_description = "Execution role for the Sleeper player stats refresher Fargate task."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ECRAuthToken"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Sid    = "ECRPull"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:GetDownloadUrlForLayer",
          "ecr:BatchGetImage"
        ]
        Resource = [
          aws_ecr_repository.sleeper_player_stats_refresher.arn
        ]
      },
      {
        Sid    = "WriteTaskLogs"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/ecs/leagueql-sleeper-player-stats-refresher-${var.environment}:*"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Invoke role assumed by the CloudWatch Events rule to launch the scheduled task.
module "sleeper-stats-events-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-sleeper-stats-events-role"
  role_description = "Role assumed by EventBridge to run the Sleeper player stats refresher task."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "events.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "RunTask"
        Effect   = "Allow"
        Action   = ["ecs:RunTask"]
        Resource = ["arn:aws:ecs:us-east-1:${var.account_id}:task-definition/leagueql-sleeper-player-stats-refresher-${var.environment}:*"]
      },
      {
        Sid    = "PassTaskRoles"
        Effect = "Allow"
        Action = ["iam:PassRole"]
        Resource = [
          module.sleeper-player-stats-refresher-task-role.role_arn,
          module.sleeper-stats-task-exec-role.role_arn
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# --- Yahoo player-data refresher (backend/yahoo-player-stats-refresher) ---
resource "aws_ecr_repository" "yahoo_player_stats_refresher" {
  provider             = aws.primary
  name                 = "leagueql-yahoo-player-stats-refresher-${var.environment}"
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

resource "aws_ecr_lifecycle_policy" "yahoo_player_stats_refresher" {
  provider   = aws.primary
  repository = aws_ecr_repository.yahoo_player_stats_refresher.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep only the last 10 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 10
        }
        action = {
          type = "expire"
        }
      }
    ]
  })
}

# Task role — the container's runtime identity: it reads/writes the Yahoo player-data caches
# and obtains/refreshes the service account's Yahoo token (DynamoDB item + KMS + SSM client id).
module "yahoo-player-stats-refresher-task-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-yahoo-player-stats-refresher-task-role"
  role_description = "Task role for Yahoo player-data refresher Fargate task."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # So a GetObject on a not-yet-existing cache returns 404 NoSuchKey (fresh-start
        # bootstrap) rather than 403 AccessDenied.
        Sid    = "ListBucket"
        Effect = "Allow"
        Action = [
          "s3:ListBucket"
        ]
        Resource = [
          local.primary_bucket_arn
        ]
      },
      {
        # This task produces both the Yahoo metadata and stats caches.
        Sid    = "ReadWritePlayerCaches"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject"
        ]
        Resource = [
          "${local.primary_bucket_arn}/player-metadata/yahoo_nfl_players.json",
          "${local.primary_bucket_arn}/player-stats/yahoo_nfl_player_stats.json",
          "${local.primary_bucket_arn}/player-stats/test_yahoo*.json"
        ]
      },
      {
        # Read the service account's stored Yahoo token and re-store it on refresh.
        Sid    = "ReadWriteYahooToken"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem"
        ]
        Resource = [
          module.dynamodb.primary_table_arn
        ]
      },
      {
        Sid    = "ReadYahooSsmParameters"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/client_id",
          # The refresher runs east-only, so its service-account/league params live in us-east-1.
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/service_user_id",
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/yahoo/service_league_key"
        ]
      },
      {
        Sid    = "EncryptDecryptYahooTokens"
        Effect = "Allow"
        Action = [
          "kms:Encrypt",
          "kms:Decrypt"
        ]
        Resource = [
          aws_kms_key.yahoo_tokens.arn
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Execution role — used by the ECS agent to pull the image and ship logs.
module "yahoo-stats-task-exec-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-yahoo-stats-task-exec-role"
  role_description = "Execution role for the Yahoo player-data refresher Fargate task."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ECRAuthToken"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Sid    = "ECRPull"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:GetDownloadUrlForLayer",
          "ecr:BatchGetImage"
        ]
        Resource = [
          aws_ecr_repository.yahoo_player_stats_refresher.arn
        ]
      },
      {
        Sid    = "WriteTaskLogs"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/ecs/leagueql-yahoo-player-stats-refresher-${var.environment}:*"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

# Invoke role assumed by the CloudWatch Events rule to launch the scheduled task.
module "yahoo-stats-events-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-yahoo-stats-events-role"
  role_description = "Role assumed by EventBridge to run the Yahoo player-data refresher task."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "events.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "RunTask"
        Effect   = "Allow"
        Action   = ["ecs:RunTask"]
        Resource = ["arn:aws:ecs:us-east-1:${var.account_id}:task-definition/leagueql-yahoo-player-stats-refresher-${var.environment}:*"]
      },
      {
        Sid    = "PassTaskRoles"
        Effect = "Allow"
        Action = ["iam:PassRole"]
        Resource = [
          module.yahoo-player-stats-refresher-task-role.role_arn,
          module.yahoo-stats-task-exec-role.role_arn
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "league-refresh-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-league-refresh-role"
  role_description = "Execution role for the league refresh lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-league-refresh-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ],
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-league-refresh-${var.environment}:*"
        ]
      },
      {
        # backend/otel-tracing: the chain Lambdas continue the OTel trace and export to Better Stack;
        # the OTLP source token is a SecureString SSM parameter (out-of-band, never in TF state).
        Sid    = "ReadOtelTokenSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/betterstack/source_token"
        ]
      },
      {
        # Query GSI2 to enumerate per-platform LEAGUE_LOOKUP items; GetItem the base
        # table to read a Yahoo canonical league's owner_user_id from its METADATA item
        # (backend/scheduled-league-auto-refresh).
        Sid    = "ReadDynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:Query",
          "dynamodb:GetItem"
        ]
        Resource = [
          module.dynamodb.primary_table_arn,
          "${module.dynamodb.primary_table_arn}/index/GSI2"
        ]
      },
      {
        Sid    = "InvokeOnboarderLambda"
        Effect = "Allow"
        Action = [
          "lambda:InvokeFunction"
        ]
        Resource = [
          "arn:aws:lambda:us-east-1:${var.account_id}:function:leagueql-onboarder-${var.environment}"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "admin-report-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-admin-report-role"
  role_description = "Execution role for the nightly admin onboarding-report lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-admin-report-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-admin-report-${var.environment}:*"
        ]
      },
      {
        # Read-only aggregation over METADATA items via the GSI3 all-leagues index.
        Sid    = "QueryDynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:Query"
        ]
        Resource = [
          module.dynamodb.primary_table_arn,
          "${module.dynamodb.primary_table_arn}/index/GSI3"
        ]
      },
      {
        # The Discord webhook URL lives as a SecureString SSM parameter (set
        # out-of-band, never in TF state); the value is fetched by the Lambda at
        # cold start. Same parameter as the discord-notifier lambda.
        Sid    = "ReadDiscordWebhookSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/discord/webhook_url",
          "arn:aws:ssm:us-west-2:${var.account_id}:parameter/leagueql/${var.environment}/discord/webhook_url"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}

module "league-reaper-lambda-role" {
  source           = "../../modules/iam-role"
  role_name        = "leagueql-${var.environment}-league-reaper-role"
  role_description = "Execution role for the nightly unused-league reaper lambda."
  trust_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "lambda.amazonaws.com"
        }
      }
    ]
  })
  role_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CreateLogGroups"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-league-reaper-${var.environment}"
        ]
      },
      {
        Sid    = "CreateLogEvents"
        Effect = "Allow"
        Action = [
          "logs:CreateLogStream",
          "logs:PutLogEvents"
        ]
        Resource = [
          "arn:aws:logs:us-east-1:${var.account_id}:log-group:/aws/lambda/leagueql-league-reaper-${var.environment}:*"
        ]
      },
      {
        # Find idle leagues (GSI3), then re-read and delete their items (GSI1 locates the
        # LEAGUE_LOOKUP entries). Only the primary region is written: the global table
        # replicates the deletes.
        Sid    = "ReadAndDeleteLeagueItems"
        Effect = "Allow"
        Action = [
          "dynamodb:Query",
          "dynamodb:GetItem",
          "dynamodb:BatchWriteItem",
          "dynamodb:DeleteItem"
        ]
        Resource = [
          module.dynamodb.primary_table_arn,
          "${module.dynamodb.primary_table_arn}/index/GSI1",
          "${module.dynamodb.primary_table_arn}/index/GSI3"
        ]
      },
      {
        Sid    = "ListRawLeagueData"
        Effect = "Allow"
        Action = [
          "s3:ListBucket"
        ]
        Resource = [
          local.primary_bucket_arn
        ]
        Condition = {
          StringLike = {
            "s3:prefix" = "raw-api-data/*"
          }
        }
      },
      {
        # Delete markers replicate to the secondary bucket; the raw-api-data/ lifecycle
        # rule then expires the noncurrent versions.
        Sid    = "DeleteRawLeagueData"
        Effect = "Allow"
        Action = [
          "s3:DeleteObject"
        ]
        Resource = [
          "${local.primary_bucket_arn}/raw-api-data/*"
        ]
      },
      {
        # Same Discord webhook SecureString as the discord-notifier lambda.
        Sid    = "ReadDiscordWebhookSsmParameter"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter"
        ]
        Resource = [
          "arn:aws:ssm:us-east-1:${var.account_id}:parameter/leagueql/${var.environment}/discord/webhook_url"
        ]
      }
    ]
  })

  tags = {
    environment = var.environment
    project     = "leagueql"
    managed-by  = "terraform"
  }
}
