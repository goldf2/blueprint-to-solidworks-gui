"""Application version metadata and semantic version comparison helpers."""

from __future__ import annotations

import re
from typing import Tuple

APP_NAME = "蓝图转 SolidWorks 智能工作台"
APP_VERSION = "1.1.0"

GITHUB_OWNER = "goldf2"
GITHUB_REPO = "blueprint-to-solidworks-gui"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"


def parse_version(raw: str) -> Tuple[int, ...]:
    """Parse a version tag like 'v1.2.3' or '1.2.3-beta.1' into a comparable int tuple."""
    s = str(raw or "").strip().lstrip("vV")
    nums = re.findall(r"\d+", s.split("-", 1)[0])
    if not nums:
        return (0, 0, 0)
    parts = [int(n) for n in nums[:4]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(remote_ver: str, local_ver: str = APP_VERSION) -> bool:
    """Return True if remote_ver is strictly newer than local_ver."""
    return parse_version(remote_ver) > parse_version(local_ver)
