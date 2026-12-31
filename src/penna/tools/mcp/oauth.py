"""MCP OAuth 2.1 metadata discovery, PKCE authorization, and token storage client."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from penna.utils.redact import scrub_error_text

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CHALLENGE_RE = re.compile(r"([A-Za-z][A-Za-z0-9!#$%&'*+\-.^_`|~]*)\s*(.*)")
_AUTH_PARAM_RE = re.compile(r'([A-Za-z0-9!#$%&\'*+\-.^_`|~]+)\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^\s,]+))')

AuthorizationCallback = Callable[[str, str], Awaitable[str]]


class MCPOAuthError(RuntimeError):
    """Raised when MCP OAuth 2.1 discovery, PKCE authorization, or token refresh fails."""


def _b64url_no_pad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def validate_oauth_url(url: str, *, allow_http_loopback: bool = True) -> str:
    cleaned = url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise MCPOAuthError("invalid OAuth URL")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise MCPOAuthError("OAuth URL is missing a host")
    if scheme == "https":
        return cleaned
    if scheme == "http" and allow_http_loopback and host in LOOPBACK_HOSTS:
        return cleaned
    raise MCPOAuthError(f"OAuth URL must use https (got scheme {scheme!r} for host {host!r})")


@dataclass(frozen=True)
class PKCEChallenge:
    verifier: str = field(repr=False)
    challenge: str
    method: str = "S256"


def generate_pkce(length: int = 64) -> PKCEChallenge:
    if not 43 <= length <= 128:
        raise ValueError("PKCE verifier length must be between 43 and 128 characters")
    verifier = secrets.token_urlsafe(length)[:length]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return PKCEChallenge(verifier=verifier, challenge=_b64url_no_pad(digest), method="S256")


@dataclass(frozen=True)
class OAuthTokenSet:
    access_token: str = field(repr=False)
    token_type: str = "Bearer"
    expires_at: float | None = None
    refresh_token: str | None = field(default=None, repr=False)
    scope: str | None = None

    def is_expired(self, now: float | None = None, skew_s: float = 30.0) -> bool:
        if self.expires_at is None:
            return False
        ref = time.time() if now is None else now
        return ref + skew_s >= self.expires_at

    def authorization_header(self) -> str:
        return f"{self.token_type} {self.access_token}"

    def to_dict(self) -> dict[str, object]:
        return {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_at": self.expires_at,
            "refresh_token": self.refresh_token,
            "scope": self.scope,
        }

    @classmethod
    def from_token_response(
        cls,
        data: Mapping[str, object],
        *,
        fallback_refresh_token: str | None = None,
        now: float | None = None,
    ) -> OAuthTokenSet:
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise MCPOAuthError("OAuth token response missing access_token")
        token_type = str(data.get("token_type") or "Bearer").strip() or "Bearer"
        expires_in = data.get("expires_in")
        raw_expires_at = data.get("expires_at")
        expires_at: float | None = None
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            ref = time.time() if now is None else now
            expires_at = ref + float(expires_in)
        elif isinstance(raw_expires_at, (int, float)) and not isinstance(raw_expires_at, bool):
            expires_at = float(raw_expires_at)
        refresh = data.get("refresh_token")
        refresh_token = str(refresh) if isinstance(refresh, str) and refresh else fallback_refresh_token
        raw_scope = data.get("scope")
        scope = str(raw_scope) if isinstance(raw_scope, str) and raw_scope.strip() else None
        return cls(
            access_token=access_token,
            token_type=token_type,
            expires_at=expires_at,
            refresh_token=refresh_token,
            scope=scope,
        )


def _normalize_resource_key(resource_url: str) -> str:
    parsed = urlparse(resource_url.strip())
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", "", ""))


class OAuthTokenStore:
    """In-memory (and optionally file-backed) token store keyed by MCP resource URL."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._tokens: dict[str, OAuthTokenSet] = {}
        if self._path is not None and self._path.is_file():
            self._load()

    def _load(self) -> None:
        if self._path is None:
            raise RuntimeError("OAuthTokenStore._load requires a path")
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            try:
                self._tokens[_normalize_resource_key(str(key))] = OAuthTokenSet.from_token_response(item)
            except MCPOAuthError:
                continue

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({k: v.to_dict() for k, v in self._tokens.items()}, indent=2)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, self._path)

    def get(self, resource_url: str) -> OAuthTokenSet | None:
        return self._tokens.get(_normalize_resource_key(resource_url))

    def set(self, resource_url: str, tokens: OAuthTokenSet) -> None:
        self._tokens[_normalize_resource_key(resource_url)] = tokens
        self._save()

    def delete(self, resource_url: str) -> None:
        self._tokens.pop(_normalize_resource_key(resource_url), None)
        self._save()


@dataclass(frozen=True)
class ProtectedResourceMetadata:
    """RFC 9728 OAuth 2.0 Protected Resource Metadata."""

    resource: str
    authorization_servers: tuple[str, ...]
    scopes_supported: tuple[str, ...] = ()
    bearer_methods_supported: tuple[str, ...] = ("header",)


@dataclass(frozen=True)
class AuthorizationServerMetadata:
    """RFC 8414 OAuth 2.0 Authorization Server Metadata."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    code_challenge_methods_supported: tuple[str, ...] = ()
    scopes_supported: tuple[str, ...] = ()
    grant_types_supported: tuple[str, ...] = ()


@dataclass(frozen=True)
class WWWAuthenticateChallenge:
    scheme: str
    params: dict[str, str]

    @property
    def resource_metadata_url(self) -> str | None:
        return self.params.get("resource_metadata")

    @property
    def scope(self) -> str | None:
        return self.params.get("scope")

    @property
    def error(self) -> str | None:
        return self.params.get("error")

    @property
    def error_description(self) -> str | None:
        return self.params.get("error_description")


def parse_www_authenticate(header: str) -> list[WWWAuthenticateChallenge]:
    """Parse RFC 6750/9110 `WWW-Authenticate` challenge parameters."""
    text = header.strip()
    if not text:
        return []
    match = _CHALLENGE_RE.match(text)
    if not match:
        return []
    scheme = match.group(1)
    rest = match.group(2).strip()
    params: dict[str, str] = {}
    for pm in _AUTH_PARAM_RE.finditer(rest):
        key = pm.group(1).lower()
        quoted = pm.group(2)
        unquoted = pm.group(3)
        if quoted is not None:
            params[key] = re.sub(r"\\(.)", r"\1", quoted)
        elif unquoted is not None:
            params[key] = unquoted
    return [WWWAuthenticateChallenge(scheme=scheme, params=params)]


def protected_resource_metadata_urls(resource_url: str, hint_url: str | None = None) -> list[str]:
    """Return candidate RFC 9728 metadata URLs in priority order."""
    urls: list[str] = []
    if hint_url and hint_url.strip():
        urls.append(validate_oauth_url(hint_url))
    parsed = urlparse(resource_url.strip())
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        urls.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    urls.append(f"{origin}/.well-known/oauth-protected-resource")
    deduped: list[str] = []
    for u in urls:
        if u not in deduped:
            deduped.append(u)
    return deduped


def authorization_server_metadata_urls(issuer: str) -> list[str]:
    """Return candidate RFC 8414 (and OIDC fallback) metadata URLs for an issuer."""
    cleaned = validate_oauth_url(issuer).rstrip("/")
    parsed = urlparse(cleaned)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    candidates: list[str] = []
    if path:
        candidates.append(f"{origin}/.well-known/oauth-authorization-server{path}")
        candidates.append(f"{origin}/.well-known/openid-configuration{path}")
        candidates.append(f"{cleaned}/.well-known/openid-configuration")
    else:
        candidates.append(f"{origin}/.well-known/oauth-authorization-server")
        candidates.append(f"{origin}/.well-known/openid-configuration")
    return candidates


def _extract_code_from_callback(raw: str, expected_state: str) -> str:
    value = raw.strip()
    if not value:
        raise MCPOAuthError("authorization callback returned an empty code")
    if value.startswith(("http://", "https://")):
        query = parse_qs(urlparse(value).query)
        err = query.get("error", [None])[0]
        if err:
            desc = query.get("error_description", [""])[0]
            raise MCPOAuthError(f"OAuth authorization failed: {err} {desc}".strip())
        returned_state = query.get("state", [None])[0]
        if returned_state != expected_state:
            raise MCPOAuthError("OAuth state mismatch in authorization callback")
        code = query.get("code", [None])[0]
        if not code:
            raise MCPOAuthError("OAuth callback URL is missing code parameter")
        return code
    return value


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(x) for x in raw if isinstance(x, str) and x.strip())


class MCPOAuthClient:
    """OAuth 2.1 client for remote MCP servers (RFC 9728, RFC 8414, PKCE S256, refresh)."""

    def __init__(
        self,
        resource_url: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        redirect_uri: str = "http://127.0.0.1/callback",
        scopes: Iterable[str] = (),
        token_store: OAuthTokenStore | None = None,
        authorize_callback: AuthorizationCallback | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.resource_url = resource_url.strip()
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.scopes = tuple(s for s in scopes if s.strip())
        self.token_store = token_store if token_store is not None else OAuthTokenStore()
        self.authorize_callback = authorize_callback
        self._transport = transport
        self.timeout = timeout
        self._as_meta: AuthorizationServerMetadata | None = None

    def __repr__(self) -> str:
        has_secret = self._client_secret is not None
        return (
            f"MCPOAuthClient(resource_url={self.resource_url!r}, "
            f"client_id={self.client_id!r}, has_client_secret={has_secret})"
        )

    def _known_secrets(self, extra: Iterable[str] = ()) -> list[str]:
        out = [s for s in extra if s]
        if self._client_secret:
            out.append(self._client_secret)
        stored = self.token_store.get(self.resource_url)
        if stored is not None:
            out.append(stored.access_token)
            if stored.refresh_token:
                out.append(stored.refresh_token)
        return out

    def _scrub(self, message: str, extra: Iterable[str] = ()) -> str:
        return scrub_error_text(message, self._known_secrets(extra))

    def _new_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout, transport=self._transport, follow_redirects=False)

    async def discover_protected_resource(
        self,
        client: httpx.AsyncClient,
        *,
        resource_metadata_url: str | None = None,
    ) -> ProtectedResourceMetadata:
        candidates = protected_resource_metadata_urls(self.resource_url, hint_url=resource_metadata_url)
        last_err = "not found"
        for url in candidates:
            try:
                resp = await client.get(url, headers={"Accept": "application/json"})
            except httpx.HTTPError as e:
                last_err = self._scrub(str(e))
                continue
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}"
                continue
            try:
                data = resp.json()
            except ValueError as e:
                last_err = f"invalid JSON: {e}"
                continue
            if not isinstance(data, dict):
                last_err = "metadata is not a JSON object"
                continue
            servers = _str_tuple(data.get("authorization_servers"))
            if not servers:
                last_err = "authorization_servers missing"
                continue
            return ProtectedResourceMetadata(
                resource=str(data.get("resource") or self.resource_url),
                authorization_servers=servers,
                scopes_supported=_str_tuple(data.get("scopes_supported")),
                bearer_methods_supported=_str_tuple(data.get("bearer_methods_supported")) or ("header",),
            )
        raise MCPOAuthError(self._scrub(f"RFC 9728 protected resource metadata discovery failed: {last_err}"))

    async def discover_authorization_server(
        self,
        client: httpx.AsyncClient,
        issuer: str,
    ) -> AuthorizationServerMetadata:
        candidates = authorization_server_metadata_urls(issuer)
        last_err = "not found"
        for url in candidates:
            try:
                resp = await client.get(url, headers={"Accept": "application/json"})
            except httpx.HTTPError as e:
                last_err = self._scrub(str(e))
                continue
            if resp.status_code != 200:
                last_err = f"HTTP {resp.status_code}"
                continue
            try:
                data = resp.json()
            except ValueError as e:
                last_err = f"invalid JSON: {e}"
                continue
            if not isinstance(data, dict):
                last_err = "metadata is not a JSON object"
                continue
            auth_ep = data.get("authorization_endpoint")
            token_ep = data.get("token_endpoint")
            if not isinstance(auth_ep, str) or not isinstance(token_ep, str):
                last_err = "missing authorization_endpoint or token_endpoint"
                continue
            meta = AuthorizationServerMetadata(
                issuer=str(data.get("issuer") or issuer),
                authorization_endpoint=validate_oauth_url(auth_ep),
                token_endpoint=validate_oauth_url(token_ep),
                registration_endpoint=(
                    validate_oauth_url(data["registration_endpoint"])
                    if isinstance(data.get("registration_endpoint"), str)
                    else None
                ),
                code_challenge_methods_supported=_str_tuple(data.get("code_challenge_methods_supported")),
                scopes_supported=_str_tuple(data.get("scopes_supported")),
                grant_types_supported=_str_tuple(data.get("grant_types_supported")),
            )
            self._as_meta = meta
            return meta
        raise MCPOAuthError(self._scrub(f"RFC 8414 authorization server metadata discovery failed: {last_err}"))

    def build_authorization_url(
        self,
        as_meta: AuthorizationServerMetadata,
        pkce: PKCEChallenge,
        *,
        state: str,
        scope: str | None = None,
    ) -> str:
        if (
            as_meta.code_challenge_methods_supported
            and "S256" not in as_meta.code_challenge_methods_supported
        ):
            raise MCPOAuthError("authorization server does not advertise PKCE S256 support")
        if not self.client_id:
            raise MCPOAuthError("OAuth client_id is required to start authorization")
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "code_challenge": pkce.challenge,
            "code_challenge_method": pkce.method,
            "state": state,
            "resource": self.resource_url,
        }
        chosen_scope = scope if scope is not None else " ".join(self.scopes)
        if chosen_scope:
            params["scope"] = chosen_scope
        sep = "&" if "?" in as_meta.authorization_endpoint else "?"
        return f"{as_meta.authorization_endpoint}{sep}{urlencode(params)}"

    async def _post_token(
        self,
        client: httpx.AsyncClient,
        token_endpoint: str,
        form: dict[str, str],
        *,
        fallback_refresh_token: str | None = None,
    ) -> OAuthTokenSet:
        if self._client_secret:
            form["client_secret"] = self._client_secret
        try:
            resp = await client.post(
                token_endpoint,
                data=form,
                headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as e:
            raise MCPOAuthError(self._scrub(f"OAuth token request failed: {e}", form.values())) from None
        if resp.status_code >= 400:
            raise MCPOAuthError(self._scrub(f"OAuth token endpoint returned HTTP {resp.status_code}"))
        try:
            data = resp.json()
        except ValueError:
            raise MCPOAuthError("OAuth token endpoint returned invalid JSON") from None
        if not isinstance(data, dict):
            raise MCPOAuthError("OAuth token endpoint returned non-object JSON")
        tokens = OAuthTokenSet.from_token_response(data, fallback_refresh_token=fallback_refresh_token)
        self.token_store.set(self.resource_url, tokens)
        return tokens

    async def exchange_code(
        self,
        client: httpx.AsyncClient,
        as_meta: AuthorizationServerMetadata,
        *,
        code: str,
        pkce: PKCEChallenge,
    ) -> OAuthTokenSet:
        if not self.client_id:
            raise MCPOAuthError("OAuth client_id is required to exchange authorization code")
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": pkce.verifier,
            "resource": self.resource_url,
        }
        return await self._post_token(client, as_meta.token_endpoint, form)

    async def refresh_tokens(
        self,
        client: httpx.AsyncClient,
        as_meta: AuthorizationServerMetadata,
        tokens: OAuthTokenSet,
    ) -> OAuthTokenSet:
        if not tokens.refresh_token:
            raise MCPOAuthError("no refresh_token available")
        form: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": tokens.refresh_token,
            "resource": self.resource_url,
        }
        if self.client_id:
            form["client_id"] = self.client_id
        return await self._post_token(
            client,
            as_meta.token_endpoint,
            form,
            fallback_refresh_token=tokens.refresh_token,
        )

    async def get_access_token(self, client: httpx.AsyncClient | None = None) -> str | None:
        stored = self.token_store.get(self.resource_url)
        if stored is None:
            return None
        if not stored.is_expired():
            return stored.authorization_header()
        if not stored.refresh_token:
            return None
        owns_client = client is None
        http: httpx.AsyncClient = self._new_http_client() if client is None else client
        try:
            as_meta = self._as_meta
            if as_meta is None:
                prm = await self.discover_protected_resource(http)
                as_meta = await self.discover_authorization_server(http, prm.authorization_servers[0])
            refreshed = await self.refresh_tokens(http, as_meta, stored)
            return refreshed.authorization_header()
        except MCPOAuthError:
            return None
        finally:
            if owns_client:
                await http.aclose()

    async def handle_unauthorized(
        self,
        www_authenticate: str,
        client: httpx.AsyncClient | None = None,
    ) -> str:
        """Handle an HTTP 401 challenge via discovery, refresh, or PKCE authorization."""
        challenges = parse_www_authenticate(www_authenticate)
        bearer = next((c for c in challenges if c.scheme.lower() == "bearer"), None)
        hint_url = bearer.resource_metadata_url if bearer else None
        challenge_scope = bearer.scope if bearer else None

        owns_client = client is None
        http: httpx.AsyncClient = self._new_http_client() if client is None else client
        try:
            prm = await self.discover_protected_resource(http, resource_metadata_url=hint_url)
            as_meta = await self.discover_authorization_server(http, prm.authorization_servers[0])

            stored = self.token_store.get(self.resource_url)
            if stored is not None and stored.refresh_token:
                try:
                    refreshed = await self.refresh_tokens(http, as_meta, stored)
                    return refreshed.authorization_header()
                except MCPOAuthError:
                    self.token_store.delete(self.resource_url)

            if self.authorize_callback is None:
                raise MCPOAuthError(
                    "MCP server requires OAuth 2.1 authorization, but no authorize_callback is configured"
                )
            pkce = generate_pkce()
            state = secrets.token_urlsafe(32)
            scope = challenge_scope or " ".join(self.scopes or prm.scopes_supported) or None
            auth_url = self.build_authorization_url(as_meta, pkce, state=state, scope=scope)
            raw_code = await self.authorize_callback(auth_url, state)
            code = _extract_code_from_callback(raw_code, state)
            tokens = await self.exchange_code(http, as_meta, code=code, pkce=pkce)
            return tokens.authorization_header()
        finally:
            if owns_client:
                await http.aclose()
