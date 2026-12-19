"""Native MCP clients for allowlisted stdio and Streamable HTTP servers."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import secrets
import selectors
import subprocess
import threading
import time
from base64 import urlsafe_b64encode
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from .contracts import ToolDefinition
from .runtime import bounded_text, sanitized_subprocess_env

MCP_CONFIG_FILE = ".mcp.json"
MCP_TOOL_PREFIX = "mcp__"
MCP_RESOURCE_PREFIX = "mcp_resource__"
MCP_PROMPT_PREFIX = "mcp_prompt__"
MCP_PROTOCOL_VERSION = "2026-07-28"
_SAFE_SERVER_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def _b64url(payload: bytes) -> str:
    return urlsafe_b64encode(payload).decode("ascii").rstrip("=")


class McpError(RuntimeError):
    """User-visible MCP client failure."""


class NativeMcpOAuthConfig(BaseModel):
    """Operator-owned MCP authorization-code metadata.

    looplane can create and persist its own grant, or consume an operator-supplied
    access token from the configured environment variable.
    """

    grant_type: str = Field(default="authorization_code", alias="grantType")
    issuer: str | None = Field(default=None, min_length=1)
    authorization_endpoint: str = Field(min_length=1, alias="authorizationEndpoint")
    token_endpoint: str = Field(min_length=1, alias="tokenEndpoint")
    client_id: str = Field(min_length=1, max_length=256, alias="clientId")
    redirect_uri: str = Field(min_length=1, alias="redirectUri")
    scopes: tuple[str, ...] = Field(default=(), max_length=64)
    access_token_env_var: str = Field(min_length=1, alias="accessTokenEnvVar")

    @field_validator("grant_type")
    @classmethod
    def validate_grant_type(cls, value: str) -> str:
        if value != "authorization_code":
            raise ValueError("MCP OAuth grantType must be authorization_code")
        return value

    @field_validator("issuer", "authorization_endpoint", "token_endpoint")
    @classmethod
    def validate_https_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        parsed = urlparse(normalized)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("MCP OAuth URLs must be absolute HTTPS URLs")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("MCP OAuth URLs must not contain credentials, query, or fragment")
        return normalized.rstrip("/")

    @field_validator("redirect_uri")
    @classmethod
    def validate_redirect_uri(cls, value: str) -> str:
        normalized = value.strip()
        parsed = urlparse(normalized)
        if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
            return normalized
        if parsed.scheme == "https" and parsed.netloc and not (parsed.query or parsed.fragment):
            return normalized.rstrip("/")
        raise ValueError("MCP OAuth redirectUri must be HTTPS or HTTP loopback")

    @field_validator("access_token_env_var")
    @classmethod
    def validate_access_token_env_var(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError(
                "MCP OAuth accessTokenEnvVar must be a valid environment variable name"
            )
        return value

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for scope in value:
            scope = scope.strip()
            if not scope or any(char.isspace() for char in scope) or "\x00" in scope:
                raise ValueError("MCP OAuth scopes must be non-blank tokens")
            normalized.append(scope)
        return tuple(dict.fromkeys(normalized))


@dataclass(frozen=True)
class McpAuthorization:
    url: str
    verifier: str
    state: str
    redirect_uri: str


class McpOAuthCredential(BaseModel):
    """Stored credential for one looplane-owned MCP OAuth grant."""

    access_token: str = Field(min_length=1, alias="accessToken")
    refresh_token: str | None = Field(default=None, alias="refreshToken")
    expires_at: float | None = Field(default=None, alias="expiresAt")
    token_type: str = Field(default="Bearer", alias="tokenType")

    @field_validator("access_token", "refresh_token", "token_type")
    @classmethod
    def text_is_safe(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("MCP OAuth credential values must be non-blank and NUL-free")
        return value


def mcp_oauth_credential_path(server_name: str) -> Path:
    NativeMcpServerConfig(name=server_name, url="https://example.invalid/mcp")
    state_root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_root / "looplane" / "auth" / f"mcp-{server_name}.json"


class McpOAuthCredentialStore:
    """Single-server MCP OAuth credential store with symlink rejection and 0600 writes."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()

    def load(self) -> McpOAuthCredential | None:
        import stat

        try:
            metadata = self.path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise PermissionError("MCP OAuth credential path must be a regular file")
        if metadata.st_mode & 0o077:
            raise PermissionError("MCP OAuth credential file permissions must be 0600")
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("MCP OAuth credential file could not be read") from exc
        return McpOAuthCredential.model_validate(value)

    def save(self, credential: McpOAuthCredential) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        temporary = self.path.with_name(f".{self.path.name}.{secrets.token_hex(8)}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            payload = credential.model_dump_json(by_alias=True, exclude_none=True).encode()
            with os.fdopen(descriptor, "wb", closefd=True) as stream:
                descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()

    def clear(self) -> bool:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        return True


class McpOAuthClient:
    """PKCE authorization-code helper for one MCP HTTP server config."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._owns_client = client is None
        self._http = client or httpx.Client(timeout=30.0, follow_redirects=False)

    def begin_login(self, config: NativeMcpOAuthConfig) -> McpAuthorization:
        verifier = secrets.token_urlsafe(64)
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        state = secrets.token_urlsafe(24)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": config.client_id,
                "redirect_uri": config.redirect_uri,
                "scope": " ".join(config.scopes),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
            }
        )
        return McpAuthorization(
            url=f"{config.authorization_endpoint}?{query}",
            verifier=verifier,
            state=state,
            redirect_uri=config.redirect_uri,
        )

    def exchange_code(
        self,
        config: NativeMcpOAuthConfig,
        *,
        code: str,
        verifier: str,
    ) -> McpOAuthCredential:
        response = self._http.post(
            config.token_endpoint,
            data={
                "grant_type": "authorization_code",
                "client_id": config.client_id,
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": config.redirect_uri,
            },
        )
        if response.status_code >= 400:
            raise McpError(f"MCP OAuth token exchange failed ({response.status_code})")
        try:
            payload = response.json()
        except ValueError as exc:
            raise McpError("MCP OAuth token exchange returned invalid JSON") from exc
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise McpError("MCP OAuth token exchange did not return an access token")
        refresh_token = payload.get("refresh_token")
        expires_at: float | None = None
        expires_in = payload.get("expires_in")
        if isinstance(expires_in, int | float) and expires_in > 0:
            expires_at = time.time() + float(expires_in)
        token_type = payload.get("token_type")
        return McpOAuthCredential(
            accessToken=access_token,
            refreshToken=refresh_token if isinstance(refresh_token, str) else None,
            expiresAt=expires_at,
            tokenType=token_type if isinstance(token_type, str) else "Bearer",
        )

    def close(self) -> None:
        if self._owns_client:
            self._http.close()


def parse_mcp_oauth_callback(url: str, *, expected_state: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    if query.get("state") != [expected_state]:
        raise ValueError("MCP OAuth callback state did not match")
    codes = query.get("code")
    if not codes or not codes[0]:
        raise ValueError("MCP OAuth callback did not contain an authorization code")
    return codes[0]


class NativeMcpServerConfig(BaseModel):
    """One allowlisted MCP server from project config."""

    name: str = Field(min_length=1)
    command: str | None = Field(default=None, min_length=1)
    url: str | None = Field(default=None, min_length=1)
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    bearer_token_env_var: str | None = Field(default=None, alias="bearerTokenEnvVar")
    oauth: NativeMcpOAuthConfig | None = None
    enabled: bool = True
    # "auto" speaks Streamable HTTP and falls back to the legacy SSE transport
    # only when the server explicitly rejects it; "sse" forces the legacy one.
    transport: Literal["auto", "http", "sse"] = "auto"
    startup_timeout_sec: float = Field(default=10.0, gt=0, le=600, alias="startupTimeoutSec")
    tool_timeout_sec: float = Field(default=30.0, gt=0, le=3600, alias="toolTimeoutSec")
    include_tools: tuple[str, ...] = Field(default=(), alias="includeTools")
    exclude_tools: tuple[str, ...] = Field(default=(), alias="excludeTools")
    # A required server that fails to start fails the run instead of being skipped.
    required: bool = False

    @model_validator(mode="before")
    @classmethod
    def accept_claude_transport_type(cls, data: Any) -> Any:
        """Map Claude-style ``"type": "sse"|"http"`` onto ``transport``."""

        if isinstance(data, Mapping) and "transport" not in data:
            kind = data.get("type")
            if kind in {"sse", "http"}:
                return {**data, "transport": kind}
        return data

    def tool_enabled(self, remote_tool: str) -> bool:
        """Apply ``includeTools``/``excludeTools`` (shell-style globs; exclude wins)."""

        if any(fnmatch.fnmatchcase(remote_tool, pattern) for pattern in self.exclude_tools):
            return False
        if not self.include_tools:
            return True
        return any(fnmatch.fnmatchcase(remote_tool, pattern) for pattern in self.include_tools)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        if not _SAFE_SERVER_NAME.fullmatch(value):
            raise ValueError("MCP server names may contain only letters, digits, _ and -")
        return value

    @field_validator("command")
    @classmethod
    def validate_command(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("MCP command must be non-empty and NUL-free")
        return value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        parsed = urlparse(value)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise ValueError("MCP url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("MCP url must not contain credentials, query, or fragment")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("MCP HTTP url is only allowed for loopback hosts")
        return value

    @field_validator("args")
    @classmethod
    def validate_args(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not isinstance(arg, str) or "\x00" in arg for arg in value):
            raise ValueError("MCP args must be strings without NUL")
        return value

    @field_validator("env")
    @classmethod
    def validate_env(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not key or "\x00" in key or "\x00" in item:
                raise ValueError("MCP env keys and values must be NUL-free")
        return value

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if (
                not key
                or "\x00" in key
                or "\x00" in item
                or "\r" in key
                or "\n" in key
                or "\r" in item
                or "\n" in item
            ):
                raise ValueError("MCP HTTP headers must be non-empty and line-safe")
        return value

    @field_validator("bearer_token_env_var")
    @classmethod
    def validate_bearer_token_env_var(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError("MCP bearerTokenEnvVar must be a valid environment variable name")
        return value

    @model_validator(mode="after")
    def require_one_transport(self) -> NativeMcpServerConfig:
        if (self.command is None) == (self.url is None):
            raise ValueError("MCP server config requires exactly one of command or url")
        if self.command is None and self.args:
            raise ValueError("MCP HTTP server config cannot set args")
        if self.url is not None and self.env:
            raise ValueError("MCP HTTP server config cannot set process env")
        if self.oauth is not None and self.url is None:
            raise ValueError("MCP OAuth authorization-code config requires HTTP transport")
        if self.oauth is not None and self.bearer_token_env_var is not None:
            raise ValueError("MCP config cannot set both oauth and bearerTokenEnvVar")
        if self.url is None and self.transport != "auto":
            raise ValueError("MCP transport applies only to url servers")
        return self


_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env_references(
    values: Mapping[str, str], *, server: str, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Expand ``${VAR}`` / ``${VAR:-default}`` in env or header values.

    Only these two maps are expanded (never command, args, or url), and only
    for servers the operator allowlisted. An unset variable without a default
    raises instead of silently sending an empty secret.
    """

    source = os.environ if environ is None else environ

    def substitute(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = source.get(name)
        if value:
            return value
        if default is not None:
            return default
        raise McpError(f"MCP server {server!r}: environment variable {name!r} is not set")

    return {key: _ENV_REFERENCE.sub(substitute, item) for key, item in values.items()}


def allowlist_from_env(value: str | None = None) -> frozenset[str]:
    """Parse the native MCP server allowlist from ``LOOPLANE_MCP_ALLOWLIST``."""

    raw = os.environ.get("LOOPLANE_MCP_ALLOWLIST", "") if value is None else value
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def persisted_mcp_allowlist() -> frozenset[str]:
    """Allowlist persisted in the CLI config; empty when unreadable (fail closed)."""

    try:
        from looplane.cli_config import load_cli_config

        return frozenset(load_cli_config().mcp_allowlist)
    except Exception:  # noqa: BLE001 - a broken config must not widen the allowlist
        return frozenset()


def effective_mcp_allowlist(explicit: Iterable[str] | None = None) -> frozenset[str]:
    """The allowlist governing which configured servers may spawn.

    An explicit allowlist (tests, ``auth login-mcp``) is taken verbatim. Otherwise
    the persisted operator approvals (CLI config) union the
    ``LOOPLANE_MCP_ALLOWLIST`` env var, so an approval made once — via
    ``looplane mcp add`` or the TUI ``/mcp`` toggle — survives new shells.
    """

    if explicit is not None:
        return frozenset(explicit)
    return allowlist_from_env() | persisted_mcp_allowlist()


def mcp_user_config_path() -> Path:
    """User-scope MCP config file (same config root as the CLI config)."""

    config_root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return config_root / "looplane" / "mcp.json"


@dataclass(frozen=True)
class McpServerEntry:
    """One configured MCP server and where it was defined."""

    config: NativeMcpServerConfig
    scope: str  # "project" (.mcp.json) or "user" (user mcp.json)


def _read_mcp_servers(path: Path) -> dict[str, NativeMcpServerConfig]:
    """Parse every server in one config file, including disabled entries."""

    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise McpError(f"could not read {path.name}: {exc}") from exc
    servers = payload.get("mcpServers") if isinstance(payload, Mapping) else None
    if not isinstance(servers, Mapping):
        raise McpError(f"{path.name} must contain an object mcpServers field")
    configs: dict[str, NativeMcpServerConfig] = {}
    for name, server_payload in servers.items():
        if not isinstance(server_payload, Mapping):
            raise McpError(f"MCP server {name!r} must be an object")
        configs[str(name)] = NativeMcpServerConfig(name=str(name), **dict(server_payload))
    return configs


def load_all_mcp_server_configs(repository: Path) -> tuple[McpServerEntry, ...]:
    """Every configured MCP server, user scope first, project scope winning ties.

    No allowlist filtering: callers that only list/toggle use this directly, while
    the runtime loader filters through :func:`load_native_mcp_server_configs`.
    """

    merged: dict[str, McpServerEntry] = {}
    for scope, path in (
        ("user", mcp_user_config_path()),
        ("project", repository / MCP_CONFIG_FILE),
    ):
        for name, config in _read_mcp_servers(path).items():
            merged[name] = McpServerEntry(config=config, scope=scope)
    return tuple(merged[name] for name in sorted(merged))


def load_native_mcp_server_configs(
    repository: Path,
    *,
    allowlist: Iterable[str] | None = None,
) -> tuple[NativeMcpServerConfig, ...]:
    """Load allowlisted, enabled MCP server configs (project overrides user).

    The default allowlist comes from the persisted operator approvals unioned
    with ``LOOPLANE_MCP_ALLOWLIST``; with neither set it is empty, so project
    config never spawns a process unless the operator explicitly opts in.
    """

    allowed = effective_mcp_allowlist(allowlist)
    if not allowed:
        return ()
    return tuple(
        entry.config
        for entry in load_all_mcp_server_configs(repository)
        if entry.config.name in allowed and entry.config.enabled
    )


def _read_mcp_payload(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise McpError(f"could not read {path.name}: {exc}") from exc
    if not isinstance(payload, dict):
        raise McpError(f"{path.name} must contain a JSON object")
    servers = payload.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise McpError(f"{path.name} must contain an object mcpServers field")
    return payload


def _write_mcp_payload(path: Path, payload: Mapping[str, Any], *, private: bool) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        data = (json.dumps(dict(payload), indent=2) + "\n").encode()
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600 if private else 0o644)
        os.replace(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def upsert_mcp_server(
    path: Path, name: str, server_payload: Mapping[str, Any], *, private: bool = False
) -> None:
    """Validate and insert/replace one ``mcpServers`` entry, preserving other keys.

    A malformed existing file raises :class:`McpError` instead of being clobbered.
    """

    NativeMcpServerConfig(name=name, **dict(server_payload))  # validate before writing
    payload = _read_mcp_payload(path)
    servers = dict(payload.get("mcpServers") or {})
    servers[name] = dict(server_payload)
    payload["mcpServers"] = servers
    _write_mcp_payload(path, payload, private=private)


def remove_mcp_server(path: Path, name: str) -> bool:
    """Remove one ``mcpServers`` entry; deletes the file when nothing else remains."""

    if not path.is_file():
        return False
    payload = _read_mcp_payload(path)
    servers = dict(payload.get("mcpServers") or {})
    if name not in servers:
        return False
    del servers[name]
    if servers:
        payload["mcpServers"] = servers
        _write_mcp_payload(path, payload, private=path == mcp_user_config_path())
    elif set(payload) <= {"mcpServers"}:
        path.unlink()
    else:
        payload["mcpServers"] = {}
        _write_mcp_payload(path, payload, private=path == mcp_user_config_path())
    return True


def native_mcp_tool_name(server_name: str, tool_name: str) -> str:
    return f"{MCP_TOOL_PREFIX}{server_name}__{tool_name}"


def split_native_mcp_tool_name(tool_name: str) -> tuple[str, str] | None:
    if not tool_name.startswith(MCP_TOOL_PREFIX):
        return None
    rest = tool_name[len(MCP_TOOL_PREFIX) :]
    server_name, separator, remote_tool = rest.partition("__")
    if not separator or not server_name or not remote_tool:
        return None
    return server_name, remote_tool


def mcp_tool_trust_metadata(tool: Mapping[str, Any]) -> tuple[bool, bool]:
    """Translate MCP tool annotations into looplane's conservative trust flags."""

    annotations = tool.get("annotations")
    if not isinstance(annotations, Mapping):
        return False, False
    read_only = (
        annotations.get("readOnlyHint") is True and annotations.get("destructiveHint") is not True
    )
    if not read_only:
        return False, False
    return True, True


def discover_http_auth_metadata(
    url: str,
    *,
    client: httpx.Client | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any] | None:
    """Discover MCP protected-resource metadata from a Streamable HTTP endpoint.

    Discovery is deliberately read-only.  A 401 ``WWW-Authenticate`` challenge
    may point at OAuth protected-resource metadata; this helper returns the
    bounded JSON object for callers that want to prepare an authorization-code
    config explicitly.
    """

    owned_client = client is None
    client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=False)
    try:
        response = client.get(
            url,
            headers={"accept": "application/json", "mcp-protocol-version": MCP_PROTOCOL_VERSION},
            timeout=timeout_seconds,
        )
        challenge = response.headers.get("www-authenticate", "")
        metadata_url = _www_authenticate_parameter(challenge, "resource_metadata")
        if metadata_url is None:
            metadata_url = _well_known_oauth_resource_url(url)
        metadata_response = client.get(metadata_url, timeout=timeout_seconds)
        if metadata_response.status_code != 200:
            return None
        payload = metadata_response.json()
        return dict(payload) if isinstance(payload, Mapping) else None
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if owned_client:
            client.close()


def _www_authenticate_parameter(challenge: str, name: str) -> str | None:
    match = re.search(rf'{re.escape(name)}=(?:"([^"]+)"|([^,\s]+))', challenge)
    if match is None:
        return None
    return (match.group(1) or match.group(2)).strip()


def _well_known_oauth_resource_url(url: str) -> str:
    parsed = urlparse(url)
    return urljoin(f"{parsed.scheme}://{parsed.netloc}", "/.well-known/oauth-protected-resource")


def native_mcp_resource_tool_name(server_name: str, operation: str) -> str:
    return f"{MCP_RESOURCE_PREFIX}{server_name}__{operation}"


def native_mcp_prompt_tool_name(server_name: str, operation: str) -> str:
    return f"{MCP_PROMPT_PREFIX}{server_name}__{operation}"


class StdioMcpClient:
    """Small line-delimited JSON-RPC client for MCP tool calls."""

    def __init__(
        self,
        config: NativeMcpServerConfig,
        *,
        cwd: Path,
        task_home: Path,
        max_output_chars: int = 200_000,
    ) -> None:
        self.config = config
        self.cwd = cwd
        self.task_home = task_home
        self.max_output_chars = max_output_chars
        self._process: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._lock = threading.RLock()
        self._initialized = False

    def close(self) -> None:
        process = self._process
        self._process = None
        self._initialized = False
        if process is None:
            return
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)

    def tool_definitions(self, *, timeout_seconds: float = 10.0) -> tuple[ToolDefinition, ...]:
        tools = self._request_paginated_tools(timeout_seconds=timeout_seconds)
        definitions: list[ToolDefinition] = []
        for tool in tools:
            if not isinstance(tool, Mapping):
                continue
            remote_name = str(tool.get("name") or "")
            if not remote_name:
                continue
            input_schema = tool.get("inputSchema")
            if not isinstance(input_schema, dict):
                input_schema = {"type": "object", "properties": {}, "additionalProperties": True}
            read_only, concurrency_safe = mcp_tool_trust_metadata(tool)
            definitions.append(
                ToolDefinition(
                    name=native_mcp_tool_name(self.config.name, remote_name),
                    description=(
                        f"MCP tool {remote_name!r} from server {self.config.name!r}. "
                        f"{str(tool.get('description') or '').strip()}"
                    ).strip(),
                    input_schema=input_schema,
                    read_only=read_only,
                    concurrency_safe=concurrency_safe,
                )
            )
        return tuple(definitions)

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        timeout_seconds: float = 30.0,
    ) -> tuple[bool, str, str | None]:
        payload = self._request(
            "tools/call",
            {"name": tool_name, "arguments": dict(arguments)},
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise McpError("MCP tools/call returned a non-object result")
        content = self._render_tool_result(payload)
        is_error = bool(payload.get("isError", False))
        return (not is_error, content, "MCP tool returned isError=true" if is_error else None)

    def list_resources(self, *, timeout_seconds: float = 10.0) -> str:
        resources = self._request_paginated_items(
            method="resources/list",
            key="resources",
            timeout_seconds=timeout_seconds,
        )
        return bounded_text(
            json.dumps(resources, ensure_ascii=False, indent=2, sort_keys=True),
            self.max_output_chars,
        )

    def read_resource(self, uri: str, *, timeout_seconds: float = 30.0) -> str:
        if not isinstance(uri, str) or not uri:
            raise McpError("MCP resource uri must be a non-empty string")
        payload = self._request(
            "resources/read",
            {"uri": uri},
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise McpError("MCP resources/read returned a non-object result")
        return self._render_resource_result(payload)

    def list_prompts(self, *, timeout_seconds: float = 10.0) -> str:
        prompts = self._request_paginated_items(
            method="prompts/list",
            key="prompts",
            timeout_seconds=timeout_seconds,
        )
        return bounded_text(
            json.dumps(prompts, ensure_ascii=False, indent=2, sort_keys=True),
            self.max_output_chars,
        )

    def get_prompt(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout_seconds: float = 30.0,
    ) -> str:
        if not isinstance(name, str) or not name:
            raise McpError("MCP prompt name must be a non-empty string")
        if arguments is not None and not isinstance(arguments, Mapping):
            raise McpError("MCP prompt arguments must be an object")
        payload = self._request(
            "prompts/get",
            {"name": name, "arguments": dict(arguments or {})},
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise McpError("MCP prompts/get returned a non-object result")
        return self._render_prompt_result(payload)

    def _request_paginated_tools(self, *, timeout_seconds: float) -> list[Mapping[str, Any]]:
        return self._request_paginated_items(
            method="tools/list",
            key="tools",
            timeout_seconds=timeout_seconds,
        )

    def _request_paginated_items(
        self,
        *,
        method: str,
        key: str,
        timeout_seconds: float,
    ) -> list[Mapping[str, Any]]:
        cursor: str | None = None
        items: list[Mapping[str, Any]] = []
        while True:
            params = {"cursor": cursor} if cursor else None
            payload = self._request(method, params, timeout_seconds=timeout_seconds)
            if not isinstance(payload, Mapping):
                raise McpError(f"MCP {method} returned a non-object result")
            page_items = payload.get(key)
            if not isinstance(page_items, Sequence) or isinstance(page_items, (str, bytes)):
                raise McpError(f"MCP {method} result must contain a {key} array")
            items.extend(item for item in page_items if isinstance(item, Mapping))
            next_cursor = payload.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                return items
            cursor = next_cursor

    def _start(self) -> None:
        if self._process is not None:
            return
        if self.config.command is None:
            raise McpError(f"MCP server {self.config.name!r} has no stdio command")
        env = sanitized_subprocess_env(task_home=self.task_home)
        env.update(expand_env_references(self.config.env, server=self.config.name))
        try:
            self._process = subprocess.Popen(
                (self.config.command, *self.config.args),
                cwd=self.cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
        except OSError as exc:
            raise McpError(f"could not start MCP server {self.config.name!r}: {exc}") from exc

    def _initialize(self, *, timeout_seconds: float) -> None:
        if self._initialized:
            return
        self._start()
        self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "looplane", "version": "0"},
            },
            timeout_seconds=timeout_seconds,
            require_initialized=False,
        )
        self._notify("notifications/initialized")
        self._initialized = True

    def _request(
        self,
        method: str,
        params: Mapping[str, Any] | None,
        *,
        timeout_seconds: float,
        require_initialized: bool = True,
    ) -> Any:
        with self._lock:
            if require_initialized:
                self._initialize(timeout_seconds=timeout_seconds)
            self._start()
            process = self._process
            if process is None or process.stdin is None or process.stdout is None:
                raise McpError(f"MCP server {self.config.name!r} has no stdio pipes")
            request_id = self._next_id
            self._next_id += 1
            request: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if params is not None:
                request["params"] = dict(params)
            self._write_message(request)
            deadline = time.monotonic() + timeout_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise McpError(f"MCP {method} timed out after {timeout_seconds:g} seconds")
                selector = selectors.DefaultSelector()
                try:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    if not selector.select(timeout=remaining):
                        self.close()
                        raise McpError(f"MCP {method} timed out after {timeout_seconds:g} seconds")
                finally:
                    selector.close()
                line = process.stdout.readline()
                if line == "":
                    stderr = ""
                    if process.stderr is not None:
                        stderr = process.stderr.read()
                    raise McpError(
                        f"MCP server {self.config.name!r} closed stdout"
                        + (f": {bounded_text(stderr, 1_000)}" if stderr else "")
                    )
                try:
                    response = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if response.get("id") != request_id:
                    continue
                if "error" in response:
                    raise McpError(f"MCP {method} failed: {response['error']}")
                return response.get("result")

    def _notify(self, method: str) -> None:
        self._start()
        self._write_message({"jsonrpc": "2.0", "method": method})

    def _write_message(self, payload: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise McpError(f"MCP server {self.config.name!r} has no stdin")
        process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def _render_tool_result(self, payload: Mapping[str, Any]) -> str:
        rendered: list[str] = []
        content = payload.get("content", ())
        if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    rendered.append(block["text"])
                else:
                    rendered.append(json.dumps(block, ensure_ascii=False, sort_keys=True))
        structured = payload.get("structuredContent")
        if structured is not None:
            rendered.append(json.dumps(structured, ensure_ascii=False, sort_keys=True))
        return bounded_text("\n".join(rendered), self.max_output_chars)

    def _render_resource_result(self, payload: Mapping[str, Any]) -> str:
        rendered: list[str] = []
        contents = payload.get("contents", ())
        if not isinstance(contents, Sequence) or isinstance(contents, (str, bytes)):
            raise McpError("MCP resources/read result must contain a contents array")
        for block in contents:
            if not isinstance(block, Mapping):
                continue
            uri = str(block.get("uri") or "")
            mime_type = str(block.get("mimeType") or "application/octet-stream")
            header = f"# {uri}" if uri else "# resource"
            if isinstance(block.get("text"), str):
                rendered.append(f"{header} ({mime_type})\n{block['text']}")
            elif isinstance(block.get("blob"), str):
                rendered.append(f"{header} ({mime_type})\n[blob bytes={len(block['blob'])}]")
            else:
                rendered.append(json.dumps(block, ensure_ascii=False, sort_keys=True))
        return bounded_text("\n\n".join(rendered), self.max_output_chars)

    def _render_prompt_result(self, payload: Mapping[str, Any]) -> str:
        rendered: list[str] = []
        description = payload.get("description")
        if isinstance(description, str) and description:
            rendered.append(description)
        messages = payload.get("messages", ())
        if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
            raise McpError("MCP prompts/get result must contain a messages array")
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            rendered.append(json.dumps(message, ensure_ascii=False, sort_keys=True))
        return bounded_text("\n".join(rendered), self.max_output_chars)


class _SseRejected(Exception):
    """The server rejected Streamable HTTP; retry once over legacy SSE."""


class HttpMcpClient(StdioMcpClient):
    """Synchronous Streamable HTTP/SSE MCP client for allowlisted remote servers."""

    def __init__(
        self,
        config: NativeMcpServerConfig,
        *,
        max_output_chars: int = 200_000,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.config = config
        self.cwd = Path.cwd()
        self.task_home = Path.cwd()
        self.max_output_chars = max_output_chars
        self._process = None
        self._next_id = 1
        self._lock = threading.RLock()
        self._initialized = False
        self._client: httpx.Client | None = None
        self._owns_http_client = http_client is None
        self._injected_http_client = http_client
        self._session_id: str | None = None
        self._transport_mode: str = config.transport
        self._sse_endpoint: str | None = None
        self._sse_stream: Any = None
        self._sse_thread: threading.Thread | None = None
        self._sse_pending: dict[Any, str] = {}
        self._sse_condition = threading.Condition()
        self._sse_error: str | None = None

    @property
    def negotiated_transport(self) -> str:
        """Transport in use after negotiation: ``"http"`` or ``"sse"``."""

        return "sse" if self._transport_mode == "sse" else "http"

    def close(self) -> None:
        self._close_sse_stream()
        client = self._client
        self._client = None
        self._initialized = False
        self._session_id = None
        self._transport_mode = self.config.transport
        if client is not None and self._owns_http_client:
            client.close()

    def _close_sse_stream(self) -> None:
        with self._sse_condition:
            stream, self._sse_stream = self._sse_stream, None
            self._sse_endpoint = None
            self._sse_pending.clear()
            self._sse_error = None
            thread, self._sse_thread = self._sse_thread, None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

    def _start(self) -> None:
        if self._client is None:
            self._client = self._injected_http_client or httpx.Client(
                timeout=30.0, follow_redirects=False
            )

    def _notify(self, method: str) -> None:
        self._start()
        self._send_http_message({"jsonrpc": "2.0", "method": method}, timeout_seconds=10.0)

    def _request(
        self,
        method: str,
        params: Mapping[str, Any] | None,
        *,
        timeout_seconds: float,
        require_initialized: bool = True,
    ) -> Any:
        with self._lock:
            if require_initialized:
                self._initialize(timeout_seconds=timeout_seconds)
            request_id = self._next_id
            self._next_id += 1
            request: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if params is not None:
                request["params"] = dict(params)
            response = self._send_http_message(request, timeout_seconds=timeout_seconds)
            if response is None:
                raise McpError(f"MCP {method} returned no response")
            if response.get("id") != request_id:
                raise McpError(f"MCP {method} returned a mismatched response id")
            if "error" in response:
                raise McpError(f"MCP {method} failed: {response['error']}")
            return response.get("result")

    def _send_http_message(
        self,
        message: Mapping[str, Any],
        *,
        timeout_seconds: float,
    ) -> Mapping[str, Any] | None:
        if self._transport_mode == "sse":
            try:
                return self._send_sse(message, timeout_seconds=timeout_seconds)
            except _SseRejected as exc:
                raise McpError(
                    f"MCP server {self.config.name!r} SSE transport failed: {exc}"
                ) from exc
        try:
            return self._send_http_once(message, timeout_seconds=timeout_seconds)
        except _SseRejected as rejected:
            if self._transport_mode != "auto":
                raise
            self._transport_mode = "sse"
            try:
                return self._send_sse(message, timeout_seconds=timeout_seconds)
            except _SseRejected as second:
                raise McpError(
                    f"MCP server {self.config.name!r} rejected Streamable HTTP "
                    f"({rejected}) and SSE transport failed: {second}"
                ) from second

    def _send_http_once(
        self,
        message: Mapping[str, Any],
        *,
        timeout_seconds: float,
    ) -> Mapping[str, Any] | None:
        self._start()
        if self._client is None or self.config.url is None:
            raise McpError(f"MCP HTTP server {self.config.name!r} is not configured")
        headers = self._headers()
        try:
            with self._client.stream(
                "POST",
                self.config.url,
                headers=headers,
                json=dict(message),
                timeout=timeout_seconds,
            ) as response:
                self._capture_session_id(response)
                if response.status_code == 202:
                    response.close()
                    return None
                if response.status_code >= 400:
                    payload = self._read_response_text(response, limit=4_000)
                    if self._transport_mode == "auto" and response.status_code in (
                        400,
                        404,
                        405,
                    ):
                        raise _SseRejected(
                            f"HTTP {response.status_code}"
                            + (f": {payload[:200]}" if payload else "")
                        )
                    raise McpError(
                        f"MCP HTTP server {self.config.name!r} returned HTTP "
                        f"{response.status_code}: {payload}"
                    )
                content_type = response.headers.get("content-type", "").lower()
                if content_type.startswith("text/event-stream"):
                    return self._read_sse_response(response)
                if "application/json" in content_type:
                    payload = self._read_response_text(response, limit=self.max_output_chars)
                    parsed = json.loads(payload)
                    if not isinstance(parsed, Mapping):
                        raise McpError("MCP HTTP response must be a JSON object")
                    return parsed
                raise McpError("MCP HTTP response has an unsupported content type")
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            raise McpError(f"MCP HTTP request failed: {exc}") from exc

    def _send_sse(
        self, message: Mapping[str, Any], *, timeout_seconds: float
    ) -> Mapping[str, Any] | None:
        self._ensure_sse_stream(timeout_seconds=timeout_seconds)
        if self._client is None or self.config.url is None or self._sse_endpoint is None:
            raise McpError(f"MCP HTTP server {self.config.name!r} is not configured")
        message_id = message.get("id")
        headers = self._headers()
        url = urljoin(self.config.url, self._sse_endpoint)
        try:
            response = self._client.post(
                url, headers=headers, json=dict(message), timeout=timeout_seconds
            )
        except httpx.HTTPError as exc:
            raise _SseRejected(str(exc)) from exc
        if response.status_code >= 400:
            raise _SseRejected(f"HTTP {response.status_code}: {response.text[:200]}")
        if message_id is None:
            return None
        deadline = time.monotonic() + timeout_seconds
        with self._sse_condition:
            while True:
                if self._sse_error is not None:
                    raise _SseRejected(self._sse_error)
                payload = self._sse_pending.pop(message_id, None)
                if payload is not None:
                    return json.loads(payload)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _SseRejected(f"timed out after {timeout_seconds:g} seconds")
                self._sse_condition.wait(timeout=remaining)

    def _ensure_sse_stream(self, *, timeout_seconds: float) -> None:
        if self._sse_stream is not None and self._sse_endpoint is not None:
            return
        self._close_sse_stream()
        self._start()
        if self._client is None or self.config.url is None:
            raise McpError(f"MCP HTTP server {self.config.name!r} is not configured")
        headers = self._headers()
        try:
            stream = self._client.stream(
                "GET",
                self.config.url,
                headers=headers,
                timeout=timeout_seconds,
            )
            response = stream.__enter__()
        except httpx.HTTPError as exc:
            raise _SseRejected(str(exc)) from exc
        self._capture_session_id(response)
        if response.status_code >= 400:
            payload = self._read_response_text(response, limit=4_000)
            with contextlib.suppress(Exception):
                response.__exit__(None, None, None)
            raise _SseRejected(
                f"HTTP {response.status_code}: {payload[:200]}"
                if payload
                else f"HTTP {response.status_code}"
            )
        self._sse_stream = response
        self._sse_thread = threading.Thread(
            target=self._sse_reader, name=f"mcp-sse-{self.config.name}", daemon=True
        )
        self._sse_thread.start()
        deadline = time.monotonic() + timeout_seconds
        with self._sse_condition:
            while self._sse_endpoint is None:
                if self._sse_error is not None:
                    self._sse_error = None
                    stream, self._sse_stream = self._sse_stream, None
                    self._sse_thread = None
                    error = "MCP SSE stream closed before the endpoint event"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    error = f"timed out after {timeout_seconds:g} seconds"
                    stream, self._sse_stream = self._sse_stream, None
                    self._sse_thread = None
                    break
                self._sse_condition.wait(timeout=remaining)
            else:
                return
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()
        raise _SseRejected(error)

    def _sse_reader(self) -> None:
        buffer = ""
        try:
            stream = self._sse_stream
            if stream is None:
                return
            for chunk in stream.iter_bytes():
                buffer += chunk.decode("utf-8", errors="strict")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    self._handle_sse_block(block)
                if len(buffer) > self.max_output_chars:
                    raise _SseRejected("MCP SSE stream exceeded the output limit")
            if buffer.strip():
                self._handle_sse_block(buffer)
        except Exception as exc:  # noqa: BLE001 - surfaced to the waiting request
            with self._sse_condition:
                if self._sse_error is None:
                    self._sse_error = str(exc)
                self._sse_condition.notify_all()

    def _handle_sse_block(self, block: str) -> None:
        event_name = ""
        data_lines: list[str] = []
        for raw_line in block.splitlines():
            line = raw_line.rstrip("\r")
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        if not data_lines:
            return
        data = "\n".join(data_lines)
        if event_name == "endpoint" or (not event_name and not self._sse_endpoint):
            with self._sse_condition:
                if self._sse_endpoint is None:
                    self._sse_endpoint = data.strip()
                self._sse_condition.notify_all()
            return
        try:
            parsed = json.loads(data)
        except json.JSONDecodeError:
            return
        if not isinstance(parsed, Mapping) or "id" not in parsed:
            return
        with self._sse_condition:
            self._sse_pending[parsed["id"]] = data
            self._sse_condition.notify_all()

    def _headers(self) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
            "mcp-protocol-version": MCP_PROTOCOL_VERSION,
            **expand_env_references(self.config.headers, server=self.config.name),
        }
        if self._session_id is not None:
            headers["mcp-session-id"] = self._session_id
        if self.config.bearer_token_env_var is not None:
            token = os.environ.get(self.config.bearer_token_env_var)
            if not token:
                raise McpError(
                    f"MCP bearer token env var {self.config.bearer_token_env_var!r} is unset"
                )
            headers["authorization"] = f"Bearer {token}"
        if self.config.oauth is not None:
            token = os.environ.get(self.config.oauth.access_token_env_var)
            if not token:
                stored = McpOAuthCredentialStore(mcp_oauth_credential_path(self.config.name)).load()
                token = stored.access_token if stored is not None else None
            if not token:
                raise McpError(
                    f"MCP OAuth access token env var "
                    f"{self.config.oauth.access_token_env_var!r} is unset and no "
                    "looplane-owned MCP credential is configured"
                )
            headers["authorization"] = f"Bearer {token}"
        return headers

    def _capture_session_id(self, response: httpx.Response) -> None:
        session_id = response.headers.get("mcp-session-id")
        if session_id is not None and session_id:
            self._session_id = session_id

    @staticmethod
    def _read_response_text(response: httpx.Response, *, limit: int) -> str:
        parts: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > limit:
                raise McpError("MCP HTTP response exceeded the output limit")
            parts.append(chunk)
        return b"".join(parts).decode("utf-8", errors="strict")

    def _read_sse_response(self, response: httpx.Response) -> Mapping[str, Any]:
        data_lines: list[str] = []
        text = self._read_response_text(response, limit=self.max_output_chars)
        for raw_line in text.splitlines():
            line = raw_line.rstrip("\r")
            if line == "":
                parsed = self._parse_sse_data(data_lines)
                if parsed is not None:
                    return parsed
                data_lines = []
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        parsed = self._parse_sse_data(data_lines)
        if parsed is not None:
            return parsed
        raise McpError("MCP HTTP SSE response did not contain a JSON-RPC message")

    @staticmethod
    def _parse_sse_data(data_lines: list[str]) -> Mapping[str, Any] | None:
        if not data_lines:
            return None
        parsed = json.loads("\n".join(data_lines))
        if not isinstance(parsed, Mapping):
            raise McpError("MCP HTTP SSE data must be a JSON object")
        return parsed

    def _render_resource_result(self, payload: Mapping[str, Any]) -> str:
        rendered: list[str] = []
        contents = payload.get("contents", ())
        if not isinstance(contents, Sequence) or isinstance(contents, (str, bytes)):
            raise McpError("MCP resources/read result must contain a contents array")
        for block in contents:
            if not isinstance(block, Mapping):
                continue
            uri = str(block.get("uri") or "")
            mime_type = str(block.get("mimeType") or "application/octet-stream")
            header = f"# {uri}" if uri else "# resource"
            if isinstance(block.get("text"), str):
                rendered.append(f"{header} ({mime_type})\n{block['text']}")
            elif isinstance(block.get("blob"), str):
                rendered.append(f"{header} ({mime_type})\n[blob bytes={len(block['blob'])}]")
            else:
                rendered.append(json.dumps(block, ensure_ascii=False, sort_keys=True))
        return bounded_text("\n\n".join(rendered), self.max_output_chars)

    def _render_prompt_result(self, payload: Mapping[str, Any]) -> str:
        rendered: list[str] = []
        description = payload.get("description")
        if isinstance(description, str) and description:
            rendered.append(description)
        messages = payload.get("messages", ())
        if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
            raise McpError("MCP prompts/get result must contain a messages array")
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            rendered.append(json.dumps(message, ensure_ascii=False, sort_keys=True))
        return bounded_text("\n".join(rendered), self.max_output_chars)
