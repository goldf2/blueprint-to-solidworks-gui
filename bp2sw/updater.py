"""GitHub Releases version checker and one-click auto-updater (supports both frozen .exe and source runs)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

from .version import (
    APP_VERSION,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_URL,
    is_newer_version,
)


@dataclass
class UpdateInfo:
    version: str
    tag_name: str
    name: str
    html_url: str
    release_notes: str
    published_at: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    sha256_url: str = ""
    zipball_url: str = ""


def is_frozen_app() -> bool:
    return bool(getattr(sys, "frozen", False))


def _build_opener(http_proxy: str = ""):
    handlers = []
    if http_proxy and http_proxy.strip():
        p = http_proxy.strip()
        handlers.append(urllib.request.ProxyHandler({"http": p, "https": p}))
    return urllib.request.build_opener(*handlers)


def _http_get_bytes(url: str, timeout_s: float = 15.0, http_proxy: str = "") -> bytes:
    opener = _build_opener(http_proxy)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"Blueprint2SolidWorksStudio/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    with opener.open(req, timeout=timeout_s) as resp:
        return resp.read()


def parse_release_payload(data: dict) -> UpdateInfo:
    tag = str(data.get("tag_name") or "").strip()
    ver = tag.lstrip("vV") or "0.0.0"
    assets = data.get("assets") or []

    asset_name = ""
    asset_url = ""
    asset_size = 0
    sha256_url = ""

    # Prefer Windows portable zip asset (e.g. Blueprint2SolidWorksStudio-v1.0.0-win64.zip)
    for a in assets:
        nm = str(a.get("name") or "")
        low = nm.lower()
        if low.endswith(".zip") and ("win" in low or "blueprint" in low or not asset_url):
            asset_name = nm
            asset_url = str(a.get("browser_download_url") or "")
            asset_size = int(a.get("size") or 0)
        elif low.endswith(".sha256") or low.endswith(".sha256.txt"):
            sha256_url = str(a.get("browser_download_url") or "")

    return UpdateInfo(
        version=ver,
        tag_name=tag or f"v{ver}",
        name=str(data.get("name") or tag or f"v{ver}"),
        html_url=str(data.get("html_url") or GITHUB_RELEASES_URL),
        release_notes=str(data.get("body") or "暂无更新说明。").strip(),
        published_at=str(data.get("published_at") or "")[:10],
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        sha256_url=sha256_url,
        zipball_url=str(data.get("zipball_url") or ""),
    )


def check_for_updates(
    current_version: str = APP_VERSION,
    timeout_s: float = 10.0,
    http_proxy: str = "",
) -> Tuple[bool, Optional[UpdateInfo], str]:
    """
    Query GitHub Releases latest endpoint.
    Returns (has_update, UpdateInfo_or_None, human_readable_message).
    """
    try:
        raw = _http_get_bytes(GITHUB_LATEST_RELEASE_API, timeout_s=timeout_s, http_proxy=http_proxy)
        data = json.loads(raw.decode("utf-8"))
        info = parse_release_payload(data)
        if is_newer_version(info.version, current_version):
            return True, info, f"发现新版本 v{info.version}（当前 v{current_version}）"
        return False, info, f"当前已是最新版本 v{current_version}（云端最新 {info.tag_name}）"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, None, f"当前版本 v{current_version}（GitHub 尚未发布正式 Release）"
        if e.code == 403:
            return False, None, "GitHub API 访问频次受限，请稍后再试或直接访问 Releases 页面。"
        return False, None, f"检查更新失败（HTTP {e.code}）"
    except Exception as e:
        return False, None, f"检查更新失败：{e}"


def _download_file(
    url: str,
    dest_path: Path,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    http_proxy: str = "",
    stage_label: str = "正在下载更新包...",
) -> Path:
    opener = _build_opener(http_proxy)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"Blueprint2SolidWorksStudio/{APP_VERSION}"},
    )
    with opener.open(req, timeout=120) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with open(dest_path, "wb") as fh:
            while True:
                chunk = resp.read(128 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress_cb:
                    progress_cb(done, total, stage_label)
    return dest_path


def _verify_sha256(file_path: Path, sha256_url: str, http_proxy: str = "") -> None:
    raw = _http_get_bytes(sha256_url, timeout_s=15.0, http_proxy=http_proxy).decode("utf-8", errors="replace").strip()
    expected = raw.split()[0].strip().lower()
    if len(expected) != 64:
        return
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for block in iter(lambda: fh.read(256 * 1024), b""):
            h.update(block)
    actual = h.hexdigest().lower()
    if actual != expected:
        raise RuntimeError(f"更新包 SHA-256 校验不匹配（期望 {expected[:12]}...，实际 {actual[:12]}...），已中止安装。")


def _find_extracted_root(extract_dir: Path) -> Path:
    entries = [p for p in extract_dir.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


def download_and_prepare_update(
    info: UpdateInfo,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    http_proxy: str = "",
) -> Tuple[str, str]:
    """
    Download and stage the update cleanly for either frozen .exe mode or source mode.
    Returns (mode, launcher_script_path) where mode is 'frozen_bat' or 'source_bat'.
    Caller should launch the returned batch script and immediately quit the GUI!
    """
    stage_root = Path(tempfile.gettempdir()) / "bp2sw_auto_update"
    if stage_root.exists():
        shutil.rmtree(stage_root, ignore_errors=True)
    stage_root.mkdir(parents=True, exist_ok=True)
    extract_dir = stage_root / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    if is_frozen_app():
        if not info.asset_url:
            raise RuntimeError("该 Release 未附带 Windows 便携版 .zip 程序包，请前往 GitHub 页面手动下载。")
        zip_path = stage_root / (info.asset_name or f"update_{info.tag_name}.zip")
        _download_file(info.asset_url, zip_path, progress_cb=progress_cb, http_proxy=http_proxy)
        if info.sha256_url:
            if progress_cb:
                progress_cb(100, 100, "正在校验 SHA-256 完整性...")
            _verify_sha256(zip_path, info.sha256_url, http_proxy=http_proxy)

        if progress_cb:
            progress_cb(100, 100, "正在解压新版程序...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        src_dir = _find_extracted_root(extract_dir)
        app_dir = Path(sys.executable).resolve().parent
        exe_name = Path(sys.executable).name
        # Prefer matching exe inside extracted folder if renamed
        cand_exes = list(src_dir.glob("*.exe"))
        launch_exe = app_dir / (cand_exes[0].name if cand_exes else exe_name)

        bat_path = stage_root / "apply_update.bat"
        bat_content = (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "timeout /t 2 /nobreak >nul\r\n"
            f'robocopy "{src_dir}" "{app_dir}" /E /R:6 /W:1 /NFL /NDL /NJH /NJS >nul\r\n'
            f'start "" "{launch_exe}"\r\n'
            "exit /b 0\r\n"
        )
        bat_path.write_text(bat_content, encoding="utf-8")
        return "frozen_bat", str(bat_path)

    # Source / venv mode: pull official GitHub tag zipball and safely update code files (preserving .venv & user config!)
    if not info.zipball_url:
        raise RuntimeError("该 Release 缺少源码包下载地址。")
    zip_path = stage_root / f"source_{info.tag_name}.zip"
    _download_file(
        info.zipball_url,
        zip_path,
        progress_cb=progress_cb,
        http_proxy=http_proxy,
        stage_label="正在拉取最新版本源码...",
    )
    if progress_cb:
        progress_cb(100, 100, "正在解压更新文件...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(extract_dir)
    src_dir = _find_extracted_root(extract_dir)
    proj_dir = Path(__file__).resolve().parent.parent

    # Copy only safe code/asset paths so .venv and user state are never touched
    bat_path = stage_root / "apply_source_update.bat"
    py_exe = Path(sys.executable).resolve()
    main_py = proj_dir / "main.py"
    bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "timeout /t 2 /nobreak >nul\r\n"
        f'robocopy "{src_dir}\\bp2sw" "{proj_dir}\\bp2sw" /E /PURGE /R:5 /W:1 /NFL /NDL /NJH /NJS >nul\r\n'
        f'robocopy "{src_dir}\\assets" "{proj_dir}\\assets" /E /R:5 /W:1 /NFL /NDL /NJH /NJS >nul\r\n'
        f'robocopy "{src_dir}\\tests" "{proj_dir}\\tests" /E /R:5 /W:1 /NFL /NDL /NJH /NJS >nul\r\n'
        f'copy /Y "{src_dir}\\main.py" "{proj_dir}\\main.py" >nul\r\n'
        f'copy /Y "{src_dir}\\requirements.txt" "{proj_dir}\\requirements.txt" >nul\r\n'
        f'copy /Y "{src_dir}\\README.md" "{proj_dir}\\README.md" >nul\r\n'
        f'start "" "{py_exe}" "{main_py}"\r\n'
        "exit /b 0\r\n"
    )
    bat_path.write_text(bat_content, encoding="utf-8")
    return "source_bat", str(bat_path)


def launch_updater_script(bat_path: str) -> None:
    """Spawn the detached batch updater right before the application exits."""
    subprocess.Popen(
        ["cmd.exe", "/c", bat_path],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
        close_fds=True,
    )
