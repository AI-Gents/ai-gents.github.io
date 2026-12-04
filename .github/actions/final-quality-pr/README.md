# Final quality PR

[The shared action](action.yml) reviews one pull request using [the quality prompt](prompt.md), a complete text diff, GitHub review and check evidence, and bounded, read-only file and search tools on the reviewed base.
The review phase gets the Codex credential and a read-only GitHub token in separate steps.
The publish phase applies a decision after re-reading the PR and checking the reviewed head, base and review state.

Call the action from separate review and publication jobs on a trusted checkout.
Pass `CODEX_ACCESS_TOKEN` to review.
Pass a repository-scoped `PR_REVIEW_GITHUB_TOKEN` with Contents and Pull requests write to repair, merge or close PRs.
The workflow token publishes holds. App-authored commits and merges trigger the configured GitHub workflows.
Specify the repository validation check by setting `validation-check`.

Treat merge-policy changes, drafts and non-default targets as maintainer decisions.
The reviewer may propose one bounded repair for a same-repository PR. Uncertain changes receive a hold explaining the missing evidence.
Manual runs default to summary-only.
The public caller resolves a completed validation run to its exact open PR head using GitHub metadata without reading any workflow artifact.

## GitHub App credential

Register a private GitHub App with Contents and Pull requests write access, default Metadata read access, and webhooks disabled.
Install it on the selected repositories.
Keep the private key on the trusted rotation host.
Use [the rotator](rotate-token.py) with an owner-only JSON file containing `owner`, `client_id`, `installation_id`, `key` (PEM path relative to the configuration file), and `repositories` (repository names).
Run it every ten minutes to publish short-lived per-repository `PR_REVIEW_GITHUB_TOKEN` values.
Its check mode verifies the installation and mints a scoped token without writing secrets.

A repair may update regular text files already in a PR's diff and add regression tests under `tests/`.
The publisher commits against the expected head in one atomic GitHub mutation.
Validation and review run again on the repaired head.

Temporary draft for the final review workflow smoke test, updated to exercise re-review.
