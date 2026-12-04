"""Translate bounded text edits into a GitHub commit on the exact PR head."""

import base64

MAX_EDITS = 4
MAX_EDIT_BYTES = 24_000
MAX_FILE_BYTES = 64_000

COMMIT = """
mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}
"""


def repair_marker(number):
    return f"Final quality review repair for PR #{number}"


def editable_path(path):
    parts = path.split("/")
    return (
        0 < len(path) <= 400
        and all(part not in {"", ".", ".."} and not part.startswith(".") for part in parts)
        and all(c.isprintable() and c not in {"\\", ":"} for c in path)
        and parts[-1] not in {"AGENTS.md", "CODEOWNERS"}
    )


def collect_edits(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_EDITS:
        raise ValueError("A repair requires one to four text edits.")
    for edit in raw:
        if (not isinstance(edit, dict) or edit.keys() != {"path", "before", "after"}
                or not all(isinstance(value, str) for value in edit.values())
                or not editable_path(edit["path"]) or edit["before"] == edit["after"]):
            raise ValueError("Invalid repair edit.")
    if sum(len(value.encode()) for edit in raw for value in edit.values()) > MAX_EDIT_BYTES:
        raise ValueError("Repair exceeds the edit budget.")
    if len({edit["path"] for edit in raw}) != len(raw):
        raise ValueError("Use one replacement per file.")
    return raw


def tree_entry(gh, endpoint, tree, path, cache):
    parts = path.split("/")
    for index, part in enumerate(parts):
        if tree not in cache:
            data = gh("api", f"{endpoint}/git/trees/{tree}")
            if data["truncated"]:
                raise ValueError("The PR tree is incomplete.")
            cache[tree] = {node["path"]: node for node in data["tree"]}
        entry = cache[tree].get(part)
        if index == len(parts) - 1 or entry is None:
            return entry
        if entry["type"] != "tree":
            raise ValueError("The repair path traverses a non-directory.")
        tree = entry["sha"]
    raise ValueError("Invalid repair path.")


def replacement(gh, endpoint, tree, cache, edit, changed):
    path = edit["path"]
    entry = tree_entry(gh, endpoint, tree, path, cache)
    before, after = edit["before"], edit["after"]
    if entry is None:
        if before or not path.startswith("tests/"):
            raise ValueError("New repair files belong under tests/.")
        result = after
    else:
        if path not in changed or entry["mode"] != "100644" or not before:
            raise ValueError("Repairs may edit only regular files in the PR diff.")
        blob = gh("api", f"{endpoint}/git/blobs/{entry['sha']}")
        if blob["size"] > MAX_FILE_BYTES or blob["encoding"] != "base64":
            raise ValueError("The repair file exceeds the text-file budget.")
        source = base64.b64decode(blob["content"]).decode("utf-8")
        if "\0" in source or source.count(before) != 1:
            raise ValueError("The expected text must match exactly once.")
        result = source.replace(before, after, 1)
    if "\0" in result or len(result.encode()) > MAX_FILE_BYTES:
        raise ValueError("The updated file exceeds the text-file budget.")
    return {"path": path, "contents": base64.b64encode(result.encode()).decode("ascii")}


def commit_repair(gh, repo, number, pr, edits, token):
    endpoint = f"repos/{repo}"
    head = pr["head"]["sha"]
    branch = pr["head"]["ref"]
    head_repo = pr["head"]["repo"]
    if not head_repo or head_repo["full_name"] != repo or branch == pr["base"]["ref"]:
        raise ValueError("The reviewer can repair a PR branch in this repository.")
    commit = gh("api", f"{endpoint}/git/commits/{head}")
    if commit["message"].splitlines()[:1] == [repair_marker(number)]:
        raise ValueError("The reviewer has already attempted one repair.")
    changed = gh("api", f"{endpoint}/pulls/{number}/files?per_page={pr['changed_files']}")
    if len(changed) != pr["changed_files"]:
        raise ValueError("The PR file list changed before repair.")
    paths = {item["filename"] for item in changed if item["status"] != "removed"}
    cache = {}
    files = [replacement(gh, endpoint, commit["tree"]["sha"], cache, edit, paths) for edit in edits]
    payload = {"query": COMMIT, "variables": {"input": {
        "branch": {"repositoryNameWithOwner": repo, "branchName": branch},
        "expectedHeadOid": head,
        "message": {"headline": repair_marker(number)},
        "fileChanges": {"additions": files},
    }}}
    return gh("api", "graphql", token=token, payload=payload)["data"]["createCommitOnBranch"]["commit"]
