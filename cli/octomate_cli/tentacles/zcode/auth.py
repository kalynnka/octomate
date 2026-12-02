"""Read ZCode's login and issue short-lived individual Coding Plan tokens.

The credential envelope and token exchange follow ZCode 4.0's credential-security
and project-access-token-client contracts. The shared login store is read-only.
"""

import asyncio
import base64
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import anyio
import httpx2 as httpx
from anyio import to_thread
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    SecretStr,
    TypeAdapter,
    ValidationError,
)

from octomate_cli.tentacles.zcode.wire import WireModel

credentials_adapter = TypeAdapter(dict[str, str])


class Account(WireModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    user_id: str
    customer_id: str | None = None
    access_token: SecretStr


class Profile(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    user_id: str


class Builtin(BaseModel):
    revision: int


class Location(WireModel):
    organization_id: str
    project_id: str
    api_key_id: str


class Token(WireModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    access_token: SecretStr
    token_type: Literal["Bearer"]
    expires_at: float
    enable: bool = True


class Envelope(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    code: int | str | None = None
    success: bool | None = None
    data: JsonValue = None


class Subscription(WireModel):
    product_id: str = ""
    product_name: str = ""
    status: str = ""
    in_current_period: bool = False


subscriptions_adapter = TypeAdapter(list[Subscription])


@dataclass
class Credentials:
    path: Path
    key: bytes | None = field(default=None, repr=False)

    async def read(self) -> dict[str, str]:
        try:
            raw = credentials_adapter.validate_json(
                await anyio.Path(self.path).read_bytes()
            )
        except OSError:
            raise ValueError(
                "Cannot read ZCode credentials; sign in and check the configured credential file"
            ) from None
        if not raw:
            raise ValueError(
                "ZCode has no saved login; sign in before starting the adapter"
            )
        if self.key is None:
            self.key = await self.load_key()
        try:
            return {name: self.decrypt(value) for name, value in raw.items()}
        except (InvalidTag, ValueError):
            raise ValueError(
                "Cannot decrypt ZCode credentials with the configured key"
            ) from None

    async def load_key(self) -> bytes:
        secret = os.environ.get("ZCODE_CREDENTIAL_SECRET")
        secret_file = os.environ.get("ZCODE_CREDENTIAL_SECRET_FILE")
        if secret and secret_file:
            raise ValueError("Configure only one ZCode credential secret source")
        if secret_file:
            try:
                secret = await anyio.Path(secret_file).read_text()
            except OSError:
                raise ValueError(
                    "Cannot read ZCode credential secret; provision the user's config volume"
                ) from None
        if secret is not None:
            if not 32 <= len(secret.encode()) <= 4096:
                raise ValueError("ZCode credential secret must contain 32-4096 bytes")
            return hashlib.sha256(secret.encode()).digest()
        if sys.platform != "darwin":
            raise ValueError("This environment requires ZCODE_CREDENTIAL_SECRET_FILE")
        credential_path = await to_thread.run_sync(os.path.abspath, self.path)
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            "ZCode Credential Encryption",
            "-a",
            hashlib.sha256(credential_path.encode()).hexdigest(),
            "-w",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(120):
                output, _ = await process.communicate()
        except TimeoutError:
            raise ValueError(
                "macOS Keychain access timed out; allow the ZCode credential request and retry"
            ) from None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise ValueError(
                "The macOS Keychain could not provide the ZCode credential key"
            )
        return base64.urlsafe_b64decode(output.strip() + b"=")

    def decrypt(self, value: str) -> str:
        if self.key is None:
            raise ValueError("Load the ZCode credential key first")
        prefix, version, source, fingerprint, payload = value.split(":", 4)
        if (prefix, version) != ("enc", "v2") or source not in {"os", "env"}:
            raise ValueError("Unsupported ZCode credential format")
        if hashlib.sha256(self.key).hexdigest()[:24] != fingerprint:
            raise ValueError("ZCode credential key does not match")
        iv, tag, data = [
            base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
            for part in payload.split(".")
        ]
        return AESGCM(self.key).decrypt(iv, data + tag, None).decode()


@dataclass
class CodingPlan:
    family: Literal["bigmodel", "zai"]
    credentials: Credentials
    http: httpx.AsyncClient
    builtin_config: Path
    account: Account | None = field(default=None, repr=False)
    login: SecretStr | None = field(default=None, repr=False)
    location: Location | None = None
    login_state: dict[str, str] = field(default_factory=dict, repr=False)
    scope: str = ""

    @property
    def provider_id(self) -> str:
        return f"account:{self.family}-individual-coding-plan"

    @property
    def origin(self) -> str:
        return (
            "https://bigmodel.cn" if self.family == "bigmodel" else "https://api.z.ai"
        )

    async def request(
        self,
        method: str,
        path: str,
        authorization: str,
        body: dict[str, JsonValue] | None = None,
    ) -> JsonValue:
        try:
            response = await self.http.request(
                method,
                self.origin + path,
                headers={"Authorization": authorization},
                json=body,
            )
            response.raise_for_status()
            envelope = Envelope.model_validate_json(response.content)
        except httpx.HTTPStatusError as error:
            raise ValueError(
                f"ZCode account request failed with HTTP {error.response.status_code}"
            ) from None
        except (httpx.HTTPError, ValidationError) as error:
            raise ValueError(
                f"ZCode account request failed ({type(error).__name__}); check the login and network"
            ) from None
        if envelope.success is False or envelope.code not in {None, 0, 200, "0", "200"}:
            raise ValueError("ZCode account service rejected the request")
        return envelope.data

    async def initialize(self) -> dict[str, JsonValue]:
        saved = await self.credentials.read()
        active = saved.get("oauth:active_provider")
        if active not in {"zai", "zai_cn"}:
            raise ValueError("Sign in with a ZCode account before using Coding Plan")
        profile = Profile.model_validate_json(
            saved.get(f"oauth:{active}:user_info", "{}")
        )
        if self.family == "bigmodel":
            linked = saved.get("oauth:linked_bigmodel")
            if linked is None:
                raise ValueError("ZCode has no linked BigModel account")
            self.account = Account.model_validate_json(linked)
            if self.account.user_id != profile.user_id:
                raise ValueError(
                    "The linked BigModel account belongs to another ZCode login"
                )
        else:
            oauth = saved.get("oauth:zai:access_token")
            if active != "zai" or not oauth:
                raise ValueError("ZCode has no Z.AI login")
            self.account = Account(
                user_id=profile.user_id, access_token=SecretStr(oauth)
            )
        self.login = self.account.access_token
        self.login_state = {
            key: value
            for key, value in saved.items()
            if key.startswith("oauth:") or key == "zcodejwttoken"
        }
        self.scope = hashlib.sha256(
            json.dumps(
                [self.provider_id, self.login_state],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        subscriptions = subscriptions_adapter.validate_python(
            await self.request(
                "GET", "/api/biz/subscription/list", self.login.get_secret_value()
            )
        )
        entitled = any(
            s.status == "VALID"
            and s.in_current_period
            and "coding" in (s.product_id + s.product_name).lower()
            for s in subscriptions
        )
        if not entitled:
            raise ValueError(
                "The selected ZCode account has no active individual Coding Plan"
            )
        location_key = quote(
            json.dumps(
                [
                    self.origin,
                    self.family,
                    self.account.customer_id or self.account.user_id,
                    None,
                    1,
                    "non-team",
                ],
                separators=(",", ":"),
            ),
            safe="",
        )
        location = saved.get("project-key-location:v1:" + location_key)
        if location is None:
            raise ValueError(
                "Run one ZCode desktop Coding Plan task to provision its project token location"
            )
        self.location = Location.model_validate_json(location)
        builtin = Builtin.model_validate_json(
            await anyio.Path(self.builtin_config).read_bytes()
        )
        builtin_path = await to_thread.run_sync(os.path.abspath, self.builtin_config)
        return {
            "revision": "octomate-individual-plan",
            "basedOnZCodeBuiltinRevision": f"zcode-builtin:{builtin.revision}:{hashlib.sha256(builtin_path.encode()).hexdigest()}",
            "providers": {
                self.provider_id: {
                    "access": {"type": "zhipu-account", "entitled": True}
                }
            },
            "states": {
                self.provider_id: {
                    "availability": "available",
                    "entitled": True,
                    "current": True,
                }
            },
        }

    async def headers(
        self,
        provider_id: str,
        expected_scope: str | None = None,
        rejected_token: str | None = None,
    ) -> dict[str, JsonValue]:
        if (
            provider_id != self.provider_id
            or self.login is None
            or self.location is None
        ):
            raise ValueError("ZCode requested credentials for an unconfigured account")
        if (expected_scope is not None and expected_scope != self.scope) or (
            rejected_token and expected_scope is None
        ):
            raise ValueError("ZCode request belongs to another login")
        await self.check_login()
        location = self.location
        path = f"/api/biz/v1/organization/{quote(location.organization_id, safe='')}/projects/{quote(location.project_id, safe='')}/api_keys/{quote(location.api_key_id, safe='')}/access_tokens"
        token = Token.model_validate(
            await self.request(
                "POST",
                path,
                f"Bearer {self.login.get_secret_value()}",
                {"clientType": "zcode", "clientVersion": "4.0.0"},
            )
        )
        await self.check_login()
        if not token.enable:
            raise ValueError("ZCode project tokens are disabled for this account")
        return {
            "headersApplied": True,
            "requestAuth": {
                "apiKey": token.access_token.get_secret_value(),
                "apiKeyId": location.api_key_id,
                "accountScope": self.scope,
            },
        }

    async def check_login(self) -> None:
        current = await self.credentials.read()
        login = {
            key: value
            for key, value in current.items()
            if key.startswith("oauth:") or key == "zcodejwttoken"
        }
        if login != self.login_state:
            raise ValueError("ZCode login changed; restart the adapter")
