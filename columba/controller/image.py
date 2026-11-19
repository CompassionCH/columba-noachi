"""Build and inspect the review image used by the launcher."""

from __future__ import annotations

import fcntl
import json
import re
import secrets
import subprocess
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from columba.config import Config

_PLATFORM = "linux/amd64"
_BUILT_AT_LABEL = "columba.built_at"
_DOCKERFILE = Path("images/review/Dockerfile")
_PACKAGES = ("claude-agent-sdk", "pre-commit", "ruff")
_VERSION_PROBE = f"""
import json
import subprocess
from importlib.metadata import version

versions = {{package: version(package) for package in {_PACKAGES!r}}}
versions["claude-code"] = subprocess.check_output(
    ["claude", "--version"], text=True
).strip()
print(json.dumps(versions))
"""


class ImageBuildError(RuntimeError):
    """Docker could not prepare the review image or its metadata."""


def _docker(*args: str) -> str:
    try:
        completed = subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ImageBuildError(f"docker {args[0]} failed") from error
    return completed.stdout.strip()


def _image_id(tag: str) -> str | None:
    try:
        image_id = _docker("image", "inspect", "--format", "{{.Id}}", tag)
    except ImageBuildError as error:
        cause = error.__cause__
        if isinstance(cause, subprocess.CalledProcessError) and (
            "no such image" in (cause.stderr or "").lower()
        ):
            return None
        raise
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        raise ImageBuildError("docker image inspect returned an invalid image ID")
    return image_id


def _restore_tag(tag: str, previous: str | None) -> None:
    if _image_id(tag) == previous:
        return
    failure = None
    try:
        if previous is None:
            _docker("image", "rm", tag)
        else:
            _docker("image", "tag", previous, tag)
    except ImageBuildError as error:
        failure = error
    if _image_id(tag) != previous:
        raise ImageBuildError(
            "previous review image tag could not be confirmed"
        ) from failure


def _publish(staged: str, tag: str, manifest: Path, state_dir: Path) -> None:
    with (state_dir / "image.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = _image_id(tag)
        try:
            _docker("image", "tag", staged, tag)
            manifest.replace(state_dir / "image.json")
        except (ImageBuildError, OSError):
            try:
                _restore_tag(tag, previous)
            except ImageBuildError as error:
                raise ImageBuildError(
                    "could not restore the review image tag after publication failed"
                ) from error
            raise


def build_image(cfg: Config) -> None:
    """Build from the checkout and verify the tools before replacing the tag."""
    if not _DOCKERFILE.is_file():
        raise ImageBuildError("run image-build from the Columba checkout root")
    now = datetime.now(UTC)
    built_at = now.isoformat(timespec="seconds")
    staged = f"columba-image-build:{secrets.token_hex(12)}"
    _docker(
        "build",
        "--platform",
        _PLATFORM,
        "--pull",
        "--build-arg",
        f"TOOLS_REFRESH={now:%Y-%m-%dT%H}",
        "--label",
        f"{_BUILT_AT_LABEL}={built_at}",
        "-t",
        staged,
        "-f",
        str(_DOCKERFILE),
        ".",
    )
    manifest: Path | None = None
    try:
        output = _docker(
            "run",
            "--rm",
            "--platform",
            _PLATFORM,
            "--network",
            "none",
            "--pull",
            "never",
            staged,
            "python",
            "-c",
            _VERSION_PROBE,
        )
        try:
            versions = json.loads(output)
        except ValueError:
            raise ImageBuildError("image version probe returned invalid JSON") from None
        if (
            not isinstance(versions, dict)
            or versions.keys() != {*_PACKAGES, "claude-code"}
            or not all(isinstance(v, str) and v.strip() for v in versions.values())
        ):
            raise ImageBuildError("image version probe returned incomplete versions")

        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cfg.state_dir, delete=False
        ) as file:
            manifest = Path(file.name)
            json.dump({"built_at": built_at, "versions": versions}, file, indent=2)
            file.write("\n")
        _publish(staged, cfg.review.image, manifest, cfg.state_dir)
    except OSError as error:
        raise ImageBuildError("could not write image.json") from error
    finally:
        if manifest is not None:
            with suppress(OSError):
                manifest.unlink(missing_ok=True)
        with suppress(ImageBuildError):
            _docker("image", "rm", staged)


def image_age_hours(cfg: Config) -> float | None:
    try:
        label = _docker(
            "image",
            "inspect",
            "--format",
            '{{ index .Config.Labels "columba.built_at" }}',
            cfg.review.image,
        )
        built = datetime.fromisoformat(label)
    except (ImageBuildError, ValueError):
        return None
    if built.tzinfo is None:
        return None
    return (datetime.now(UTC) - built).total_seconds() / 3600


def image_is_stale(cfg: Config) -> bool:
    age = image_age_hours(cfg)
    return age is None or age > cfg.review.image_max_age_hours
