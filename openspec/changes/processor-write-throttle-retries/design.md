# Design

## Context

See proposal.md. `batch_writer` resubmits partially throttled batches itself; the error surfaces only when a whole request is rejected and botocore's attempts run out.

## Goals / Non-Goals

**Goals:** complete onboarding through temporary partition throttling.

**Non-Goals:** reducing write volume, changing the key design, changing other Lambdas or `job_status`'s client.

## Decisions

- Processor-only `Config(retries={"mode": "adaptive", "max_attempts": 10})` for its DynamoDB resource and client. Adaptive mode adds client-side rate limiting to exponential backoff.
  - Alternative: change the shared `RETRY_CONFIG`. Rejected: it would slow failures in request-path Lambdas with short timeouts.
  - Alternative: pace writes by hand or spread the partition key. Rejected: more code or a data migration for a transient condition.

## Risks / Trade-offs

- [Backoff pushes a run past the 300s timeout] → the writes normally take about 12s, leaving a wide margin.
- [The adaptive limiter stays slowed on a warm container] → it speeds up again as requests succeed.
