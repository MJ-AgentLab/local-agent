"""Stage the frozen Linux runtime wheels for a network-isolated Dev build."""
import argparse
from hashlib import sha256
from pathlib import Path
import subprocess
import tomllib
from urllib.request import urlopen

from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

APP = Path(__file__).resolve().parent


def runtime():
    subprocess.run(["uv", "lock", "--offline", "--check"], cwd=APP, check=True)
    result = subprocess.run(
        ["uv", "export", "--offline", "--frozen", "--no-dev", "--no-emit-project",
         "--no-header", "--no-annotate", "--no-hashes"],
        cwd=APP, check=True, capture_output=True, text=True,
    )
    target = dict(sys_platform="linux", platform_system="Linux", platform_machine="x86_64",
                  os_name="posix", python_version="3.12", python_full_version="3.12.13")
    for line in result.stdout.splitlines():
        if line.strip():
            req = Requirement(line)
            if req.marker is None or req.marker.evaluate(target):
                yield req


def prepare(directory):
    directory = directory.resolve()
    if directory.is_relative_to(APP):
        raise ValueError("Use a separate build directory outside the app")
    directory.mkdir(parents=True, exist_ok=True)
    # CPython 3.12 on Debian bookworm (glibc 2.36), not the host's Windows tags.
    platforms = [f"manylinux_2_{v}_x86_64" for v in range(36, 16, -1)] + ["manylinux2014_x86_64"]
    tags = list(cpython_tags((3, 12), abis=["cp312"], platforms=platforms))
    tags.extend(compatible_tags((3, 12), interpreter="cp312", platforms=platforms))
    ranks = {tag: rank for rank, tag in reversed(list(enumerate(tags)))}
    packages = tomllib.loads((APP / "uv.lock").read_text(encoding="utf-8"))["package"]
    locked = {p["name"]: p for p in packages}
    files, lines = {}, []
    for req in runtime():
        entry = locked[canonicalize_name(req.name)]
        choices = []
        for wheel in entry["wheels"]:
            url = wheel["url"]
            if not url.startswith("https://files.pythonhosted.org/"):
                raise ValueError("Unexpected package source")
            filename = url.rsplit("/", 1)[1]
            name, version, _, supported = parse_wheel_filename(filename)
            if name == entry["name"] and version in req.specifier:
                choices.extend((ranks[tag], filename, wheel) for tag in supported if tag in ranks)
        if not choices:
            raise ValueError(f"No compatible wheel for {req.name}")
        _, filename, wheel = min(choices, key=lambda item: item[:2])
        files[filename] = wheel
        lines.append(f"{req.name}=={entry['version']} --hash={wheel['hash']}")
    expected = set(files) | {"requirements.txt"}
    if any(p.name not in expected or p.is_symlink() or not p.is_file()
           for p in directory.iterdir()):
        raise ValueError("Choose a dedicated, clean wheel directory")
    for filename, wheel in files.items():
        path = directory / filename
        if path.exists():
            data = path.read_bytes()
        else:
            with urlopen(wheel["url"], timeout=45) as source:
                data = source.read(wheel["size"] + 1)
        if len(data) != wheel["size"] or "sha256:" + sha256(data).hexdigest() != wheel["hash"]:
            raise ValueError(f"Wheel mismatch for {filename}")
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(data)
    manifest = directory / "requirements.txt"
    content = ("\n".join(lines) + "\n").encode("utf-8")
    if manifest.exists():
        if manifest.read_bytes() != content:
            raise ValueError("Existing wheel manifest differs")
    else:
        with manifest.open("xb") as stream:
            stream.write(content)
    print(f"Verified {len(files)} locked Linux wheels")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    prepare(parser.parse_args().directory)
