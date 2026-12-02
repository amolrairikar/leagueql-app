## ADDED Requirements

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
