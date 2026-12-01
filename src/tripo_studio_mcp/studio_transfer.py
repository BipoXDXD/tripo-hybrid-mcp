"""Explicit, free asset upload/import bridge; no generation or paid export calls."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolDefinition, ToolError, ToolInputError
from tripo_studio_mcp.security import NoRedirectHandler, download_https_file, validate_https_url

_MODEL_EXTS = frozenset({".glb", ".fbx", ".obj", ".stl"})
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_LIMITS = {"model": 100 * 1024 * 1024, "image": 20 * 1024 * 1024}
_OUTPUT_KEYS = {
    "model": frozenset({"model_url", "model", "pbr_model", "base_model"}),
    "image": frozenset({"generated_image_url", "generated_image", "image", "images"}),
}
_REFERENCE = {
    "route": "studio",
    "billing_source": "studio_subscription",
    "cost_reference": {"credits": 0, "scope": "upload and model import only", "account_entitlement_verified": False},
}
_ALLOWED_ARGS = frozenset({"kind", "api_task_id", "file_path", "approved_write", "idempotency_key", "output_key"})


def _text(value: Any, field: str, *, max_length: int = 1024) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > max_length:
        raise ToolInputError(f"{field} must be a nonempty, unpadded string of at most {max_length} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ToolInputError(f"{field} contains control characters")
    return value


def _file_info(path: Path, kind: str) -> tuple[str, str, int]:
    ext = path.suffix.lower()
    if ext not in (_MODEL_EXTS if kind == "model" else _IMAGE_TYPES):
        raise ToolInputError(f"Unsupported {kind} file format")
    if not path.is_file():
        raise ToolInputError("file_path must identify an existing regular file")
    size = path.stat().st_size
    if not 1 <= size <= _LIMITS[kind]:
        raise ToolInputError(f"{kind} file must contain 1 to {_LIMITS[kind]} bytes")
    return ext, "application/octet-stream" if kind == "model" else _IMAGE_TYPES[ext], size


def _studio_payload(client: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Consume MCP structured content without rendering an upload grant or error body."""
    try:
        response = client.call_tool(name, args)
    except Exception:
        raise ToolError(f"Studio {name} did not return a confirmed result") from None
    if not isinstance(response, dict) or response.get("isError"):
        raise ToolError(f"Studio {name} did not return a confirmed result")
    payload = response.get("structuredContent")
    if isinstance(payload, dict):
        return payload
    for item in response.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                payload = json.loads(item.get("text", ""))
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict):
                return payload
    raise ToolError(f"Studio {name} returned no structured JSON object")


def _asset_output(task: Any, task_id: str, kind: str, output_key: str | None) -> tuple[str, str, str]:
    if not isinstance(task, dict) or task.get("status") != "success" or task.get("task_id") != task_id:
        raise ToolError("API source must be an owned, successful task with a matching task_id")
    output = task.get("output")
    if not isinstance(output, dict):
        raise ToolError("Successful API task has no downloadable output")
    candidates: list[tuple[str, str, str]] = []
    allowed = _MODEL_EXTS if kind == "model" else _IMAGE_TYPES
    for key in sorted(_OUTPUT_KEYS[kind]):
        value = output.get(key)
        values = list(enumerate(value)) if isinstance(value, list) else [(None, value)]
        for index, item in values:
            label = key if index is None else f"{key}.{index}"
            if output_key is not None and output_key != label:
                continue
            url = item.get("url") if isinstance(item, dict) else item
            if not isinstance(url, str):
                continue
            ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
            if ext not in allowed:
                # A provider URL without a suffix needs explicit format metadata.
                fmt = item.get("format") if isinstance(item, dict) else None
                declared = "." + fmt.lower().lstrip(".") if isinstance(fmt, str) else ""
                if ext or declared not in allowed:
                    continue
                ext = declared
            candidates.append((url, ext, label))
    if not candidates:
        raise ToolError(f"No supported {kind} output; output_key must name an exact eligible output field")
    if len(candidates) != 1:
        raise ToolInputError("API task has multiple eligible outputs; select one with output_key")
    return candidates[0]


def _grant_headers(grant: dict[str, Any], content_type: str, size: int) -> dict[str, str]:
    raw = grant.get("required_headers")
    if not isinstance(raw, dict):
        raise ToolError("Studio upload grant is missing required_headers")
    headers: dict[str, str] = {}
    seen: set[str] = set()
    for name, value in raw.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", name):
            raise ToolError("Studio upload grant contains an invalid header name")
        lower = name.lower()
        if lower in seen:
            raise ToolError("Studio upload grant contains duplicate headers")
        seen.add(lower)
        if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in value):
            raise ToolError("Studio upload grant contains an invalid header value")
        if lower == "content-type":
            if value != content_type:
                raise ToolError("Studio upload grant content type differs from the declared file type")
        elif lower == "content-length":
            if value != str(size):
                raise ToolError("Studio upload grant content length differs from the declared file size")
        elif lower == "if-none-match":
            if value != "*":
                raise ToolError("Studio upload grant If-None-Match must be exactly *")
        elif lower not in {"content-md5", "digest"} and not lower.startswith(("x-amz-", "x-oss-", "x-goog-")):
            raise ToolError("Studio upload grant requested a disallowed header")
        headers[name] = value
    if "content-type" not in seen:
        headers["Content-Type"] = content_type
    if "content-length" not in seen:
        headers["Content-Length"] = str(size)
    return headers


def _put_grant(
    grant: dict[str, Any], payload: bytes, content_type: str, timeout: float,
    before_send: Callable[[], None],
) -> None:
    """Use an isolated unauthenticated opener and never follow a signed PUT redirect."""
    try:
        url = validate_https_url(grant.get("upload_url"))
    except Exception:
        raise ToolError("Studio upload grant URL failed public HTTPS validation") from None
    headers = _grant_headers(grant, content_type, len(payload))
    request = urllib.request.Request(url, data=payload, headers=headers, method="PUT")
    opener = urllib.request.build_opener(NoRedirectHandler())
    before_send()
    try:
        with opener.open(request, timeout=timeout) as response:
            if not 200 <= response.status < 300:
                raise ToolError("Studio upload did not return a successful HTTP status")
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise ToolError(f"Studio upload failed (HTTP {code}); redirects and automatic retries are disabled") from None
    except ToolError:
        raise
    except Exception:
        raise ToolError("Studio upload outcome is unknown; no automatic retry was attempted") from None


def _safe_remote_result(value: Any) -> Any:
    """Keep the remote import response, removing access-bearing URLs and credentials."""
    if isinstance(value, dict):
        return {
            key: ("[REDACTED]" if any(token in key.lower() for token in ("token", "secret", "authorization", "cookie")) else _safe_remote_result(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_safe_remote_result(item) for item in value]
    if isinstance(value, str) and ("https://" in value or "http://" in value or "Bearer " in value):
        return "[REDACTED_ACCESS_URL]"
    return value


def _save_record(path: Path, value: dict[str, Any], *, exclusive: bool = False) -> None:
    """Persist recovery stages but never grant URLs, provider headers or source URLs."""
    if exclusive:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".transfer-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def build_transfer_tool(api_client: Any, studio_client: Any, config: AppConfig) -> ToolDefinition:
    """Build one explicit transfer tool; merely constructing or planning it does no I/O."""
    lock = threading.Lock()

    def transfer(args: dict[str, Any]) -> dict[str, Any]:
        extra = set(args) - _ALLOWED_ARGS
        if extra:
            raise ToolInputError("Unknown transfer argument")
        kind = args.get("kind")
        if not isinstance(kind, str) or kind not in _LIMITS:
            raise ToolInputError("kind must be image or model")
        if ("api_task_id" in args) == ("file_path" in args):
            raise ToolInputError("Provide exactly one of api_task_id or file_path")
        approved = args.get("approved_write", False)
        if not isinstance(approved, bool):
            raise ToolInputError("approved_write must be a boolean")
        identity = args.get("idempotency_key")
        if identity is not None:
            identity = _text(identity, "idempotency_key", max_length=128)
        output_key = args.get("output_key")
        if output_key is not None:
            output_key = _text(output_key, "output_key", max_length=128)
        source: dict[str, str]
        path: Path | None = None
        if "file_path" in args:
            if output_key is not None:
                raise ToolInputError("output_key applies only to api_task_id sources")
            path = Path(_text(args["file_path"], "file_path", max_length=4096)).expanduser().absolute()
            ext, content_type, size = _file_info(path, kind)
            source = {"file_path": str(path)}
        else:
            task_id = _text(args["api_task_id"], "api_task_id", max_length=128)
            if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
                raise ToolInputError("api_task_id must be an opaque task identifier, not a URL or path")
            source = {"api_task_id": task_id}
            if output_key is not None:
                source["output_key"] = output_key
        plan = {
            **_REFERENCE, "kind": kind, "source": source, "dry_run": not approved,
            "requires_approved_write": True, "requires_model_idempotency_key": kind == "model",
            "steps": ["validate_source", "create_upload_grant", "https_put"] + (["import_model"] if kind == "model" else []),
            "idempotency_scope": "model import only; upload grants and PUTs are never automatically retried",
        }
        if not approved:
            if path is not None:
                plan.update({"format": ext[1:], "content_type": content_type, "size_bytes": size})
            return plan
        if kind == "model" and identity is None:
            raise ToolInputError("An explicit stable idempotency_key is required for approved model transfer")

        with lock:
            state_dir = Path(config.state_dir) / "studio_transfers"
            record_path = state_dir / (hashlib.sha256(identity.encode()).hexdigest() + ".json") if identity is not None else None
            record: dict[str, Any] = {"kind": kind, "source": source, "stage": "prepared", "idempotency_key": identity}
            if record_path is not None and record_path.exists():
                try:
                    existing = json.loads(record_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise ToolError("Transfer recovery record is unreadable; do not repeat writes with a new key until resolved") from None
                if not isinstance(existing, dict) or existing.get("kind") != kind or existing.get("source") != source:
                    raise ToolInputError("idempotency_key is already bound to a different transfer intent")
                record = existing
                if record.get("stage") == "complete":
                    return {**record["result"], "replayed": True}
                if record.get("stage") in {"uploaded", "import_started", "import_unknown"} and kind == "model":
                    return finish_import(record, record_path, plan)
                raise ToolError(f"Transfer previously stopped at stage {record.get('stage', 'unknown')}; no upload was retried. Inspect the existing object before intentionally starting a new transfer")

            temporary_dir: tempfile.TemporaryDirectory[str] | None = None
            try:
                if path is None:
                    try:
                        task = api_client.get_task(source["api_task_id"])
                    except Exception:
                        raise ToolError("API source lookup failed; no Studio write was attempted") from None
                    url, ext, selected_key = _asset_output(task, source["api_task_id"], kind, output_key)
                    # Validate before creating even a local directory; the helper validates again at request time.
                    try:
                        validate_https_url(url)
                    except Exception:
                        raise ToolError("API source output failed public HTTPS validation; no Studio write was attempted") from None
                    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    temporary_dir = tempfile.TemporaryDirectory(prefix="download-", dir=state_dir)
                    path = Path(temporary_dir.name) / ("asset" + ext)
                    try:
                        download_https_file(url, path, max_bytes=min(_LIMITS[kind], config.max_download_bytes), timeout_s=config.timeout_s)
                    except Exception:
                        raise ToolError("API asset download failed; no Studio write was attempted") from None
                    record["selected_output_key"] = selected_key
                    ext, content_type, size = _file_info(path, kind)
                with path.open("rb") as stream:
                    payload = stream.read(_LIMITS[kind] + 1)
                if len(payload) != size or len(payload) > _LIMITS[kind]:
                    raise ToolError("Source file changed size before upload; no Studio write was attempted")
                record.update({"format": ext[1:], "size_bytes": size, "sha256": hashlib.sha256(payload).hexdigest()})
                state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                if record_path is not None:
                    try:
                        _save_record(record_path, record, exclusive=True)
                    except FileExistsError:
                        raise ToolError("Another transfer already claimed this idempotency_key; no upload was attempted") from None
                grant_args = {"size_bytes": size, **({"format": ext[1:]} if kind == "model" else {"content_type": content_type})}
                record["stage"] = "grant_started"
                if record_path is not None:
                    _save_record(record_path, record)
                grant = _studio_payload(studio_client, f"tripo_create_{kind}_upload_grant", grant_args).get("upload_grant")
                if not isinstance(grant, dict):
                    raise ToolError("Studio returned no upload_grant")
                object_key = _text(grant.get("object_key"), "upload_grant.object_key")
                if "http://" in object_key or "https://" in object_key:
                    raise ToolError("Studio returned a URL instead of an opaque object key")
                record.update({"stage": "grant_received", "object_key": object_key})
                if record_path is not None:
                    _save_record(record_path, record)

                def before_send() -> None:
                    record["stage"] = "upload_started"
                    if record_path is not None:
                        _save_record(record_path, record)

                _put_grant(grant, payload, content_type, config.timeout_s, before_send)
                record["stage"] = "uploaded"
                if record_path is not None:
                    _save_record(record_path, record)
                if kind == "model":
                    return finish_import(record, record_path, plan)
                result = {**plan, "stage": "complete", "uploaded": True, "image_key": object_key, "resource_key": object_key,
                          "size_bytes": size, "sha256": record["sha256"], "image_asset_created": False}
                record.update({"stage": "complete", "result": result})
                if record_path is not None:
                    _save_record(record_path, record)
                return result
            except Exception as exc:
                if record.get("stage") in {"grant_started", "grant_received", "upload_started", "uploaded"}:
                    stage = record["stage"]
                    recovery = {"stage": stage, "object_key": record.get("object_key"), "idempotency_key": identity}
                    # Exceptions can contain signed URLs, API keys, or OAuth tokens. Never interpolate them.
                    raise ToolError("Transfer stopped; no automatic write retry. Recovery: " + json.dumps(recovery, sort_keys=True)) from None
                if isinstance(exc, ToolError):
                    raise
                raise ToolError("Transfer source preparation failed; no Studio write was attempted") from None
            finally:
                if temporary_dir is not None:
                    temporary_dir.cleanup()

    def finish_import(record: dict[str, Any], path: Path | None, plan: dict[str, Any]) -> dict[str, Any]:
        record["stage"] = "import_started"
        if path is not None:
            _save_record(path, record)
        try:
            remote = _studio_payload(studio_client, "tripo_import_model", {
                "resource_key": record["object_key"], "idempotency_key": record["idempotency_key"],
            })
            task = remote.get("task")
            if not isinstance(task, dict) or not isinstance(task.get("task_id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task["task_id"]):
                raise ToolError("Studio import returned no task_id")
            remote = _safe_remote_result(remote)
            result = {**plan, "stage": "complete", "uploaded": True, "resource_key": record["object_key"],
                      "idempotency_key": record["idempotency_key"], "import_submitted": True,
                      "task_id": task["task_id"], "task": remote["task"], "remote_result": remote,
                      "size_bytes": record["size_bytes"], "sha256": record["sha256"],
                      "next_step": "Query tripo_studio_get_model_task with task_id; this tool does not poll or assert import success"}
            record.update({"stage": "complete", "result": result})
            if path is not None:
                _save_record(path, record)
            return result
        except Exception:
            record["stage"] = "import_unknown"
            if path is not None:
                _save_record(path, record)
            recovery = {"stage": "import_unknown", "resource_key": record["object_key"], "idempotency_key": record["idempotency_key"]}
            raise ToolError("Model was uploaded; import outcome is unknown. Repeat this exact approved transfer with the same idempotency_key to recover import without uploading again. Recovery: " + json.dumps(recovery, sort_keys=True)) from None

    return ToolDefinition(
        name="tripo_transfer_to_studio",
        description="Explicit free API/local asset transfer into personal Studio. Defaults to an offline plan; approved_write=true uploads existing bytes only. Model import requires a stable idempotency_key and returns an asynchronous Studio task without polling. Upload/import base credit reference is 0; membership/quota can still apply. No paid processing or exports are invoked.",
        input_schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "kind": {"type": "string", "enum": ["image", "model"]},
                "api_task_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "file_path": {"type": "string", "minLength": 1},
                "approved_write": {"type": "boolean", "default": False},
                "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                "output_key": {"type": "string", "description": "Exact eligible API output key, e.g. model_url or images.0; required when several outputs match."},
            },
            "required": ["kind"],
            "oneOf": [{"required": ["api_task_id"], "not": {"required": ["file_path"]}}, {"required": ["file_path"], "not": {"required": ["api_task_id"]}}],
        },
        handler=transfer,
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    )
