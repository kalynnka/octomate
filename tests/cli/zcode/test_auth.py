"""Read-only encrypted credentials, short-lived tokens and account isolation."""

import base64
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote

import anyio
import httpx2 as httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from octomate_cli.tentacles.zcode.auth import CodingPlan, Credentials
from octomate_cli.tentacles.zcode.wire import object_adapter
from pydantic import JsonValue

SECRET = "test-credential-secret-with-32-bytes"
KEY = hashlib.sha256(SECRET.encode()).digest()


def save(path: Path, entries: dict[str, str]) -> None:
    encrypted: dict[str, str] = {}
    for name, value in entries.items():
        iv = os.urandom(12)
        ciphertext = AESGCM(KEY).encrypt(iv, value.encode(), None)
        payload = ".".join(
            base64.urlsafe_b64encode(part).decode().rstrip("=")
            for part in (iv, ciphertext[-16:], ciphertext[:-16])
        )
        encrypted[name] = f"enc:v2:env:{hashlib.sha256(KEY).hexdigest()[:24]}:{payload}"
    path.write_text(json.dumps(encrypted))


@pytest.fixture
def credential_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ZCODE_CREDENTIAL_SECRET", SECRET)
    monkeypatch.delenv("ZCODE_CREDENTIAL_SECRET_FILE", raising=False)
    path = tmp_path / "credentials.json"
    location_key = "project-key-location:v1:" + quote(
        json.dumps(
            ["https://bigmodel.cn", "bigmodel", "customer", None, 1, "non-team"],
            separators=(",", ":"),
        ),
        safe="",
    )
    save(
        path,
        {
            "oauth:active_provider": "zai_cn",
            "oauth:zai_cn:user_info": json.dumps({"user_id": "user"}),
            "oauth:linked_bigmodel": json.dumps(
                {
                    "userId": "user",
                    "customerId": "customer",
                    "accessToken": "login-secret",
                }
            ),
            location_key: json.dumps(
                {"organizationId": "org", "projectId": "project", "apiKeyId": "key"}
            ),
        },
    )
    return path


async def test_credentials_read_without_mutation_and_reject_wrong_key(
    credential_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = await anyio.Path(credential_file).read_bytes()
    entries = await Credentials(credential_file).read()
    assert entries["oauth:active_provider"] == "zai_cn"
    assert await anyio.Path(credential_file).read_bytes() == original
    monkeypatch.setenv(
        "ZCODE_CREDENTIAL_SECRET", "a-different-secret-with-at-least-32-bytes"
    )
    with pytest.raises(ValueError, match="Cannot decrypt"):
        await Credentials(credential_file).read()


async def test_token_exchange_scoped_to_unchanged_login(
    credential_file: Path, tmp_path: Path
) -> None:
    builtin = tmp_path / "builtin.json"
    builtin.write_text('{"revision":44}')
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        data: JsonValue = (
            [{"productId": "coding-plan", "status": "VALID", "inCurrentPeriod": True}]
            if request.method == "GET"
            else {
                "accessToken": "short-lived-token",
                "tokenType": "Bearer",
                "expiresAt": 9999999999,
            }
        )
        return httpx.Response(200, json={"code": 200, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        account = CodingPlan("bigmodel", Credentials(credential_file), http, builtin)
        overlay = await account.initialize()
        assert (
            overlay["basedOnZCodeBuiltinRevision"]
            == f"zcode-builtin:44:{hashlib.sha256(str(builtin).encode()).hexdigest()}"
        )
        result = await account.headers(account.provider_id)
        material = object_adapter.validate_python(result["requestAuth"])
        assert material["apiKey"] == "short-lived-token"
        assert material["accountScope"] == account.scope
        assert requests[-1].headers["Authorization"] == "Bearer login-secret"
        assert (
            requests[-1].url.path
            == "/api/biz/v1/organization/org/projects/project/api_keys/key/access_tokens"
        )
        assert object_adapter.validate_json(requests[-1].content) == {
            "clientType": "zcode",
            "clientVersion": "4.0.0",
        }
        with pytest.raises(ValueError, match="unconfigured"):
            await account.headers("account:zai-individual-coding-plan")
        with pytest.raises(ValueError, match="another login"):
            await account.headers(account.provider_id, "wrong-scope")
        entries = await account.credentials.read()
        entries["oauth:session_revision"] = "another-login"
        save(credential_file, entries)
        with pytest.raises(ValueError, match="login changed"):
            await account.headers(account.provider_id)
        assert len(requests) == 2


async def test_logout_while_token_is_issued_discards_token(
    credential_file: Path, tmp_path: Path
) -> None:
    builtin = tmp_path / "builtin.json"
    builtin.write_text('{"revision":44}')

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "productName": "Coding",
                            "status": "VALID",
                            "inCurrentPeriod": True,
                        }
                    ]
                },
            )
        save(credential_file, {"oauth:active_provider": "zai"})
        return httpx.Response(
            200,
            json={
                "data": {
                    "accessToken": "late-token",
                    "tokenType": "Bearer",
                    "expiresAt": 9999999999,
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        account = CodingPlan("bigmodel", Credentials(credential_file), http, builtin)
        await account.initialize()
        with pytest.raises(ValueError, match="login changed"):
            await account.headers(account.provider_id)


async def test_missing_user_secret_fails_without_keychain_fallback(
    credential_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZCODE_CREDENTIAL_SECRET", "")
    monkeypatch.setenv("ZCODE_CREDENTIAL_SECRET_FILE", str(tmp_path / "missing-secret"))
    with pytest.raises(ValueError, match="provision the user's config volume"):
        await Credentials(credential_file).read()
    assert not (tmp_path / "missing-secret").exists()
