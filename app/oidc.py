import asyncio
import base64
import hashlib
import os
import secrets
import ssl
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx
import jwt

OIDC_STATE_TTL_SEC = 300.0
OIDC_DISCOVERY_TTL_SEC = 600.0
DEFAULT_OIDC_DISPLAY = "SSO / OIDC"
DEFAULT_OIDC_SCOPES = "openid profile email"
DEFAULT_USERNAME_CLAIM = "preferred_username"
ALLOWED_ID_TOKEN_ALGS = {
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "ES512",
    "PS256",
    "PS384",
    "PS512",
    "EdDSA",
}


class OIDCError(ValueError):
    """Raised when OIDC configuration, discovery, token exchange, or verification fails."""


def is_oidc_enabled() -> bool:
    return os.getenv("OIDC_ENABLED", "false").strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class OIDCConfig:
    enabled: bool
    display_name: str
    issuer_url: str
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: List[str]
    username_claim: str
    ca_cert: str = ""
    tls_skip_verify: bool = False

    @classmethod
    def from_env(cls) -> "OIDCConfig":
        enabled_flag = is_oidc_enabled()
        issuer = (os.getenv("OIDC_ISSUER_URL") or "").strip().rstrip("/")
        client_id = (os.getenv("OIDC_CLIENT_ID") or "").strip()
        client_secret = (os.getenv("OIDC_CLIENT_SECRET") or "").strip()
        redirect_uri = (os.getenv("OIDC_REDIRECT_URI") or "").strip()
        display_name = (os.getenv("OIDC_DISPLAY_NAME") or "").strip() or DEFAULT_OIDC_DISPLAY
        scopes_raw = (os.getenv("OIDC_SCOPES") or "").strip() or DEFAULT_OIDC_SCOPES
        scopes = scopes_raw.split()
        username_claim = (os.getenv("OIDC_USERNAME_CLAIM") or "").strip() or DEFAULT_USERNAME_CLAIM
        ca_cert = (os.getenv("OIDC_CA_CERT") or "").strip()
        tls_skip_verify = os.getenv("OIDC_TLS_SKIP_VERIFY", "false").strip().lower() in ("1", "true", "yes")
        return cls(
            enabled=bool(enabled_flag and issuer and client_id),
            display_name=display_name,
            issuer_url=issuer,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scopes=scopes,
            username_claim=username_claim,
            ca_cert=ca_cert,
            tls_skip_verify=tls_skip_verify,
        )


@dataclass
class _OIDCStateEntry:
    created_at: float
    nonce: str
    verifier: str
    redirect_uri: str


def _has_non_empty_string_claim(claims: Dict[str, Any], key: str) -> bool:
    if not key:
        return False
    val = claims.get(key)
    return isinstance(val, str) and bool(val.strip())


def _pkce_s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class OIDCService:
    """Manages OIDC discovery, JWKS verification, PKCE S256 auth URLs, and callback handling."""

    def __init__(self, cfg: OIDCConfig, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.cfg = cfg
        self._injected_client = http_client
        self._lock = asyncio.Lock()
        self._discovery: Optional[Dict[str, Any]] = None
        self._discovery_at: float = 0.0
        self._jwks: Optional[Dict[str, Any]] = None
        self._jwks_at: float = 0.0
        self._states: Dict[str, _OIDCStateEntry] = {}

    @classmethod
    def from_env(cls) -> "OIDCService":
        return cls(OIDCConfig.from_env())

    def public_config(self) -> Tuple[bool, str]:
        return self.cfg.enabled, self.cfg.display_name

    def admin_summary(self, default_callback_url: str) -> Dict[str, Any]:
        return {
            "enabled": self.cfg.enabled,
            "display_name": self.cfg.display_name,
            "issuer_url": self.cfg.issuer_url,
            "client_id": self.cfg.client_id,
            "redirect_uri": self.cfg.redirect_uri or default_callback_url,
            "scopes": " ".join(self.cfg.scopes),
            "username_claim": self.cfg.username_claim,
            "has_client_secret": bool(self.cfg.client_secret),
        }

    def _prune_expired_states_locked(self, now: float) -> None:
        expired = [k for k, v in self._states.items() if now - v.created_at > OIDC_STATE_TTL_SEC]
        for k in expired:
            del self._states[k]

    def _build_verify_param(self) -> ssl.SSLContext | bool:
        if self.cfg.tls_skip_verify:
            return False
        if self.cfg.ca_cert:
            try:
                return ssl.create_default_context(cafile=self.cfg.ca_cert)
            except (FileNotFoundError, OSError, ssl.SSLError) as exc:
                raise OIDCError(f"Invalid OIDC_CA_CERT: {exc}") from exc
        return True

    async def _get_json(self, url: str, headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        if self._injected_client is not None:
            resp = await self._injected_client.get(url, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=15.0, verify=self._build_verify_param()) as client:
                resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise OIDCError(f"OIDC endpoint returned HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise OIDCError("Unexpected non-object OIDC JSON response")
        return data

    async def _post_form(self, url: str, form: Dict[str, str]) -> Dict[str, Any]:
        if self._injected_client is not None:
            resp = await self._injected_client.post(url, data=form)
        else:
            async with httpx.AsyncClient(timeout=15.0, verify=self._build_verify_param()) as client:
                resp = await client.post(url, data=form)
        if resp.status_code >= 400:
            raise OIDCError(f"OIDC token endpoint returned HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise OIDCError("Unexpected non-object OIDC token response")
        return data

    async def _get_discovery(self) -> Dict[str, Any]:
        now = time.monotonic()
        if self._discovery is not None and (now - self._discovery_at) < OIDC_DISCOVERY_TTL_SEC:
            return self._discovery
        disc_url = f"{self.cfg.issuer_url}/.well-known/openid-configuration"
        data = await self._get_json(disc_url)
        self._discovery = data
        self._discovery_at = now
        return data

    async def _get_jwks(self, jwks_uri: str, force_refresh: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        if not force_refresh and self._jwks is not None and (now - self._jwks_at) < OIDC_DISCOVERY_TTL_SEC:
            return self._jwks
        data = await self._get_json(jwks_uri)
        self._jwks = data
        self._jwks_at = now
        return data

    async def _resolve_signing_key(self, jwks_uri: str, raw_id_token: str) -> Tuple[Any, str]:
        try:
            header = jwt.get_unverified_header(raw_id_token)
        except jwt.PyJWTError as exc:
            raise OIDCError(f"Invalid OIDC id_token header: {exc}") from exc

        alg = str(header.get("alg") or "")
        if alg not in ALLOWED_ID_TOKEN_ALGS:
            raise OIDCError(f"Unsupported OIDC id_token alg '{alg}'")

        kid = header.get("kid")
        for force in (False, True):
            jwks = await self._get_jwks(jwks_uri, force_refresh=force)
            keys = jwks.get("keys")
            if not isinstance(keys, list):
                continue
            for jwk_dict in keys:
                if not isinstance(jwk_dict, dict):
                    continue
                if kid and jwk_dict.get("kid") != kid:
                    continue
                try:
                    jwk_obj = jwt.PyJWK.from_dict(jwk_dict)
                    return jwk_obj.key, alg
                except Exception:
                    continue
        raise OIDCError("Unable to find matching OIDC JWKS signing key")

    async def begin_auth(self, default_redirect_uri: str) -> str:
        if not self.cfg.enabled:
            raise OIDCError("OIDC authentication is not enabled")

        discovery = await self._get_discovery()
        auth_endpoint = str(discovery.get("authorization_endpoint") or "").strip()
        if not auth_endpoint:
            raise OIDCError("OIDC discovery missing authorization_endpoint")

        redirect_uri = self.cfg.redirect_uri or default_redirect_uri
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = _pkce_s256_challenge(verifier)

        now = time.monotonic()
        async with self._lock:
            self._prune_expired_states_locked(now)
            self._states[state] = _OIDCStateEntry(
                created_at=now,
                nonce=nonce,
                verifier=verifier,
                redirect_uri=redirect_uri,
            )

        query = urlencode(
            {
                "client_id": self.cfg.client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(self.cfg.scopes),
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        sep = "&" if "?" in auth_endpoint else "?"
        return f"{auth_endpoint}{sep}{query}"

    async def complete_auth(self, code: str, state: str) -> str:
        if not self.cfg.enabled:
            raise OIDCError("OIDC authentication is not enabled")
        if not code.strip() or not state.strip():
            raise OIDCError("Missing OIDC authorization code or state")

        now = time.monotonic()
        async with self._lock:
            self._prune_expired_states_locked(now)
            entry = self._states.pop(state, None)

        if entry is None or (now - entry.created_at) > OIDC_STATE_TTL_SEC:
            raise OIDCError("Invalid or expired OIDC state")

        discovery = await self._get_discovery()
        token_endpoint = str(discovery.get("token_endpoint") or "").strip()
        jwks_uri = str(discovery.get("jwks_uri") or "").strip()
        if not token_endpoint or not jwks_uri:
            raise OIDCError("OIDC discovery missing token_endpoint or jwks_uri")

        token_req: Dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": entry.redirect_uri,
            "client_id": self.cfg.client_id,
            "code_verifier": entry.verifier,
        }
        if self.cfg.client_secret:
            token_req["client_secret"] = self.cfg.client_secret

        token_resp = await self._post_form(token_endpoint, token_req)
        raw_id_token = token_resp.get("id_token")
        if not isinstance(raw_id_token, str) or not raw_id_token:
            raise OIDCError("OIDC provider did not return an id_token")

        signing_key, alg = await self._resolve_signing_key(jwks_uri, raw_id_token)
        expected_issuer = str(discovery.get("issuer") or self.cfg.issuer_url).rstrip("/")
        try:
            claims: Dict[str, Any] = jwt.decode(
                raw_id_token,
                signing_key,
                algorithms=[alg],
                audience=self.cfg.client_id,
                issuer=expected_issuer,
            )
        except jwt.PyJWTError as exc:
            raise OIDCError(f"OIDC id_token verification failed: {exc}") from exc

        if claims.get("nonce") != entry.nonce:
            raise OIDCError("OIDC nonce mismatch")

        if not _has_non_empty_string_claim(claims, self.cfg.username_claim):
            userinfo_endpoint = str(discovery.get("userinfo_endpoint") or "").strip()
            access_token = token_resp.get("access_token")
            if userinfo_endpoint and isinstance(access_token, str) and access_token:
                try:
                    ui_claims = await self._get_json(
                        userinfo_endpoint,
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                except Exception:
                    ui_claims = {}
                ui_sub = ui_claims.get("sub")
                id_sub = claims.get("sub")
                if isinstance(ui_sub, str) and ui_sub and isinstance(id_sub, str) and id_sub and ui_sub != id_sub:
                    raise OIDCError("OIDC userinfo subject mismatch")
                for k, v in ui_claims.items():
                    if not _has_non_empty_string_claim(claims, k):
                        claims[k] = v

        for key in (self.cfg.username_claim, "preferred_username", "email", "sub"):
            val = claims.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

        raise OIDCError("OIDC token missing username claim")
