import datetime
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location("rotate_token", Path(__file__).resolve().parents[1] / "rotate-token.py")
rotate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rotate)


def token_response(repo):
    return {
        "token": "test-token", "repositories": [{"full_name": repo}],
        "permissions": rotate.PERMISSIONS | {"metadata": "read"},
        "expires_at": (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat(),
    }


def test_mint_explicitly_scopes_the_token_to_one_repository(monkeypatch):
    api = Mock(return_value=token_response("Org/example"))
    monkeypatch.setattr(rotate, "github", api)

    assert rotate.mint({"installation_id": 12, "owner": "Org"}, "signed", "example") == "test-token"
    api.assert_called_once_with("/app/installations/12/access_tokens", "signed",
                                {"repositories": ["example"], "permissions": rotate.PERMISSIONS})


def test_mint_rejects_a_token_for_the_wrong_repo(monkeypatch):
    monkeypatch.setattr(rotate, "github", Mock(return_value=token_response("Org/unrelated")))

    with pytest.raises(RuntimeError, match="repository-scoped"):
        rotate.mint({"installation_id": 12, "owner": "Org"}, "signed", "example")


def test_store_delivers_the_credential_over_stdin(monkeypatch):
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(rotate.subprocess, "run", run)

    rotate.store("Org/example", "test-token")

    assert run.call_args.args[0] == ["gh", "secret", "set", "PR_REVIEW_GITHUB_TOKEN", "-R", "Org/example"]
    assert run.call_args.kwargs["input"] == "test-token"
