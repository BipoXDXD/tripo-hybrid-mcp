"""Runtime configuration and credential resolution for Tripo Studio MCP."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Mapping

from tripo_studio_mcp.protocol import ToolError
from tripo_studio_mcp.security import validate_https_url

REGION_BASE_URLS: dict[str, str] = {
    "ov": "https://openapi.tripo3d.ai",
    "cn": "https://openapi.tripo3d.com",
}
DEFAULT_REGION = "ov"
DEFAULT_KEYCHAIN_SERVICE = "tripo-api-key"
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_POLL_INTERVAL_S = 3.0
DEFAULT_POLL_TIMEOUT_S = 600.0
DEFAULT_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


def _parse_bool_env(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_positive_float(raw: str | None, default: float, name: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ToolError(f"{name} must be a positive number (got {raw!r})") from exc
    if not math.isfinite(value) or value <= 0:
        raise ToolError(f"{name} must be a finite positive number (got {raw!r})")
    return value


def _default_state_dir(env: Mapping[str, str]) -> Path:
    explicit = env.get("TRIPO_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = env.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "tripo-studio-mcp"
    return Path.home() / ".local" / "share" / "tripo-studio-mcp"


def _read_macos_keychain(service: str, account: str | None = None) -> str | None:
    """Read a generic password from the macOS Keychain via /usr/bin/security."""
    if sys.platform != "darwin":
        return None
    cmd = ["/usr/bin/security", "find-generic-password", "-s", service]
    if account:
        cmd.extend(["-a", account])
    cmd.append("-w")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    token = proc.stdout.strip()
    return token or None


@dataclass(frozen=True)
class AppConfig:
    """Immutable configuration snapshot for a Tripo Studio MCP server instance."""

    region: str = DEFAULT_REGION
    base_url: str = REGION_BASE_URLS[DEFAULT_REGION]
    custom_base_url: bool = False
    api_key_env: str | None = None
    keychain_service: str = DEFAULT_KEYCHAIN_SERVICE
    keychain_account: str | None = None
    keychain_only: bool = False
    output_dir: Path = Path("tripo_outputs")
    state_dir: Path = Path.home() / ".local" / "share" / "tripo-studio-mcp"
    timeout_s: float = DEFAULT_TIMEOUT_S
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        region_override: str | None = None,
        output_dir_override: str | None = None,
    ) -> AppConfig:
        source = os.environ if env is None else env

        raw_region = (region_override or source.get("TRIPO_REGION") or DEFAULT_REGION).strip().lower()
        if raw_region not in REGION_BASE_URLS:
            raise ToolError(
                f"Invalid TRIPO_REGION {raw_region!r}; expected one of: {', '.join(sorted(REGION_BASE_URLS))}"
            )

        raw_base_url = source.get("TRIPO_BASE_URL", "").strip()
        if raw_base_url:
            validated = validate_https_url(raw_base_url).rstrip("/")
            base_url = validated
            custom_base_url = True
        else:
            base_url = REGION_BASE_URLS[raw_region]
            custom_base_url = False

        keychain_only = _parse_bool_env(source.get("TRIPO_KEYCHAIN_ONLY"))
        keychain_service = (source.get("TRIPO_KEYCHAIN_SERVICE") or DEFAULT_KEYCHAIN_SERVICE).strip()
        if not keychain_service:
            keychain_service = DEFAULT_KEYCHAIN_SERVICE
        raw_account = source.get("TRIPO_KEYCHAIN_ACCOUNT", "").strip()
        keychain_account = raw_account or None

        raw_key = source.get("TRIPO_API_KEY", "").strip()
        api_key_env = None if keychain_only else (raw_key or None)

        raw_output = output_dir_override or source.get("TRIPO_OUTPUT_DIR", "").strip()
        output_dir = Path(raw_output).expanduser() if raw_output else Path.cwd() / "tripo_outputs"

        state_dir = _default_state_dir(source)
        timeout_s = _parse_positive_float(source.get("TRIPO_TIMEOUT_S"), DEFAULT_TIMEOUT_S, "TRIPO_TIMEOUT_S")
        poll_interval_s = _parse_positive_float(
            source.get("TRIPO_POLL_INTERVAL_S"), DEFAULT_POLL_INTERVAL_S, "TRIPO_POLL_INTERVAL_S"
        )
        poll_timeout_s = _parse_positive_float(
            source.get("TRIPO_POLL_TIMEOUT_S"), DEFAULT_POLL_TIMEOUT_S, "TRIPO_POLL_TIMEOUT_S"
        )
        max_download_mb = _parse_positive_float(
            source.get("TRIPO_MAX_DOWNLOAD_MB"),
            DEFAULT_MAX_DOWNLOAD_BYTES / (1024 * 1024),
            "TRIPO_MAX_DOWNLOAD_MB",
        )
        max_download_bytes = int(max_download_mb * 1024 * 1024)

        return cls(
            region=raw_region,
            base_url=base_url,
            custom_base_url=custom_base_url,
            api_key_env=api_key_env,
            keychain_service=keychain_service,
            keychain_account=keychain_account,
            keychain_only=keychain_only,
            output_dir=output_dir,
            state_dir=state_dir,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            poll_timeout_s=poll_timeout_s,
            max_download_bytes=max_download_bytes,
        )

    def resolve_api_key(self) -> str:
        """Resolve the Tripo API key from env (unless keychain_only) or macOS Keychain."""
        if not self.keychain_only and self.api_key_env:
            return self.api_key_env

        keychain_token = _read_macos_keychain(self.keychain_service, self.keychain_account)
        if keychain_token:
            return keychain_token

        if self.keychain_only:
            raise ToolError(
                f"TRIPO_KEYCHAIN_ONLY is enabled, but no key was found in macOS Keychain "
                f"service {self.keychain_service!r}. Add it with: "
                f"security add-generic-password -a \"$USER\" -s \"{self.keychain_service}\" -w \"<API_KEY>\" -U"
            )
        raise ToolError(
            "Tripo API key not configured. Set TRIPO_API_KEY in your MCP server environment "
            f"or store it in macOS Keychain under service {self.keychain_service!r}."
        )

    def known_secrets(self) -> tuple[str, ...]:
        """Return any already-loaded in-memory secret values for defensive redaction."""
        if self.api_key_env:
            return (self.api_key_env,)
        return ()
