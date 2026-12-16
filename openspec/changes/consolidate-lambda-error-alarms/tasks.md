# Tasks

## 1. Terraform

- [x] 1.1 In `infrastructure/regional/main.tf`, remove the `onboarder_errors`, `processor_errors`, `league_refresh_errors`, `league_reaper_errors` and `player_metadata_errors` alarm resources; verify with `grep` that none remain.
- [x] 1.2 Add one `aws_cloudwatch_metric_alarm` on `AWS/Lambda` `Errors` with no dimensions (Sum ≥ 1, 300s, `notBreaching`, SNS alarm + ok actions, prod-east only); verify `terraform fmt -check` and `terraform validate` pass in `infrastructure/regional`.
- [ ] 1.3 Run `terraform plan` for prod east and verify it shows exactly 5 alarms destroyed and 1 created, with no other drift.

## 2. Specs and docs

- [x] 2.1 Run `npx @fission-ai/openspec@latest validate consolidate-lambda-error-alarms --strict` and verify it passes.
- [x] 2.2 Check `docs/` for references to the removed alarm names and update any found; verify with `grep -rn "onboarder-prod-errors\|processor-prod-errors" docs`.

## Workflow follow-up

- After apply, confirm in AWS that 9 alarms exist account-wide, then archive with `/opsx:archive`.
