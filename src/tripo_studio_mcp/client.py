"""Stdlib-only HTTP client for the Tripo V3 OpenAPI with strict auth, redirect, and retry rules."""

from __future__ import annotations

import json
import math
from pathlib import Path
import secrets
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from tripo_studio_mcp import __version__
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolError
from tripo_studio_mcp.security import (
    NoRedirectHandler,
    redact_secrets,
    safe_filename_stem,
    validate_https_url,
)
from tripo_studio_mcp.validators import (
    MAX_DIRECT_MODEL_UPLOAD_BYTES,
    validate_local_upload_file,
)

_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".fbx": "application/octet-stream",
    ".obj": "text/plain",
    ".stl": "model/stl",
    ".usdz": "model/vnd.usdz+zip",
    ".ply": "application/octet-stream",
    ".3mf": "model/3mf",
}

_MAX_READ_RETRIES = 3
_MAX_RETRY_SLEEP_S = 60.0
_DEFAULT_RETRY_SLEEP_S = 1.0


class TripoApiError(ToolError):
    """Structured error returned by the Tripo V3 OpenAPI."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        api_code: int | None = None,
        suggestion: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.api_code = api_code
        self.suggestion = suggestion
        self.request_id = request_id


def _encode_multipart_file(path: Path, field_name: str = "file") -> tuple[bytes, str]:
    """Encode a single local file as multipart/form-data without third-party libraries."""
    boundary = f"----TripoStudioMCP{secrets.token_hex(16)}"
    ext = path.suffix.lower()
    safe_name = f"{safe_filename_stem(path.stem, fallback='upload')}{ext}"
    content_type = _MIME_BY_EXT.get(ext, "application/octet-stream")
    file_bytes = path.read_bytes()

    preamble = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    epilogue = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return preamble + file_bytes + epilogue, f"multipart/form-data; boundary={boundary}"


def _compute_rate_limit_delay(headers: Any, *, now_ts: float) -> float:
    """Compute wait duration in seconds from Retry-After or X-RateLimit-Reset."""
    if headers is not None:
        retry_after = headers.get("Retry-After")
        if retry_after is not None:
            try:
                seconds = float(str(retry_after).strip())
                if math.isfinite(seconds) and seconds >= 0:
                    return min(seconds, _MAX_RETRY_SLEEP_S)
            except ValueError:
                pass

        reset_hdr = headers.get("X-RateLimit-Reset")
        if reset_hdr is not None:
            try:
                reset_ts = float(str(reset_hdr).strip())
                if math.isfinite(reset_ts):
                    delta = max(0.0, reset_ts - now_ts)
                    return min(delta, _MAX_RETRY_SLEEP_S)
            except ValueError:
                pass

    return _DEFAULT_RETRY_SLEEP_S


class TripoClient:
    """HTTP client for Tripo V3 OpenAPI.

    Security & billing invariants:
      - Always uses NoRedirectHandler so Authorization is never forwarded across redirects.
      - Presigned PUT uploads validate the target URL and NEVER include Authorization.
      - HTTP 429 retries are strictly restricted to idempotent read endpoints.
      - Secrets are always redacted from raised error messages.
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        opener: urllib.request.OpenerDirector | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._config = config
        self._opener = opener if opener is not None else urllib.request.build_opener(NoRedirectHandler())
        self._sleep = sleep_fn
        self._time = time_fn
        self._cached_secrets: set[str] = set(config.known_secrets())

    @property
    def config(self) -> AppConfig:
        return self._config

    def redact(self, text: str) -> str:
        return redact_secrets(text, self._cached_secrets)

    def _get_api_key(self) -> str:
        key = self._config.resolve_api_key()
        self._cached_secrets.add(key)
        return key

    def _build_url(self, endpoint: str, query: dict[str, Any] | None = None) -> str:
        if not endpoint.startswith("/v3/"):
            raise ToolError(f"Invalid Tripo V3 endpoint path: {endpoint!r}")
        url = f"{self._config.base_url}{endpoint}"
        if query:
            encoded = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            if encoded:
                url = f"{url}?{encoded}"
        return url

    def _parse_envelope(self, raw_bytes: bytes, *, http_status: int) -> Any:
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            snippet = self.redact(raw_bytes[:200].decode("utf-8", errors="replace"))
            raise TripoApiError(
                f"Tripo V3 returned non-JSON response (HTTP {http_status}): {snippet}",
                http_status=http_status,
            ) from exc

        if not isinstance(decoded, dict) or "code" not in decoded:
            raise TripoApiError(
                f"Unexpected Tripo V3 response envelope (HTTP {http_status})",
                http_status=http_status,
            )

        code = decoded.get("code")
        if code == 0:
            return decoded.get("data")

        msg = self.redact(str(decoded.get("message") or "Tripo V3 API error"))
        suggestion = decoded.get("suggestion")
        suggestion_str = self.redact(str(suggestion)) if suggestion else None
        request_id = decoded.get("request_id")
        request_id_str = str(request_id) if request_id else None

        parts = [f"Tripo V3 error (code={code}, HTTP {http_status}): {msg}"]
        if suggestion_str:
            parts.append(f"Suggestion: {suggestion_str}")
        if request_id_str:
            parts.append(f"request_id={request_id_str}")

        raise TripoApiError(
            " | ".join(parts),
            http_status=http_status,
            api_code=code if isinstance(code, int) else None,
            suggestion=suggestion_str,
            request_id=request_id_str,
        )

    def request_json(
        self,
        method: str,
        endpoint: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        idempotent_read: bool = False,
    ) -> Any:
        """Send an authenticated JSON request to the Tripo V3 OpenAPI."""
        api_key = self._get_api_key()
        url = self._build_url(endpoint, query=query)
        payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": f"tripo-studio-mcp/{__version__}",
        }
        if payload_bytes is not None:
            headers["Content-Type"] = "application/json"

        return self._execute_openapi_request(
            method=method,
            url=url,
            data=payload_bytes,
            headers=headers,
            idempotent_read=idempotent_read,
        )

    def _execute_openapi_request(
        self,
        *,
        method: str,
        url: str,
        data: bytes | None,
        headers: dict[str, str],
        idempotent_read: bool,
    ) -> Any:
        attempts = 0
        while True:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=self._config.timeout_s) as resp:
                    status = getattr(resp, "status", 200)
                    raw = resp.read()
                return self._parse_envelope(raw, http_status=status)
            except urllib.error.HTTPError as exc:
                try:
                    status = exc.code
                    err_headers = exc.headers
                    raw_body = exc.read() if exc.fp is not None else b""
                finally:
                    exc.close()

                if 300 <= status < 400:
                    raise ToolError(
                        f"Blocked HTTP {status} redirect on authenticated Tripo V3 request to {url}"
                    ) from exc

                if status == 429 and idempotent_read and attempts < _MAX_READ_RETRIES:
                    delay = _compute_rate_limit_delay(err_headers, now_ts=self._time())
                    attempts += 1
                    self._sleep(delay)
                    continue

                if raw_body:
                    # Parse structured Tripo envelope error if present
                    self._parse_envelope(raw_body, http_status=status)

                raise TripoApiError(
                    self.redact(f"Tripo V3 HTTP {status} error on {method} {url}"),
                    http_status=status,
                ) from exc
            except urllib.error.URLError as exc:
                raise ToolError(
                    self.redact(f"Network error calling Tripo V3 ({method} {url}): {exc.reason}")
                ) from exc

    # --- Free Account & Task Read Endpoints (idempotent_read=True) ---

    def get_balance(self) -> Any:
        return self.request_json("GET", "/v3/account/balance", idempotent_read=True)

    def get_usage(self) -> Any:
        return self.request_json("GET", "/v3/account/usage", idempotent_read=True)

    def get_task(self, task_id: str, *, step: bool = False) -> Any:
        safe_id = urllib.parse.quote(task_id, safe="")
        query = {"step": "1"} if step else None
        return self.request_json("GET", f"/v3/tasks/{safe_id}", query=query, idempotent_read=True)

    def list_tasks(self, task_ids: list[str]) -> Any:
        return self.request_json("POST", "/v3/tasks/list", body={"task_ids": task_ids}, idempotent_read=True)

    # --- Free Upload & Import Endpoints (mutating: idempotent_read=False) ---

    def upload_file_direct(self, file_path: Path) -> dict[str, Any]:
        """Upload a file via multipart/form-data to POST /v3/files."""
        api_key = self._get_api_key()
        body, content_type = _encode_multipart_file(file_path, field_name="file")
        url = self._build_url("/v3/files")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": content_type,
            "User-Agent": f"tripo-studio-mcp/{__version__}",
        }
        data = self._execute_openapi_request(
            method="POST",
            url=url,
            data=body,
            headers=headers,
            idempotent_read=False,
        )
        if not isinstance(data, dict):
            raise TripoApiError("Unexpected response from POST /v3/files")
        return data

    def upload_file_presigned(self, file_path: Path, fmt: str) -> dict[str, Any]:
        """Upload a .gltf or >60MB model via POST /v3/files/presign + unauthenticated PUT."""
        presign_data = self.request_json(
            "POST",
            "/v3/files/presign",
            body={"format": fmt},
            idempotent_read=False,
        )
        if not isinstance(presign_data, dict):
            raise TripoApiError("Unexpected response from POST /v3/files/presign")

        presigned_url = presign_data.get("presigned_url")
        file_token = presign_data.get("file_token")
        if not isinstance(presigned_url, str) or not presigned_url.strip():
            raise TripoApiError("POST /v3/files/presign did not return a presigned_url")
        if not isinstance(file_token, str) or not file_token.strip():
            raise TripoApiError("POST /v3/files/presign did not return a file_token")

        validated_put_url = validate_https_url(presigned_url)
        raw_bytes = file_path.read_bytes()

        # CRITICAL: NEVER send Authorization header to presigned storage PUT
        put_headers = {
            "Content-Type": "application/octet-stream",
            "User-Agent": f"tripo-studio-mcp/{__version__}",
        }
        req = urllib.request.Request(validated_put_url, data=raw_bytes, headers=put_headers, method="PUT")
        try:
            with self._opener.open(req, timeout=max(self._config.timeout_s, 120.0)) as resp:
                status = getattr(resp, "status", 200)
                resp.read()
        except urllib.error.HTTPError as exc:
            try:
                status = exc.code
            finally:
                exc.close()
            if 300 <= status < 400:
                raise ToolError(f"Blocked HTTP {status} redirect during presigned PUT upload") from exc
            raise TripoApiError(
                self.redact(f"Presigned PUT upload failed with HTTP {status}"),
                http_status=status,
            ) from exc
        except urllib.error.URLError as exc:
            raise ToolError(self.redact(f"Network error during presigned PUT upload: {exc.reason}")) from exc

        if not (200 <= status < 300):
            raise TripoApiError(f"Presigned PUT upload failed with HTTP {status}", http_status=status)

        return {
            "file_token": file_token,
            "upload_method": "presigned_put",
            "format": fmt,
            "size_bytes": len(raw_bytes),
        }

    def upload_image(self, file_path: str) -> dict[str, Any]:
        resolved, ext, size = validate_local_upload_file(file_path, kind="image")
        data = self.upload_file_direct(resolved)
        token = data.get("file_token") or data.get("image_token")
        return {
            **data,
            "file_token": token,
            "upload_method": "multipart",
            "format": ext.lstrip("."),
            "size_bytes": size,
            "file_path": str(resolved),
        }

    def upload_model(self, file_path: str) -> dict[str, Any]:
        resolved, ext, size = validate_local_upload_file(file_path, kind="model")
        fmt = ext.lstrip(".")
        use_presign = (ext == ".gltf") or (size > MAX_DIRECT_MODEL_UPLOAD_BYTES)
        if use_presign:
            result = self.upload_file_presigned(resolved, fmt)
            return {**result, "file_path": str(resolved)}
        data = self.upload_file_direct(resolved)
        return {
            **data,
            "upload_method": "multipart",
            "format": fmt,
            "size_bytes": size,
            "file_path": str(resolved),
        }

    def post_operation(self, endpoint: str, payload: dict[str, Any]) -> Any:
        """Send a mutating/paid POST request (never auto-retried)."""
        from .wire import to_wire_payload
        return self.request_json("POST", endpoint, body=to_wire_payload(endpoint, payload), idempotent_read=False)
