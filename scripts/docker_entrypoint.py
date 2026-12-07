"""Container entrypoint that seeds default skills into persistent storage and runs Uvicorn."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

SKILLS_SEED_DIR = Path("/app/skills_seed")


def seed_missing_skills(seed_dir: Path, target_dir: Path) -> None:
    """Copy bundled skill files to target_dir without overwriting existing user edits."""
    if not seed_dir.exists():
        return
    for source_path in seed_dir.rglob("*"):
        if not source_path.is_file():
            continue
        relative_path = source_path.relative_to(seed_dir)
        destination_path = target_dir / relative_path
        if destination_path.exists():
            continue
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, destination_path)


def main() -> None:
    """Prepare persistent directories, seed bundled skills, and exec Uvicorn."""
    data_dir = Path(os.environ.get("DATA_DIR", "/app/data"))
    skills_dir = Path(os.environ.get("SKILLS_DIR", "/app/skills"))
    api_host = os.environ.get("API_HOST", "0.0.0.0")
    api_port = os.environ.get("API_PORT", "8000")

    data_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)
    seed_missing_skills(SKILLS_SEED_DIR, skills_dir)

    os.execvp(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.api:app",
            "--host",
            api_host,
            "--port",
            api_port,
            "--proxy-headers",
            "--forwarded-allow-ips",
            "*",
        ],
    )


if __name__ == "__main__":
    main()
