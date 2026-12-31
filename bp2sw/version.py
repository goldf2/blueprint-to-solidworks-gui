"""Application version metadata and semantic version comparison helpers."""

from __future__ import annotations

import re
from typing import Tuple

APP_NAME = "蓝图转 SolidWorks 智能工作台"
APP_VERSION = "1.3.1-rc.1"

GITHUB_OWNER = "goldf2"
GITHUB_REPO = "blueprint-to-solidworks-gui"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases?per_page=15"


def _extract_prerelease_identifiers(raw: str) -> Tuple[str, ...]:
    """Return SemVer 2.0 dot-separated prerelease identifiers, ignoring +build metadata."""
    s = str(raw or "").strip().lstrip("vV")
    without_build = s.split("+", 1)[0]
    if "-" not in without_build:
        return ()
    core, pre = without_build.split("-", 1)
    if not core.strip():
        return ()
    pre = pre.strip()
    if not pre:
        return ()
    return tuple(part.strip() for part in pre.split(".") if part.strip())


def parse_version(raw: str) -> Tuple[int, ...]:
    """Parse a version tag like 'v1.2.3' or '1.2.3-beta.1+build.1' into a core int tuple."""
    s = str(raw or "").strip().lstrip("vV")
    core = s.split("+", 1)[0].split("-", 1)[0]
    nums = re.findall(r"\d+", core)
    if not nums:
        return (0, 0, 0)
    parts = [int(n) for n in nums[:4]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_prerelease_version(raw: str) -> bool:
    """Return True when raw carries a non-empty SemVer -prerelease suffix (ignoring +build)."""
    return bool(_extract_prerelease_identifiers(raw))


def compare_versions(ver_a: str, ver_b: str) -> int:
    """Compare two SemVer 2.0 strings, returning -1, 0, or 1."""
    core_a = parse_version(ver_a)
    core_b = parse_version(ver_b)
    if core_a != core_b:
        return 1 if core_a > core_b else -1

    pre_a = _extract_prerelease_identifiers(ver_a)
    pre_b = _extract_prerelease_identifiers(ver_b)
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1

    for id_a, id_b in zip(pre_a, pre_b):
        num_a = id_a.isascii() and id_a.isdigit()
        num_b = id_b.isascii() and id_b.isdigit()
        if num_a and num_b:
            int_a, int_b = int(id_a), int(id_b)
            if int_a != int_b:
                return 1 if int_a > int_b else -1
        elif num_a != num_b:
            return -1 if num_a else 1
        else:
            low_a, low_b = id_a.lower(), id_b.lower()
            if low_a != low_b:
                return 1 if low_a > low_b else -1

    if len(pre_a) != len(pre_b):
        return 1 if len(pre_a) > len(pre_b) else -1
    return 0


def is_newer_version(remote_ver: str, local_ver: str = APP_VERSION) -> bool:
    """Return True if remote_ver is strictly newer than local_ver under SemVer 2.0 rules."""
    return compare_versions(remote_ver, local_ver) > 0
