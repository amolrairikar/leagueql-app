## MODIFIED Requirements

### Requirement: Show the playoff cutoff line
The standings table SHALL draw a cutoff line after the league's configured number of playoff teams, visually distinguishing seeds that would make the playoffs, and SHALL mark teams that have clinched a playoff spot with a checkmark and teams that are mathematically eliminated with a red X. When the playoff-team count was not provided by the platform and a default was used, the cutoff SHALL be labeled as assumed.

#### Scenario: Cutoff at configured count
- **WHEN** the league settings report `num_playoff_teams`
- **THEN** the cutoff line is drawn after that many seeds and those seeds are marked as making the playoffs

#### Scenario: Assumed cutoff note
- **WHEN** the playoff-team count was defaulted (platform omitted it)
- **THEN** the cutoff is labeled to indicate the count is assumed

#### Scenario: Clinched seed
- **WHEN** a team has secured a top-`num_playoff_teams` seed by wins alone regardless of any remaining pick
- **THEN** its row shows a clinched indicator

#### Scenario: Tie-only rivals do not clinch
- **WHEN** a team leads on wins but a rival could still finish tied with it on wins, leaving the seat to the points-for tiebreaker
- **THEN** its row does not show a clinched indicator

#### Scenario: Eliminated team
- **WHEN** at least `num_playoff_teams` rivals already have strictly more wins than the team can reach by winning all of its remaining unpicked games
- **THEN** its row shows a red X eliminated indicator

#### Scenario: Tie-only rivals do not eliminate
- **WHEN** a team's best possible win total only ties rivals' current wins, leaving the seat to the points-for tiebreaker
- **THEN** its row does not show an eliminated indicator

#### Scenario: Indicators hidden when all games are picked
- **WHEN** every remaining matchup has a pick
- **THEN** no row shows a clinched or eliminated indicator
