"""Gather PR evidence, ask for a decision, then verify and publish it."""
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time

from repair import collect_edits, commit_repair, repair_marker

REVIEW_MODEL = "gpt-5.6-sol"
MAX_FILES = 60
MAX_EVIDENCE = 100_000
MAX_REASON = 1_000
MAX_SOURCE_BYTES = 16_000
CACHE_BREAKPOINT = "<!-- CHACK_PROMPT_CACHE_BREAKPOINT -->"
WAIT_FOR_CHECKS = 480
ACTIONS = ("merge", "repair", "close", "hold")
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "reason", "edits"],
    "properties": {
        "action": {"enum": list(ACTIONS), "type": "string"},
        "reason": {"type": "string"},
        "edits": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["path", "before", "after"],
            "properties": {key: {"type": "string"} for key in ("path", "before", "after")},
        }},
    },
}


def gh(*args, token=None, payload=None):
    env = dict(os.environ)
    env.pop("PR_REVIEW_GITHUB_TOKEN", None)
    if token:
        env["GH_TOKEN"] = token
    if payload is None:
        return json.loads(subprocess.check_output(["gh", *args], env=env, timeout=60))
    result = subprocess.run(["gh", *args, "--input", "-"], input=compact(payload),
                            text=True, stdout=subprocess.PIPE, env=env, check=True, timeout=60)
    return json.loads(result.stdout)


def endpoint(repo, number):
    return f"repos/{repo}/pulls/{number}"


PR_STATE_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      headRefOid
      mergeStateStatus
      reviewDecision
      latestReviews(first: 100) {
        nodes { id state submittedAt body }
        pageInfo { hasNextPage }
      }
      statusCheckRollup {
        contexts(first: 100) {
          nodes {
            ... on CheckRun { name status conclusion detailsUrl }
            ... on StatusContext { context state }
          }
          pageInfo { hasNextPage }
        }
      }
    }
  }
}
"""


def pr_state(repo, number):
    pr = gh("api", endpoint(repo, number))
    if pr["state"] != "open":
        return pr, {"latestReviews": [], "reviewDecision": "", "mergeStateStatus": "", "statusCheckRollup": []}
    owner, name = repo.split("/")
    # The default gh field selection includes Actions run metadata. Fetch the
    # check fields directly so the repository token only needs check access.
    result = gh("api", "graphql", "-f", f"query={PR_STATE_QUERY}", "-f", f"owner={owner}",
                "-f", f"repo={name}", "-F", f"number={number}")
    fields = result["data"]["repository"]["pullRequest"]
    if fields["headRefOid"] != pr["head"]["sha"]:
        raise RuntimeError("The pull request head changed while reading GitHub status")
    reviews = fields["latestReviews"]
    rollup = fields["statusCheckRollup"]
    checks = rollup["contexts"] if rollup else {"nodes": [], "pageInfo": {"hasNextPage": False}}
    if reviews["pageInfo"]["hasNextPage"] or checks["pageInfo"]["hasNextPage"]:
        raise RuntimeError("The reviewer could not read all review and check states")
    external_checks = [row for row in checks["nodes"] if not own_reviewer_check(repo, row)]
    return pr, {"latestReviews": reviews["nodes"], "reviewDecision": fields["reviewDecision"] or "",
                "mergeStateStatus": fields["mergeStateStatus"], "statusCheckRollup": external_checks,
                "reviewerChecks": len(external_checks) != len(checks["nodes"])}


def own_reviewer_check(repo, row):
    if not os.environ.get("GITHUB_WORKFLOW_REF", "").startswith(f"{repo}/.github/workflows/pr-review.yml@"):
        return False
    run = os.environ.get("GITHUB_RUN_ID", "")
    if not run.isdigit():
        return False
    base = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    url = row.get("detailsUrl") or ""
    prefix = f"{base}/{repo}/actions/runs/{run}"
    return url == prefix or url.startswith(prefix + "/")


def stamp(pr, status):
    return {
        "head": pr["head"]["sha"],
        "base": pr["base"]["sha"],
        "target": pr["base"]["ref"],
        "draft": pr["draft"],
        "reviews": [[row.get(key) for key in ("id", "state", "submittedAt")]
                    for row in status["latestReviews"]],
        "decision": status["reviewDecision"],
    }


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def focused_pr(pr):
    return {"title": pr["title"][:300], "description": (pr["body"] or "")[:6000], "draft": pr["draft"]}


def full_patch(item):
    # Compare GitHub's file-level counts with the actual diff to detect a partial
    # patch. A rename with no edits still has enough evidence in the file metadata.
    patch = item.get("patch", "")
    return (
        sum(line.startswith("+") for line in patch.splitlines()) == item["additions"]
        and sum(line.startswith("-") for line in patch.splitlines()) == item["deletions"]
        and (bool(patch) or (item["status"] == "renamed" and item["changes"] == 0))
    )


def protected_path(path):
    return path.startswith(".github/") or path in {"AGENTS.md", "CODEOWNERS", "docs/CODEOWNERS"}


def snapshot(repo, number):
    pr, status = pr_state(repo, number)
    head_repo = pr["head"]["repo"]
    deadline = time.monotonic() + WAIT_FOR_CHECKS
    while (pr["state"] == "open" and not pr["draft"] and head_repo
           and head_repo["full_name"] == repo and validation_pending(status)
           and time.monotonic() < deadline):
        time.sleep(20)
        pr, status = pr_state(repo, number)
        head_repo = pr["head"]["repo"]
    result = {"stamp": stamp(pr, status), "updated": pr["updated_at"], "protected": False}
    if pr["state"] != "open":
        return result | {"reason": "GitHub already shows this PR as closed."}
    if not 0 < pr["changed_files"] <= MAX_FILES:
        return result | {"reason": "The PR diff is empty or outside the file review budget."}
    api = endpoint(repo, number)
    files = gh("api", f"{api}/files?per_page={MAX_FILES}")
    if len(files) != pr["changed_files"] or not all(full_patch(item) for item in files):
        return result | {"reason": "GitHub did not supply a complete text patch for every changed file."}

    result["protected"] = any(protected_path(item[key]) for item in files
                              for key in ("filename", "previous_filename") if key in item)
    comments = gh("api", f"repos/{repo}/issues/{number}/comments?per_page=12&direction=desc")
    inline = gh("api", f"{api}/comments?per_page=12&direction=desc")
    commits = gh("api", f"{api}/commits?per_page=12")
    related = gh("api", f"repos/{repo}/pulls?state=open&per_page=15")
    current, current_status = pr_state(repo, number)
    if current["state"] != "open" or current["updated_at"] != pr["updated_at"] or stamp(current, current_status) != result["stamp"]:
        return result | {"reason": "The PR changed while its evidence was being collected."}
    repair_available = bool(head_repo and head_repo["full_name"] == repo and not pr["draft"] and not result["protected"])
    if repair_available:
        head_commit = gh("api", f"repos/{repo}/git/commits/{pr['head']['sha']}")
        repair_available = head_commit["message"].splitlines()[:1] != [repair_marker(number)]
    evidence = {
        "repair_available": repair_available,
        "pr": f"https://github.com/{repo}/pull/{number}",
        "proposal": focused_pr(pr),
        "files": [{key: item[key] for key in ("filename", "previous_filename", "status", "patch") if key in item}
                  for item in files],
        "recent_conversation_sample": [(item["body"] or "")[:1000] for item in comments],
        "inline_review_sample": [{"path": row["path"], "line": row.get("line"), "body": (row["body"] or "")[:1000]}
                                 for row in inline],
        "review_summaries": [{"state": row["state"], "body": (row.get("body") or "")[:1000]}
                             for row in status["latestReviews"][:12]],
        "commit_message_sample": [row["commit"]["message"][:400] for row in commits],
        "open_pr_sample": [{"number": row["number"], "title": row["title"][:300]}
                           for row in related if row["number"] != int(number)],
        "checks": [{"name": row.get("name", row.get("context")), "state": check_state(row)}
                   for row in status["statusCheckRollup"][:30]],
    }
    # Keep PR text intact as JSON data without giving it native prompt delimiters.
    encoded = compact(evidence).replace("<", r"\u003c")
    if len(encoded) > MAX_EVIDENCE:
        return result | {"reason": "The complete patch and its metadata exceed the review budget."}
    return result | {"evidence": encoded}


def validate_decision(decision):
    if (not isinstance(decision, dict) or decision.keys() not in ({"action", "reason"}, {"action", "reason", "edits"})
            or decision["action"] not in ACTIONS or not isinstance(decision["reason"], str)
            or not decision["reason"].strip() or len(decision["reason"]) > MAX_REASON):
        raise ValueError("Invalid review decision")
    validated = {"action": decision["action"], "reason": " ".join(decision["reason"].split())}
    if validated["action"] == "repair":
        validated["edits"] = collect_edits(decision.get("edits"))
    elif decision.get("edits", []) != []:
        raise ValueError("Only a repair may contain edits.")
    return validated


def base_inspector(revision):
    """Expose bounded, literal Git reads of the reviewed base revision."""
    from agents import function_tool

    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Invalid base revision")

    def inspect_base(path: str, query: str = "", first_line: int = 1) -> str:
        """Read a file excerpt or find a fixed string under a path in the reviewed base."""
        clean = PurePosixPath(path)
        if clean.is_absolute() or ".." in clean.parts or ":" in path or len(path) > 400:
            return "Supply a relative repository path."
        if len(query) > 160 or not 1 <= first_line <= 100_000:
            return "The query or line number exceeds the retrieval budget."
        try:
            if query:
                args = ["git", "grep", "-I", "-n", "-F", "-m", "5", "-e", query, revision,
                        "--", f":(literal){clean}"]
                with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as git:
                    output = git.stdout.read(MAX_SOURCE_BYTES + 1)
                    if len(output) > MAX_SOURCE_BYTES:
                        git.terminate()
            else:
                reference = f"{revision}:{clean}"
                size = subprocess.check_output(
                    ["git", "cat-file", "-s", reference], stderr=subprocess.DEVNULL, timeout=10,
                )
                if int(size) > 256_000:
                    return "This base file exceeds the read limit. Search within the file for specific text."
                contents = subprocess.check_output(
                    ["git", "show", reference], stderr=subprocess.DEVNULL, timeout=10,
                )
                if b"\0" in contents:
                    return "This base file is binary."
                lines = contents.splitlines(keepends=True)
                output = b"".join(str(index).encode() + b": " + line for index, line in enumerate(
                    lines[first_line - 1:first_line + 119], first_line,
                ))
        except (OSError, ValueError, subprocess.SubprocessError):
            return "The reviewed base is unavailable for this path."
        if not output:
            return "No match or unavailable base path."
        text = output[:MAX_SOURCE_BYTES].decode(errors="replace").replace(revision + ":", "")
        return text + ("\n[byte limit reached]" if len(output) > MAX_SOURCE_BYTES else "")

    return function_tool(inspect_base)


def review_prompt(evidence):
    return f"{CACHE_BREAKPOINT}\nReview the assigned PR using this evidence.\n{evidence}"


def decide(saved):
    if "reason" in saved:
        return {"action": "hold", "reason": saved["reason"]}
    from chack_agent import AgentConfig, Chack, ChackConfig, CredentialsConfig, LoggingConfig
    from chack_agent import ModelConfig, SessionConfig, ToolsConfig

    token = os.environ.get("CODEX_ACCESS_TOKEN")
    if not token:
        raise ValueError("CODEX_ACCESS_TOKEN is missing")
    config = ChackConfig(
        model=ModelConfig(provider="codex", api_key_type="codex", primary=REVIEW_MODEL),
        agent=AgentConfig(main_action="github_action", sub_action="pr_quality_review",
                          max_runtime_minutes=20, require_task_steps_manager_init_first=False,
                          output_schema_json=SCHEMA, output_schema_name="pr_decision",
                          output_schema_strict=True, budget_tool_injection_enabled=False),
        session=SessionConfig(max_turns=16),
        tools=ToolsConfig(task_steps_manager_enabled=False),
        credentials=CredentialsConfig(codex_access_token=token),
        logging=LoggingConfig(level="WARNING"),
        system_prompt=Path(__file__).with_name("prompt.md").read_text(),
        env={},
    )
    result = Chack(config).run(
        session_id=f"pr-quality-review:{os.environ['GITHUB_RUN_ID']}:{os.environ['GITHUB_RUN_ATTEMPT']}",
        tools_override=[base_inspector(saved["stamp"]["base"])],
        max_tools_used_override=20,
        text=review_prompt(saved["evidence"]),
        require_task_steps_manager_init_first=False,
    )
    if result.error:
        raise RuntimeError("The reviewer failed before returning a decision")
    return validate_decision(json.loads(result.output))


def check_state(row):
    return (row.get("conclusion") or row.get("status") or row.get("state") or "UNKNOWN").upper()


def validation_check():
    return os.environ.get("REVIEW_VALIDATION_CHECK", "PR validation")


def validation_pending(status):
    return not any(
        row.get("name") == validation_check() and row.get("status") == "COMPLETED"
        for row in status["statusCheckRollup"]
    )


def check_gate(status):
    checks = status["statusCheckRollup"]
    if not any(row.get("name") == validation_check() and check_state(row) == "SUCCESS" for row in checks):
        return f"The {validation_check()} check has not passed on the reviewed head."
    if any(check_state(row) not in {"SUCCESS", "NEUTRAL", "SKIPPED"} for row in checks):
        return "Other GitHub checks are pending or did not pass."
    return ""


def merge_ready(status):
    state = status["mergeStateStatus"]
    # GitHub can mark the PR unstable while this workflow's publish job is
    # running. Required checks are still enforced by GitHub at merge time.
    return state == "CLEAN" or (state == "UNSTABLE" and status.get("reviewerChecks", False))


def summary(message):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        # Keep reviewer output as literal text in the run summary.
        file.write("\n    " + message.replace("\n", "\n    ") + "\n")


def comment(repo, number, action, reason, token=None):
    explanation = f"Automated PR review ({action}): {reason}".replace("@", "@\u200b")
    gh("api", f"repos/{repo}/issues/{number}/comments", "-f", f"body={explanation}", token=token)


def publish(repo, number, entry, apply):
    decision = validate_decision(entry["decision"])
    action, reason = decision["action"], decision["reason"]
    summary(f"PR #{number}: {action}. {reason}")
    if not apply:
        return

    deadline = time.monotonic() + WAIT_FOR_CHECKS
    while True:
        pr, status = pr_state(repo, number)
        if (pr["state"] != "open" or pr["updated_at"] != entry["updated"]
                or stamp(pr, status) != entry["stamp"]):
            summary("No action applied: PR state, commits, or reviews changed after the review.")
            return
        if action == "hold":
            comment(repo, number, action, reason)
            return
        if entry["protected"] or pr["draft"] or pr["base"]["ref"] != pr["base"]["repo"]["default_branch"]:
            summary("No action applied: workflow or policy change, draft, or non-default target requires review.")
            return
        if action == "merge" and status["reviewDecision"] in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
            summary("No action applied: GitHub requires review or a reviewer requested changes.")
            return
        if action in {"close", "repair"}:
            break
        gate = check_gate(status)
        if not gate and merge_ready(status):
            break
        states = {check_state(row) for row in status["statusCheckRollup"]}
        waiting = (not states or bool(states & {"PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "REQUESTED"}))
        if not waiting or time.monotonic() >= deadline:
            summary(f"No merge applied: {gate or 'GitHub does not mark the PR mergeable.'}")
            return
        time.sleep(20)

    token = os.environ.get("PR_REVIEW_GITHUB_TOKEN")
    if not token:
        raise RuntimeError(f"The reviewer needs its repository GitHub App token to {action} this PR.")
    if action != "repair":
        comment(repo, number, action, reason, token=token)
    latest, latest_status = pr_state(repo, number)
    if latest["state"] != "open" or stamp(latest, latest_status) != entry["stamp"]:
        summary("PR changed before the final action. The review comment was retained.")
        return

    api = endpoint(repo, number)
    if action == "repair":
        if latest["changed_files"] > MAX_FILES:
            raise RuntimeError("The current PR exceeds the repair file budget.")
        try:
            commit = commit_repair(gh, repo, number, latest, decision["edits"], token)
        except ValueError as exc:
            comment(repo, number, "hold", str(exc), token=token)
            summary(f"Repair held: {exc}")
            return
        # Updating the branch is atomic, but the pull request view can lag it.
        deadline = time.monotonic() + 40
        while True:
            confirmed = gh("api", api)
            head = confirmed["head"]["sha"]
            if head == commit["oid"]:
                break
            if (confirmed["state"] != "open" or head != latest["head"]["sha"]
                    or time.monotonic() >= deadline):
                raise RuntimeError("GitHub did not confirm the repair as the current PR head.")
            time.sleep(2)
        comment(repo, number, "repair", reason, token=token)
        summary(f"GitHub confirmed repair {commit['oid']}. The new head needs its own review and checks.")
        return
    if action == "merge":
        if check_gate(latest_status) or not merge_ready(latest_status):
            summary("GitHub checks or mergeability changed before merge.")
            return
        response = gh("api", "--method", "PUT", f"{api}/merge", "-f", f"sha={latest['head']['sha']}",
                      "-f", "merge_method=squash", token=token)
        if not response.get("merged"):
            raise RuntimeError("GitHub did not confirm the requested merge")
    else:
        gh("api", "--method", "PATCH", api, "-f", "state=closed", token=token)
    confirmed = gh("api", api)
    if confirmed["state"] != "closed" or confirmed["merged"] != (action == "merge"):
        raise RuntimeError(f"GitHub did not confirm the final {action} state")
    summary(f"GitHub confirmed {action}.")


def validation_pr(repo, event):
    """Match a public validation run to the open PR at the same head SHA."""
    run = event.get("workflow_run") or {}
    if run.get("event") != "pull_request" or run.get("path") != ".github/workflows/pr-validation.yml":
        return ""
    origin = run.get("head_repository") or {}
    owner = (origin.get("owner") or {}).get("login")
    branch = run.get("head_branch")
    if not owner or not branch or not run.get("head_sha"):
        return ""
    rows = gh("api", "--method", "GET", f"repos/{repo}/pulls", "-f", "state=open", "-f", "base=main",
              "-f", f"head={owner}:{branch}", "-f", "per_page=30")
    matches = [
        row["number"] for row in rows
        if row["head"]["sha"] == run["head_sha"]
        and (row["head"]["repo"] or {}).get("id") == origin.get("id")
    ]
    return str(matches[0]) if len(matches) == 1 else ""


def action_output(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        file.write(f"{key}={value}\n")


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid repository")
    state_file = Path(os.environ["RUNNER_TEMP"]) / "pr-review-snapshot.json"
    mode = sys.argv[1]
    if mode == "review":
        saved = json.loads(state_file.read_text())
        result = {key: saved[key] for key in ("stamp", "protected", "updated")}
        result["decision"] = decide(saved)
        action_output("decision", compact(result))
        return
    number = os.environ.get("REVIEW_PR", "")
    if mode == "snapshot" and not number and os.environ.get("GITHUB_EVENT_NAME") == "workflow_run":
        number = validation_pr(repo, json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
        if not number:
            summary("No open PR matched this validation run.")
            return
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError("Invalid PR number")
    if mode == "snapshot":
        state_file.write_text(compact(snapshot(repo, number)))
        action_output("pr", number)
    elif mode == "publish":
        publish(repo, number, json.loads(os.environ["REVIEW_DECISION"]), os.environ["REVIEW_APPLY"] == "true")
    else:
        raise ValueError(f"Unknown mode: {mode}")


if __name__ == "__main__":
    main()
