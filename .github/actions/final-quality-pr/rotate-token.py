"""Rotate repository-scoped GitHub App credentials from a trusted host."""

import argparse
import base64
import datetime
import json
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PERMISSIONS = {"contents": "write", "pull_requests": "write"}
SECRET = "PR_REVIEW_GITHUB_TOKEN"


def private_file(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError(f"{path} requires a regular file with owner-only permissions.")
    return path


def config_from(path):
    config = json.loads(private_file(path).read_text())
    repos = config["repositories"]
    if (not re.fullmatch(r"[A-Za-z0-9-]+", config["owner"])
            or not re.fullmatch(r"[A-Za-z0-9.]+", config["client_id"])
            or not isinstance(config["installation_id"], int) or config["installation_id"] <= 0
            or not isinstance(repos, list) or not repos or len(repos) != len(set(repos))
            or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", repo) for repo in repos)):
        raise ValueError("Invalid reviewer installation configuration.")
    config["key"] = private_file((path.parent / config["key"]).resolve())
    return config


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def jwt(config):
    now = int(time.time())
    unsigned = encode(b'{"alg":"RS256","typ":"JWT"}') + b"." + encode(json.dumps({
        "iat": now - 60, "exp": now + 540, "iss": config["client_id"],
    }, separators=(",", ":")).encode())
    result = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(config["key"])],
                            input=unsigned, capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError("The GitHub App key could not sign the installation request.")
    return (unsigned + b"." + encode(result.stdout)).decode("ascii")


def github(path, auth, payload=None):
    request = Request("https://api.github.com" + path,
                      data=None if payload is None else json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {auth}", "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"GitHub App request failed with HTTP {exc.code}.") from None


def check_installation(config, auth):
    info = github(f"/app/installations/{config['installation_id']}", auth)
    if (info["account"]["login"].casefold() != config["owner"].casefold()
            or info["repository_selection"] != "selected" or info.get("suspended_at")):
        raise RuntimeError("Install the reviewer App on selected repositories in the configured organization.")
    actual = {key: value for key, value in info["permissions"].items() if key != "metadata"}
    if actual != PERMISSIONS:
        raise RuntimeError("The reviewer App needs only Contents and Pull requests write permissions.")


def mint(config, auth, repo):
    result = github(f"/app/installations/{config['installation_id']}/access_tokens", auth,
                    {"repositories": [repo], "permissions": PERMISSIONS})
    expected = f"{config['owner']}/{repo}".casefold()
    repositories = result.get("repositories")
    if repositories is None:
        listed = github("/installation/repositories?per_page=2", result["token"])
        if listed["total_count"] != 1:
            raise RuntimeError("The installation token can access more than one repository.")
        repositories = listed["repositories"]
    authorized = {item["full_name"].casefold() for item in repositories}
    permissions = {key: value for key, value in result["permissions"].items() if key != "metadata"}
    if authorized != {expected} or permissions != PERMISSIONS:
        raise RuntimeError("GitHub did not issue the requested repository-scoped credential.")
    expiry = datetime.datetime.fromisoformat(result["expires_at"].replace("Z", "+00:00"))
    if expiry - datetime.datetime.now(datetime.timezone.utc) < datetime.timedelta(minutes=45):
        raise RuntimeError("The installation credential expires too soon.")
    return result["token"]


def store(repo, token):
    result = subprocess.run(["gh", "secret", "set", SECRET, "-R", repo], input=token,
                            text=True, capture_output=True, timeout=40)
    if result.returncode:
        raise RuntimeError("GitHub rejected the repository secret update.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--check", action="store_true", help="Verify installation permissions without writing secrets.")
    args = parser.parse_args()
    config = config_from(args.config)
    auth = jwt(config)
    check_installation(config, auth)
    if args.check:
        repo = config["repositories"][0]
        mint(config, auth, repo)
        print(f"Verified the GitHub App and a scoped token for {config['owner']}/{repo}.")
        return
    failed = []
    for repo in config["repositories"]:
        full = f"{config['owner']}/{repo}"
        try:
            store(full, mint(config, auth, repo))
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            failed.append(full)
            print(f"{full}: {exc}", flush=True)
        else:
            print(f"{full}: installed a new repository-scoped credential.", flush=True)
    if failed:
        raise SystemExit(f"Token rotation failed for {len(failed)} repositories.")


if __name__ == "__main__":
    main()
