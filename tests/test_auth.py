"""The GitHub login check lets only the listed accounts in. Run: .venv/bin/python tests/test_auth.py"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.update(AUTH_DISABLED="1", DATA_DIR=tempfile.mkdtemp(prefix="netatmo-mcp-auth-"))
os.environ.pop("PUBLIC_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from fastmcp.server.auth.auth import AccessToken  # noqa: E402
from fastmcp.server.auth.providers.github import GitHubTokenVerifier  # noqa: E402


async def fake_github(self, token):
    """Stands in for GitHub's answer: the token's text is the account it belongs to."""
    if token == "bad":
        return None
    return AccessToken(token=token, client_id="1", scopes=["read:user"], claims={"login": token})


GitHubTokenVerifier.verify_token = fake_github


async def main():
    v = server.owner_only_verifier({"owner"})
    assert (await v.verify_token("owner")) is not None, "the owner must get in"
    assert (await v.verify_token("Owner")) is not None, "GitHub logins are not case-sensitive"
    assert (await v.verify_token("stranger")) is None, "another GitHub account must be refused"
    assert (await v.verify_token("bad")) is None, "a token GitHub rejects must be refused"
    for bad in ({"PUBLIC_URL": "https://x.example"},):
        os.environ.update(bad)
        try:
            server.build_auth()
            raise AssertionError("AUTH_DISABLED with a public URL must refuse to start")
        except SystemExit:
            pass
        os.environ.pop("PUBLIC_URL")
    print("all 5 auth checks passed")


asyncio.run(main())
