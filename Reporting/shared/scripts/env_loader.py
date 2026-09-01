from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                values[key] = value
    except OSError:
        return {}
    return values


def candidate_env_paths(start: Path) -> list[Path]:
    resolved = start.resolve()
    candidates: list[Path] = []

    explicit = os.environ.get("REPORTING_ENV_FILE", "").strip()
    if explicit:
        explicit_path = Path(explicit).expanduser()
        if explicit_path.is_file():
            candidates.append(explicit_path.resolve())

    for directory in [resolved, *resolved.parents]:
        env_path = directory / ".env"
        if env_path.is_file() and env_path not in candidates:
            candidates.append(env_path)

    for directory in [resolved, *resolved.parents]:
        if not directory.name.endswith(".worktrees"):
            continue
        canonical_repo_dir = directory.with_name(directory.name[: -len(".worktrees")])
        for env_path in (
            canonical_repo_dir / ".env",
            canonical_repo_dir / "Reporting" / ".env",
        ):
            if env_path.is_file() and env_path not in candidates:
                candidates.append(env_path)
        break

    return candidates


def find_env_value(key: str, start: Path) -> Optional[str]:
    direct = os.environ.get(key, "").strip()
    if direct:
        return direct
    for env_path in candidate_env_paths(start):
        value = _parse_env_file(env_path).get(key, "").strip()
        if value:
            return value
    return None


def load_env_vars(start: Path, overwrite: bool = False) -> None:
    for env_path in candidate_env_paths(start):
        for key, value in _parse_env_file(env_path).items():
            if overwrite or key not in os.environ:
                os.environ[key] = value
