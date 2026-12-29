from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    # None only in explicit anonymous mode; the API must reject requests whenever it is set
    # and the header does not match.
    allowed_principal_id: str | None
    file_cap_bytes: int
    job_folder_cap_bytes: int
    job_timeout_seconds: int
    file_lifetime_seconds: int
    max_height: int
    mp3_bitrate_kbps: int
    data_dir: Path


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ConfigError(f"{name} must be a whole number greater than zero") from None
    if value <= 0:
        raise ConfigError(f"{name} must be a whole number greater than zero")
    return value


def load_settings(env: Mapping[str, str]) -> Settings:
    principal = env.get("ALLOWED_PRINCIPAL_ID", "").strip() or None
    anonymous = env.get("ALLOW_ANONYMOUS", "").strip().lower() == "true"
    if principal is None and not anonymous:
        raise ConfigError("Set ALLOWED_PRINCIPAL_ID, or ALLOW_ANONYMOUS=true for local use")

    return Settings(
        allowed_principal_id=principal,
        file_cap_bytes=_positive_int(env, "MAX_FILE_BYTES", 1_500_000_000),
        job_folder_cap_bytes=_positive_int(env, "MAX_JOB_FOLDER_BYTES", 3_200_000_000),
        job_timeout_seconds=_positive_int(env, "JOB_TIMEOUT_SECONDS", 60 * 60),
        file_lifetime_seconds=_positive_int(env, "FILE_LIFETIME_SECONDS", 60 * 60),
        max_height=_positive_int(env, "MAX_HEIGHT", 1080),
        mp3_bitrate_kbps=_positive_int(env, "MP3_BITRATE_KBPS", 192),
        data_dir=Path(env.get("DATA_DIR", "").strip() or "/data"),
    )
