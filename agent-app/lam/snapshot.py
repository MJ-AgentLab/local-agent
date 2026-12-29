"""Identify the working copy used for the Windows Dev image (no Git credentials)."""
import hashlib
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "agent-app"


def manifest():
    paths = [
        ROOT / name for name in (
            ".github/workflows/docs.yml", "README.md", "AGENTS.md", "docs/CONSTITUTION.md",
            "docs/PROJECT.md", "plans/LAM-mvp/INTENT.md", "scripts/check-docs.mjs",
        )
    ]
    paths.extend(APP / name for name in (
        ".dockerignore", "Dockerfile", "compose.yaml", "dev.local.json", "dev.ssh.json", "mock.env.example",
        "prepare_wheels.py", "pyproject.toml", "uv.lock", "quality/U3-v0.2.1.md",
    ))
    paths.extend((APP / "lam").glob("*.py"))
    paths.extend((APP / "tests").glob("*.py"))
    return "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(ROOT).as_posix()}\n"
        for path in sorted(paths, key=lambda p: p.as_posix())
    ).encode("utf-8")


def source_id():
    return hashlib.sha256(manifest()).hexdigest()


if __name__ == "__main__":
    if sys.argv[1:] == ["--manifest"]:
        sys.stdout.buffer.write(manifest())
    else:
        print(source_id())
