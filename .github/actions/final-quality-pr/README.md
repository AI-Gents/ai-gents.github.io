# Final quality PR

[The shared action](action.yml) decides every ready pull request against the default branch: **merge**, **repair** (the reviewer commits a fix, then reviews again), or **close**. There is no other outcome. Code: [review.py](review.py) (evidence, decision, publication, sweep), [repair.py](repair.py) (repair commits), [prompt.md](prompt.md) (system prompt).

## Phases

| Phase | Launched by | Does |
|---|---|---|
| `review` | the caller's `pull_request_target`, `workflow_run` (CI finished) or `workflow_dispatch` | Exits if a `workflow_run` is for an older head than the PR's (the new head's CI starts its own review). Waits up to `CHECK_WAIT` for the PR's checks (its own workflow excluded) and exits cleanly if they are still running or, outside `workflow_dispatch`, if none has started yet; reruns failed Actions jobs once (`run_attempt == 1`) and exits (a rerun GitHub refuses, such as for a run over 30 days old, is judged as the failure it is); otherwise fetches the head, the merge base and the current main tip and builds bounded evidence (diff, files main changed since the branch point, a log tail for every failed check sharing `MAX_LOG_TOTAL` and ending before the runner's post-job cleanup, or the reason the log could not be read, discussion, other open PRs, `allowed_actions`/`not_allowed`). The model reviews with read-only tools on all three revisions and read-only tools for the owner's other repositories; if that read token cannot be minted the review fails instead of deciding without them. Checks are read in pages of 100, so any number of checks is judged. Its decision is rejected and redecided once if it is outside `allowed_actions` or a repair does not apply. Merge trust and the discussion are read once and feed the evidence, the allowed actions and the fingerprint. Output: `{head, state, decision}`; `state` fingerprints what was judged besides the head (title, description, draft, base, main tip, mergeability, the newest conversation and inline comments by id and edit time, checks, reviews, merge trust). |
| `publish` | the caller's second job | Mints a repository-scoped App token (Contents, Pull requests and Workflows write only); acts only if the PR is still open, ready, targeting the default branch, and at the reviewed head; if `state` changed (main moved, checks, reviews or description changed) it starts a fresh review instead. Merge: squash pinned to that head, reason in the commit message, no comment; a refused merge (405/409) also starts a fresh review. After 3 consecutive requeues it stops and the sweep picks the PR up. Repair: one `createCommitOnBranch` commit on the reviewed head (headline `Final quality review repair for PR #N`, body = reason), which retriggers CI and the review. Close: re-checks the head, posts the reason once (a retry does not repeat it), then closes; a failed close deletes the comment. |
| `sweep` | hourly [`final-quality-sweep.yml`](../../workflows/final-quality-sweep.yml) in this repository (local copy of the action) | Mints an installation-wide token downscoped to Actions write and Pull requests read, and, reading every page of open PRs and runs, dispatches a review for open, non-draft PRs against the default branch idle more than `SWEEP_IDLE_SECONDS` with no review queued or running, so no PR is left undecided. A queued or running review older than `STALE_RUN_SECONDS` is cancelled and replaced. |

## Rules enforced in code

- `merge` is not allowed with failed checks (a check pending longer than `STALE_CHECK_SECONDS` since its current attempt started or its suite last changed counts as failed `STALE`, so a stuck check ends in a decision instead of deferring forever), a conflicting branch or mergeability GitHub has not computed, no check on the head, or an author whose repository permission (`collaborators/{login}/permission`) is below write, unless a person with write access dispatched the review (a fresh review this reviewer starts for the same head keeps that authorization through `trusted_head`; a new head needs a new dispatch).
- `repair` is not allowed for forks, conflicting branches, or a head that is already a repair. Repairs never edit `.github/`, `AGENTS.md` or `CODEOWNERS`.
- Drafts and PRs not targeting the default branch are skipped.
- Manual dispatches preview only unless `apply` is set.
- Dispatches are not restricted to the default branch. Dispatching needs write access, and write access can already push a branch workflow that reads the same repository and organization secrets, so a ref check would add no protection. It would also stop maintainers from previewing a reviewer change from its branch.

## Caller setup

Each repository's `.github/workflows/pr-review.yml` (workflow name `Final quality PR`) triggers on `pull_request_target` (reopened, ready_for_review, edited; new commits are reviewed when their CI completes, never on the push, so a slower CI workflow is always registered first), on `workflow_run` of its CI workflows (same-repository heads only: fork runs carry no PR number for the per-PR concurrency group), and on `workflow_dispatch` (`pr`, `apply`, `attempt`, `trusted_head`), with job permissions `actions: write` (flaky reruns, requeues) plus read on contents, pull requests, checks and statuses. It passes `secrets.CODEX_ACCESS_TOKEN`, `vars.FINAL_QUALITY_PR_CLIENT_ID` and `secrets.FINAL_QUALITY_PR_APP_KEY` (set per repository: on the GitHub Free plan, organization secrets and variables do not reach private repositories).

The GitHub App needs Contents, Pull requests, Workflows (to merge PRs that change workflows) and Actions (sweep dispatch) write, Metadata read, webhooks disabled, installed on the reviewed repositories.

## Tests

`python -m pytest -q tests` with `pytest` and `openai-agents` installed.
