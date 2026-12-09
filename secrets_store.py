from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from typing import Any


class OpenBaoError(RuntimeError):
    """Raised when OpenBao authentication or secret retrieval fails."""


class OpenBaoClient:
    """Minimal OpenBao KV v2 client supporting both AppRole and Token auth.

    Environment variables:
      BAO_ADDR          - Base URL, e.g. https://openbao.lan:8200
      BAO_TOKEN         - Static/service token (optional if AppRole is set)
      BAO_ROLE_ID       - AppRole role_id (optional if BAO_TOKEN is set)
      BAO_SECRET_ID     - AppRole secret_id (required with BAO_ROLE_ID)
      BAO_APPROLE_MOUNT - Auth mount name (default: approle)
      BAO_KV_MOUNT      - KV v2 mount name (default: secret)
      BAO_SECRET_PATH   - Secret path inside mount (default: grade-tracker/ic)
      BAO_NAMESPACE     - Optional OpenBao namespace
      BAO_TLS_VERIFY    - "true", "false", or path to CA bundle (default: true)
    """

    def __init__(
        self,
        addr: str | None = None,
        *,
        token: str | None = None,
        role_id: str | None = None,
        secret_id: str | None = None,
        approle_mount: str | None = None,
        kv_mount: str | None = None,
        secret_path: str | None = None,
        namespace: str | None = None,
        tls_verify: str | bool | None = None,
        timeout: int = 15,
    ) -> None:
        self.addr = (addr or os.environ.get("BAO_ADDR") or os.environ.get("VAULT_ADDR") or "").rstrip("/")
        self._static_token = (token or os.environ.get("BAO_TOKEN") or os.environ.get("VAULT_TOKEN") or "").strip()
        self.role_id = (role_id or os.environ.get("BAO_ROLE_ID") or "").strip()
        self.secret_id = (secret_id or os.environ.get("BAO_SECRET_ID") or "").strip()
        self.approle_mount = (approle_mount or os.environ.get("BAO_APPROLE_MOUNT") or "approle").strip("/")
        self.kv_mount = (kv_mount or os.environ.get("BAO_KV_MOUNT") or "kv").strip("/")
        self.secret_path = (secret_path or os.environ.get("BAO_SECRET_PATH") or "apps/grade-tracker").strip("/")
        self.namespace = (namespace or os.environ.get("BAO_NAMESPACE") or "").strip()
        self.timeout = timeout
        self._ssl_context = self._build_ssl_context(tls_verify)
        self._cached_token: str = ""
        self._token_expires_at: float = 0.0

    @staticmethod
    def _build_ssl_context(tls_verify: str | bool | None) -> ssl.SSLContext | None:
        raw = tls_verify if tls_verify is not None else os.environ.get("BAO_TLS_VERIFY", "true")
        if isinstance(raw, bool):
            if raw:
                return ssl.create_default_context()
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        text = str(raw).strip()
        if text.lower() in {"0", "false", "no", "off"}:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        if text.lower() in {"", "1", "true", "yes", "on"}:
            return ssl.create_default_context()
        return ssl.create_default_context(cafile=text)

    def is_configured(self) -> bool:
        has_auth = bool(self._static_token or (self.role_id and self.secret_id))
        return bool(self.addr and has_auth)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        token: str = "",
    ) -> dict[str, Any]:
        if not self.addr:
            raise OpenBaoError("BAO_ADDR is not configured.")
        url = f"{self.addr}/{path.lstrip('/')}"
        headers = {"Accept": "application/json"}
        if token:
            headers["X-Vault-Token"] = token
        if self.namespace:
            headers["X-Vault-Namespace"] = self.namespace
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_context) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise OpenBaoError(f"OpenBao HTTP {exc.code} on {path}: {detail}") from exc
        except Exception as exc:
            raise OpenBaoError(f"OpenBao request failed on {path}: {exc}") from exc

    def _authenticate(self, *, force_refresh: bool = False) -> str:
        if self.role_id and self.secret_id:
            now = time.time()
            if not force_refresh and self._cached_token and now < self._token_expires_at:
                return self._cached_token
            payload = self._request_json(
                "POST",
                f"v1/auth/{self.approle_mount}/login",
                body={"role_id": self.role_id, "secret_id": self.secret_id},
            )
            auth = payload.get("auth") or {}
            client_token = str(auth.get("client_token") or "").strip()
            if not client_token:
                raise OpenBaoError("OpenBao AppRole login returned no client_token.")
            lease = int(auth.get("lease_duration") or 3600)
            self._cached_token = client_token
            self._token_expires_at = now + max(30, lease - 60)
            return client_token

        if self._static_token:
            return self._static_token

        raise OpenBaoError("No OpenBao credentials configured (set BAO_ROLE_ID+BAO_SECRET_ID or BAO_TOKEN).")

    def read_secret(self, path: str | None = None) -> dict[str, Any]:
        target_path = (path or self.secret_path).strip("/")
        api_path = f"v1/{self.kv_mount}/data/{target_path}"
        token = self._authenticate()
        try:
            payload = self._request_json("GET", api_path, token=token)
        except OpenBaoError as exc:
            if "HTTP 403" in str(exc) and self.role_id and self.secret_id:
                token = self._authenticate(force_refresh=True)
                payload = self._request_json("GET", api_path, token=token)
            else:
                raise
        data_wrapper = payload.get("data") or {}
        secret_data = data_wrapper.get("data") if isinstance(data_wrapper, dict) else {}
        return secret_data if isinstance(secret_data, dict) else {}

    def write_secret(self, secret: dict[str, Any], path: str | None = None) -> dict[str, Any]:
        target_path = (path or self.secret_path).strip("/")
        api_path = f"v1/{self.kv_mount}/data/{target_path}"
        token = self._authenticate()
        try:
            return self._request_json("POST", api_path, body={"data": secret}, token=token)
        except OpenBaoError as exc:
            if "HTTP 403" in str(exc) and self.role_id and self.secret_id:
                token = self._authenticate(force_refresh=True)
                return self._request_json("POST", api_path, body={"data": secret}, token=token)
            raise


def get_openbao_client() -> OpenBaoClient:
    return OpenBaoClient()


def get_ic_credentials() -> dict[str, str] | None:
    """Return Infinite Campus credentials from OpenBao if configured.

    Never writes credentials to disk or logs them.
    """
    client = get_openbao_client()
    if not client.is_configured():
        return None
    secret = client.read_secret()
    username = str(secret.get("ic_username") or secret.get("username") or "").strip()
    password = str(secret.get("ic_password") or secret.get("password") or "")
    if not username or not password:
        raise OpenBaoError(
            f"OpenBao secret at {client.kv_mount}/{client.secret_path} is missing ic_username/ic_password."
        )
    result = {"username": username, "password": password}
    portal_url = str(secret.get("ic_portal_url") or secret.get("portal_url") or "").strip()
    if portal_url:
        result["portal_url"] = portal_url
    return result
