#!/usr/bin/env python

"""
Install a CLI from a GitHub release tarball when it is missing from PATH.

Shared by complexity, git-pkgs and gitleaks. Each caller passes its pinned release
URLs and sha256 checksums per (os, arch); the tarball is verified before the binary is
extracted to `~/.local/bin`, which is then added to PATH.
"""

import hashlib
import logging
import os
import platform
import shutil
import subprocess
import tarfile
import threading
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

###############################################################################

log = logging.getLogger(__name__)

###############################################################################

_INSTALL_DIR = Path.home() / ".local" / "bin"
_INSTALL_LOCK = threading.Lock()


def detect_os_and_arch() -> tuple[str, str] | None:
    """Return (os, arch) as `linux`/`darwin` and `amd64`/`arm64`, or None if unsupported."""
    os_name = platform.system().lower()
    machine = platform.machine().lower()
    if os_name not in ("linux", "darwin"):
        return None
    if machine in ("x86_64", "amd64"):
        return os_name, "amd64"
    if machine in ("aarch64", "arm64"):
        return os_name, "arm64"
    return None


def install_release_binary(
    binary_name: str,
    url: str,
    expected_sha256: str,
    download_timeout_seconds: float = 120,
) -> bool:
    """Download a release tarball, verify its sha256, and put `binary_name` on PATH."""
    with TemporaryDirectory(prefix=f"{binary_name}-install-") as tmpdir:
        tarball = Path(tmpdir) / "release.tar.gz"
        log.info(f"Downloading {binary_name} from {url}...")
        try:
            subprocess.run(
                ["curl", "-sSfL", url, "-o", str(tarball)],
                capture_output=True,
                text=True,
                check=True,
                timeout=download_timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            log.warning(
                f"Downloading {binary_name} exceeded {download_timeout_seconds}s timeout. "
                f"Please install {binary_name} manually. Returning empty results."
            )
            return False
        except (subprocess.CalledProcessError, OSError) as e:
            log.warning(
                f"Failed to download {binary_name}: {e}. "
                f"Please install {binary_name} manually. Returning empty results."
            )
            return False

        actual_sha256 = hashlib.sha256(tarball.read_bytes()).hexdigest()
        if actual_sha256 != expected_sha256:
            log.warning(
                f"Checksum mismatch for {binary_name} download "
                f"(expected {expected_sha256}, got {actual_sha256}). Not installing."
            )
            return False

        _INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(tarball) as tf:
                member = next(
                    (m for m in tf.getmembers() if Path(m.name).name == binary_name),
                    None,
                )
                if member is None:
                    log.warning(f"{binary_name} not found inside release tarball.")
                    return False
                member.name = binary_name
                tf.extract(member, path=_INSTALL_DIR, filter="data")
        except (tarfile.TarError, OSError) as e:
            log.warning(f"Failed to extract {binary_name}: {e}.")
            return False

    (_INSTALL_DIR / binary_name).chmod(0o755)
    if str(_INSTALL_DIR) not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = str(_INSTALL_DIR) + os.pathsep + os.environ.get("PATH", "")

    if shutil.which(binary_name) is None:
        log.warning(
            f"{binary_name} installation failed. "
            f"Please install {binary_name} manually. Returning empty results."
        )
        return False

    return True


def check_and_install_release_binary(
    binary_name: str,
    install_if_missing: bool,
    release_assets: Mapping[tuple[str, str], tuple[str, str]],
    post_install_args: list[str] | None = None,
) -> bool:
    """
    Return True if `binary_name` is on PATH, installing it first when allowed.

    `release_assets` maps (os, arch) to (tarball url, sha256). `post_install_args` is a
    command run once after a fresh install (e.g. to write default config).
    """
    if shutil.which(binary_name) is not None:
        return True

    if not install_if_missing:
        log.warning(f"{binary_name} CLI not found on PATH. Returning empty results.")
        return False

    with _INSTALL_LOCK:
        # Another thread may have installed it while we waited.
        if shutil.which(binary_name) is not None:
            return True

        platform_key = detect_os_and_arch()
        if platform_key is None or platform_key not in release_assets:
            log.warning(
                f"Unsupported platform for automatic {binary_name} installation: "
                f"{platform.system()} {platform.machine()}. "
                f"Please install {binary_name} manually. Returning empty results."
            )
            return False

        url, sha256 = release_assets[platform_key]
        if not install_release_binary(binary_name, url, sha256):
            return False
        if post_install_args is not None:
            try:
                subprocess.run(post_install_args, capture_output=True, text=True, check=True)
            except (subprocess.CalledProcessError, OSError) as e:
                log.warning(f"`{' '.join(post_install_args)}` failed after install: {e}")
                return False
        return True
