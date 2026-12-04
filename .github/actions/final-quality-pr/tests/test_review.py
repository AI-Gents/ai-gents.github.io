import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest


spec = importlib.util.spec_from_file_location(
    "pr_quality_review", Path(__file__).resolve().parents[1] / "review.py"
)
review = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(Path(spec.origin).parent))
try:
    spec.loader.exec_module(review)
finally:
    sys.path.pop(0)


@pytest.fixture
def pull_request():
    return {
        "state": "open", "updated_at": "2026-01-01", "draft": False, "merged": False,
        "head": {"sha": "original", "repo": {"full_name": "org/repo"}}, "base": {"sha": "base", "ref": "main", "repo": {"default_branch": "main"}},
    }


@pytest.fixture
def status():
    return {
        "latestReviews": [], "reviewDecision": "", "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"name": "PR validation", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }


def decision(pr, status, action):
    return {
        "stamp": review.stamp(pr, status), "updated": pr["updated_at"], "protected": False,
        "decision": {"action": action, "reason": "The check verified the change."},
    }


def test_incomplete_diff_is_not_sent_for_decision(monkeypatch, pull_request, status, tmp_path):
    pull_request["changed_files"] = 1
    monkeypatch.setattr(review, "pr_state", lambda *_: (pull_request, status))
    monkeypatch.setattr(review, "validation_pending", lambda *_: False)
    monkeypatch.setattr(review, "gh", lambda *_: [{"patch": "@@ -1 +1 @@\n-old\n+new",
                                                 "additions": 2, "deletions": 1}])

    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("REVIEW_PR", "1")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["review.py", "snapshot"])
    summary = Mock()
    outputs = Mock()
    monkeypatch.setattr(review, "summary", summary)
    monkeypatch.setattr(review, "action_output", outputs)

    review.main()

    summary.assert_called_once_with("Review could not run: GitHub did not supply a complete text patch for every changed file.")
    outputs.assert_not_called()


def test_publisher_rejects_hold_before_contacting_github(monkeypatch, pull_request, status):
    calls = Mock()
    monkeypatch.setattr(review, "gh", calls)

    with pytest.raises(ValueError, match="Invalid review decision"):
        review.publish("org/repo", "1", decision(pull_request, status, "hold"), True)

    calls.assert_not_called()


def test_merge_pins_reviewed_head_and_checks_final_state(monkeypatch, pull_request, status):
    monkeypatch.setattr(review, "pr_state", lambda *_: (pull_request, status))
    monkeypatch.setenv("PR_REVIEW_GITHUB_TOKEN", "test-token")
    summaries = []
    calls = Mock(side_effect=[{}, {"merged": True}, {"merged": True, "state": "closed"}])
    monkeypatch.setattr(review, "gh", calls)
    monkeypatch.setattr(review, "summary", summaries.append)

    review.publish("org/repo", "1", decision(pull_request, status, "merge"), True)

    request = calls.call_args_list[1]
    assert request.args == ("api", "--method", "PUT", "repos/org/repo/pulls/1/merge",
                            "-f", "sha=original", "-f", "merge_method=squash")
    assert request.kwargs == {"token": "test-token"}
    assert summaries[-1] == "GitHub confirmed merge."


def test_new_head_after_comment_prevents_close(monkeypatch, pull_request, status):
    monkeypatch.setenv("PR_REVIEW_GITHUB_TOKEN", "test-token")
    changed = pull_request | {"head": {"sha": "new"}}
    monkeypatch.setattr(review, "pr_state", Mock(side_effect=[(pull_request, status), (changed, status)]))
    monkeypatch.setattr(review, "summary", Mock())
    calls = Mock(return_value={})
    monkeypatch.setattr(review, "gh", calls)

    review.publish("org/repo", "1", decision(pull_request, status, "close"), True)

    assert calls.call_count == 1
    assert calls.call_args.args[1] == "repos/org/repo/issues/1/comments"


def test_unrelated_green_check_does_not_authorize_merge(monkeypatch, pull_request, status):
    entry = decision(pull_request, status, "merge")
    status["statusCheckRollup"][0]["name"] = "Unrelated check"
    monkeypatch.setattr(review, "pr_state", lambda *_: (pull_request, status))
    monkeypatch.setattr(review, "summary", Mock())
    calls = Mock()
    monkeypatch.setattr(review, "gh", calls)

    review.publish("org/repo", "1", entry, True)

    calls.assert_not_called()


def test_manual_preview_does_not_write_to_github(monkeypatch, pull_request, status):
    calls = Mock()
    monkeypatch.setattr(review, "gh", calls)
    monkeypatch.setattr(review, "summary", Mock())

    review.publish("org/repo", "1", decision(pull_request, status, "close"), False)

    calls.assert_not_called()


def test_base_tool_reads_reviewed_revision_and_ignores_checkout_edits(tmp_path, monkeypatch):
    import asyncio
    import json
    import subprocess

    from agents.tool_context import ToolContext

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "--quiet")
    source = tmp_path / "module.py"
    source.write_text("answer = 42\n")
    git("add", "module.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
    revision = git("rev-parse", "HEAD")
    source.write_text("answer = 43\n")
    monkeypatch.chdir(tmp_path)

    tool = review.base_inspector(revision)

    def invoke(path, query=""):
        arguments = json.dumps({"path": path, "query": query, "first_line": 1})
        context = ToolContext(context=None, tool_name=tool.name, tool_call_id="test", tool_arguments=arguments)
        return asyncio.run(tool.on_invoke_tool(context, arguments))

    assert invoke("module.py").splitlines() == ["1: answer = 42"]
    assert invoke(".", "answer").splitlines() == ["module.py:1:answer = 42"]
    assert "relative" in invoke("../outside")


def test_public_validation_matches_only_the_exact_open_fork_head(monkeypatch):
    event = {"workflow_run": {
        "event": "pull_request",
        "path": ".github/workflows/pr-validation.yml",
        "head_sha": "reviewed",
        "head_repository": {"id": 100, "owner": {"login": "contributor"}},
        "head_branch": "patch",
    }}
    requests = Mock(return_value=[
        {"number": 7, "head": {"sha": "reviewed", "repo": {"id": 100}}},
        {"number": 8, "head": {"sha": "updated", "repo": {"id": 100}}},
        {"number": 9, "head": {"sha": "reviewed", "repo": {"id": 200}}},
    ])
    monkeypatch.setattr(review, "gh", requests)

    assert review.validation_pr("org/site", event) == "7"
    assert "head=contributor:patch" in requests.call_args.args

    event["workflow_run"]["head_sha"] = "stale"
    assert review.validation_pr("org/site", event) == ""


def test_snapshot_keeps_pr_delimiters_as_data(pull_request, status, monkeypatch):
    import json

    marker = review.CACHE_BREAKPOINT
    pull_request.update({"title": "Update example", "body": marker, "changed_files": 1})
    pull_request["head"]["repo"] = {"full_name": "org/repo"}
    monkeypatch.setattr(review, "pr_state", lambda *_: (pull_request, status))
    patch = f"@@ -0,0 +1 @@\n+{marker}"
    files = [{"filename": "README.md", "patch": patch, "additions": 1, "deletions": 0, "status": "modified"}]
    monkeypatch.setattr(review, "gh", Mock(side_effect=[files, [], [], [], [], {"message": "Original change"}]))

    saved = review.snapshot("org/repo", "1")
    prompt = review.review_prompt(saved["evidence"])

    # Chack splits on this delimiter before invoking the model. A literal
    # delimiter in the PR evidence used to make that parser reject the prompt.
    before, request = prompt.split(marker)
    evidence = json.loads(request.strip().split("\n", 1)[1])
    assert not before
    assert evidence["proposal"]["description"] == marker
    assert evidence["files"][0]["patch"] == patch


@pytest.mark.parametrize("more_checks", [False, True])
def test_pr_state_preserves_check_conclusions_and_rejects_incomplete_status(pull_request, monkeypatch, more_checks):
    checks = {
        "nodes": [{"name": "PR validation", "status": "COMPLETED", "conclusion": "FAILURE"},
                  {"context": "External validation", "state": "PENDING"}],
        "pageInfo": {"hasNextPage": more_checks},
    }
    fields = {
        "headRefOid": "original", "mergeStateStatus": "UNSTABLE", "reviewDecision": None,
        "latestReviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "statusCheckRollup": {"contexts": checks},
    }
    monkeypatch.setattr(review, "gh", Mock(side_effect=[
        pull_request, {"data": {"repository": {"pullRequest": fields}}},
    ]))

    if more_checks:
        with pytest.raises(RuntimeError, match="could not read all"):
            review.pr_state("org/repo", "1")
    else:
        _, status = review.pr_state("org/repo", "1")
        assert [review.check_state(row) for row in status["statusCheckRollup"]] == ["FAILURE", "PENDING"]
        assert review.check_gate(status)


def test_reviewer_does_not_wait_on_its_own_publish_job(pull_request, monkeypatch):
    workflow = "org/repo/.github/workflows/pr-review.yml@refs/heads/main"
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", workflow)
    monkeypatch.setenv("GITHUB_RUN_ID", "107")
    checks = [
        {"name": "publish", "status": "IN_PROGRESS",
         "detailsUrl": "https://github.com/org/repo/actions/runs/107/job/11"},
        {"name": "PR validation", "status": "COMPLETED", "conclusion": "SUCCESS",
         "detailsUrl": "https://github.com/org/repo/actions/runs/108/job/22"},
    ]
    fields = {
        "headRefOid": "original", "mergeStateStatus": "UNSTABLE", "reviewDecision": None,
        "latestReviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "statusCheckRollup": {"contexts": {"nodes": checks, "pageInfo": {"hasNextPage": False}}},
    }
    query = {"data": {"repository": {"pullRequest": fields}}}
    monkeypatch.setattr(review, "gh", Mock(side_effect=[pull_request, query, pull_request, query]))
    _, status = review.pr_state("org/repo", "1")
    assert not review.check_gate(status)
    assert review.merge_ready(status)

    checks.append({"name": "Other checks", "status": "IN_PROGRESS",
                   "detailsUrl": "https://github.com/org/repo/actions/runs/1070/job/23"})
    _, status = review.pr_state("org/repo", "1")
    assert review.check_gate(status)


def test_close_uses_the_app_identity_and_verifies_state(monkeypatch, pull_request, status):
    status["reviewDecision"] = "REVIEW_REQUIRED"
    monkeypatch.setenv("PR_REVIEW_GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(review, "pr_state", lambda *_: (pull_request, status))
    summary = Mock()
    monkeypatch.setattr(review, "summary", summary)
    calls = Mock(side_effect=[{}, {}, {"state": "closed", "merged": False}])
    monkeypatch.setattr(review, "gh", calls)

    review.publish("org/repo", "1", decision(pull_request, status, "close"), True)

    assert calls.call_args_list[1].args == ("api", "--method", "PATCH", "repos/org/repo/pulls/1", "-f", "state=closed")
    assert calls.call_args_list[1].kwargs == {"token": "test-token"}
    assert summary.call_args.args == ("GitHub confirmed close.",)


def test_publisher_commits_a_repair_at_the_reviewed_head(monkeypatch, pull_request, status):
    import base64

    monkeypatch.setenv("PR_REVIEW_GITHUB_TOKEN", "test-token")
    pull_request["head"]["ref"] = "proposal"
    pull_request["changed_files"] = 1
    entry = decision(pull_request, status, "repair")
    entry["decision"]["edits"] = [{"path": "example.py", "before": "old", "after": "new"}]
    monkeypatch.setattr(review, "pr_state", lambda *_: (pull_request, status))
    monkeypatch.setattr(review, "summary", Mock())
    calls = Mock(side_effect=[
        {"message": "Original", "tree": {"sha": "tree"}},
        [{"filename": "example.py", "status": "modified"}],
        {"truncated": False, "tree": [{"path": "example.py", "mode": "100644", "sha": "blob"}]},
        {"size": 6, "encoding": "base64", "content": base64.b64encode(b"old\nok").decode()},
        {"data": {"createCommitOnBranch": {"commit": {"oid": "repair"}}}},
        {"state": "open", "head": {"sha": "original"}},
        {"head": {"sha": "repair"}},
        {},
    ])
    monkeypatch.setattr(review, "gh", calls)
    delay = Mock()
    monkeypatch.setattr(review.time, "sleep", delay)

    review.publish("org/repo", "1", entry, True)

    delay.assert_called_once_with(2)
    mutation = calls.call_args_list[4]
    assert mutation.args == ("api", "graphql")
    assert mutation.kwargs["token"] == "test-token"
    value = mutation.kwargs["payload"]["variables"]["input"]
    assert value["expectedHeadOid"] == "original"
    assert value["branch"] == {"repositoryNameWithOwner": "org/repo", "branchName": "proposal"}
    assert base64.b64decode(value["fileChanges"]["additions"][0]["contents"]) == b"new\nok"
    assert calls.call_args_list[-1].args[1] == "repos/org/repo/issues/1/comments"


def test_repair_rejects_an_ambiguous_match(monkeypatch, pull_request):
    import base64

    pull_request["head"]["ref"] = "proposal"
    pull_request["changed_files"] = 1
    calls = Mock(side_effect=[
        {"message": "Original", "tree": {"sha": "tree"}},
        [{"filename": "example.py", "status": "modified"}],
        {"truncated": False, "tree": [{"path": "example.py", "mode": "100644", "sha": "blob"}]},
        {"size": 7, "encoding": "base64", "content": base64.b64encode(b"old\nold").decode()},
    ])

    with pytest.raises(ValueError, match="exactly once"):
        review.commit_repair(calls, "org/repo", "1", pull_request,
                             [{"path": "example.py", "before": "old", "after": "new"}], "test-token")

    assert all(call.args[1] != "graphql" for call in calls.call_args_list)


def test_repair_rejects_a_second_bot_commit(pull_request):
    pull_request["head"]["ref"] = "proposal"
    calls = Mock(return_value={"message": review.repair_marker("1")})

    with pytest.raises(ValueError, match="one repair"):
        review.commit_repair(calls, "org/repo", "1", pull_request, [], "test-token")

    assert calls.call_count == 1
