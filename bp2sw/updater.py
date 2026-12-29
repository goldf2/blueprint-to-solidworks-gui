"""GitHub Releases version checker and one-click auto-updater (supports both frozen .exe and source runs)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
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

    sha256_assets = []
    # Prefer Windows portable zip asset (e.g. Blueprint2SolidWorksStudio-v1.0.0-win64.zip)
    for a in assets:
        nm = str(a.get("name") or "")
        low = nm.lower()
        if low.endswith(".zip") and ("win" in low or "blueprint" in low or not asset_url):
            asset_name = nm
            asset_url = str(a.get("browser_download_url") or "")
            asset_size = int(a.get("size") or 0)
        elif low.endswith(".sha256") or low.endswith(".sha256.txt"):
            sha256_assets.append((low, str(a.get("browser_download_url") or "")))

    if asset_name:
        target_low = asset_name.lower()
        for nm_low, url in sha256_assets:
            if nm_low in (f"{target_low}.sha256", f"{target_low}.sha256.txt"):
                sha256_url = url
                break
    if not sha256_url and len(sha256_assets) == 1:
        sha256_url = sha256_assets[0][1]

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


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _safe_extract_zip(zf: zipfile.ZipFile, extract_dir: Path) -> None:
    """Safely extract zip members, rejecting absolute paths, drive prefixes, and Zip Slip traversal."""
    root = extract_dir.resolve()
    for info in zf.infolist():
        raw_name = info.filename.replace("\\", "/")
        if not raw_name or raw_name.startswith("/"):
            raise RuntimeError(f"更新包包含不安全的绝对路径: {info.filename}")
        parts = raw_name.split("/")
        if ":" in parts[0]:
            raise RuntimeError(f"更新包包含不安全的盘符路径: {info.filename}")
        rel_path = PurePosixPath(raw_name)
        if rel_path.is_absolute():
            raise RuntimeError(f"更新包包含不安全的绝对路径: {info.filename}")
        target = (root / Path(*rel_path.parts)).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise RuntimeError(f"更新包包含越界路径 (Zip Slip): {info.filename}") from exc
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)


def _verify_sha256(file_path: Path, sha256_url: str, http_proxy: str = "") -> None:
    raw = _http_get_bytes(sha256_url, timeout_s=15.0, http_proxy=http_proxy).decode("utf-8", errors="replace").strip()
    tokens = raw.split()
    expected = tokens[0].strip().lower() if tokens else ""
    if not _SHA256_HEX_RE.fullmatch(expected):
        raise RuntimeError("更新包 SHA-256 校验文件内容为空或格式无效，已中止安装。")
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
        if not info.sha256_url:
            raise RuntimeError("该 Release 缺少 .sha256 校验文件，已出于安全原因中止自动更新，请前往 GitHub 页面手动下载。")
        safe_tag = re.sub(r"[^0-9A-Za-z._-]", "_", info.tag_name or "latest").strip(".") or "latest"
        raw_asset = Path((info.asset_name or "").replace("\\", "/")).name
        safe_asset = re.sub(r"[^0-9A-Za-z._-]", "_", raw_asset).strip(".") if raw_asset else ""
        if not safe_asset or safe_asset in (".", ".."):
            safe_asset = f"update_{safe_tag}.zip"
        zip_path = stage_root / safe_asset
        if not zip_path.resolve().is_relative_to(stage_root.resolve()):
            raise RuntimeError(f"更新包文件名不安全: {info.asset_name}")
        _download_file(info.asset_url, zip_path, progress_cb=progress_cb, http_proxy=http_proxy)
        if progress_cb:
            progress_cb(100, 100, "正在校验 SHA-256 完整性...")
        _verify_sha256(zip_path, info.sha256_url, http_proxy=http_proxy)

        if progress_cb:
            progress_cb(100, 100, "正在解压新版程序...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            _safe_extract_zip(zf, extract_dir)
        src_dir = _find_extracted_root(extract_dir)
        app_dir = Path(sys.executable).resolve().parent
        exe_name = Path(sys.executable).name
        # Prefer matching exe inside extracted folder if renamed
        cand_exes = list(src_dir.glob("*.exe"))
        launch_exe = app_dir / (cand_exes[0].name if cand_exes else exe_name)

        ps1_path = stage_root / "apply_update.ps1"
        ps1_content = (
            "$ErrorActionPreference = 'Stop'\r\n"
            f"$src = {_ps_quote(str(src_dir))}\r\n"
            f"$dst = {_ps_quote(str(app_dir))}\r\n"
            f"$launchExe = {_ps_quote(str(launch_exe))}\r\n"
            f"$stageRoot = {_ps_quote(str(stage_root))}\r\n"
            "function Show-UpdateError([string]$msg) {\r\n"
            "  try {\r\n"
            "    Add-Type -AssemblyName System.Windows.Forms\r\n"
            "    [System.Windows.Forms.MessageBox]::Show($msg, '自动更新失败', 'OK', 'Error') | Out-Null\r\n"
            "  } catch {\r\n"
            "    try { (New-Object -ComObject WScript.Shell).Popup($msg, 0, '自动更新失败', 16) | Out-Null } catch {}\r\n"
            "  }\r\n"
            "}\r\n"
            f"Wait-Process -Id {os.getpid()} -Timeout 30 -ErrorAction SilentlyContinue\r\n"
            "try {\r\n"
            "  $srcInternal = Join-Path $src '_internal'\r\n"
            "  $dstInternal = Join-Path $dst '_internal'\r\n"
            "  if (Test-Path -LiteralPath $srcInternal) {\r\n"
            "    & robocopy $srcInternal $dstInternal /MIR /R:6 /W:1 /NFL /NDL /NJH /NJS | Out-Null\r\n"
            "    if ($LASTEXITCODE -ge 8) { throw \"更新 _internal 目录失败 (robocopy exit=$LASTEXITCODE)\" }\r\n"
            "  }\r\n"
            "  & robocopy $src $dst /E /XD _internal /R:6 /W:1 /NFL /NDL /NJH /NJS | Out-Null\r\n"
            "  if ($LASTEXITCODE -ge 8) { throw \"更新程序文件失败 (robocopy exit=$LASTEXITCODE)\" }\r\n"
            "  Start-Process -FilePath $launchExe | Out-Null\r\n"
            "  Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue\r\n"
            "  exit 0\r\n"
            "} catch {\r\n"
            "  Show-UpdateError $_.Exception.Message\r\n"
            "  exit 1\r\n"
            "}\r\n"
        )
        ps1_path.write_text(ps1_content, encoding="utf-8-sig")
        return "frozen_ps1", str(ps1_path)

    # Source / venv mode: pull official GitHub tag zipball and safely update code files (preserving .venv & user config!)
    if not info.zipball_url:
        raise RuntimeError("该 Release 缺少源码包下载地址。")
    safe_tag = re.sub(r"[^0-9A-Za-z._-]", "_", info.tag_name or "latest").strip(".") or "latest"
    zip_path = stage_root / f"source_{safe_tag}.zip"
    if not zip_path.resolve().is_relative_to(stage_root.resolve()):
        raise RuntimeError(f"更新标签名不安全: {info.tag_name}")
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
        _safe_extract_zip(zf, extract_dir)
    src_dir = _find_extracted_root(extract_dir)
    proj_dir = Path(__file__).resolve().parent.parent

    # Copy only safe code/asset paths so .venv and user state are never touched
    ps1_path = stage_root / "apply_source_update.ps1"
    py_exe = Path(sys.executable).resolve()
    main_py = proj_dir / "main.py"
    ps1_content = (
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$src = {_ps_quote(str(src_dir))}\r\n"
        f"$dst = {_ps_quote(str(proj_dir))}\r\n"
        f"$pyExe = {_ps_quote(str(py_exe))}\r\n"
        f"$mainPy = {_ps_quote(str(main_py))}\r\n"
        f"$stageRoot = {_ps_quote(str(stage_root))}\r\n"
        "function Show-UpdateError([string]$msg) {\r\n"
        "  try {\r\n"
        "    Add-Type -AssemblyName System.Windows.Forms\r\n"
        "    [System.Windows.Forms.MessageBox]::Show($msg, '自动更新失败', 'OK', 'Error') | Out-Null\r\n"
        "  } catch {\r\n"
        "    try { (New-Object -ComObject WScript.Shell).Popup($msg, 0, '自动更新失败', 16) | Out-Null } catch {}\r\n"
        "  }\r\n"
        "}\r\n"
        f"Wait-Process -Id {os.getpid()} -Timeout 30 -ErrorAction SilentlyContinue\r\n"
        "try {\r\n"
        "  foreach ($sub in @('bp2sw', 'assets', 'tests')) {\r\n"
        "    $sSub = Join-Path $src $sub\r\n"
        "    $dSub = Join-Path $dst $sub\r\n"
        "    if (Test-Path -LiteralPath $sSub) {\r\n"
        "      & robocopy $sSub $dSub /MIR /R:5 /W:1 /NFL /NDL /NJH /NJS | Out-Null\r\n"
        "      if ($LASTEXITCODE -ge 8) { throw \"同步目录 $sub 失败 (robocopy exit=$LASTEXITCODE)\" }\r\n"
        "    }\r\n"
        "  }\r\n"
        "  foreach ($fn in @('main.py', 'requirements.txt', 'README.md')) {\r\n"
        "    $sFile = Join-Path $src $fn\r\n"
        "    if (Test-Path -LiteralPath $sFile) {\r\n"
        "      Copy-Item -LiteralPath $sFile -Destination (Join-Path $dst $fn) -Force\r\n"
        "    }\r\n"
        "  }\r\n"
        "  Start-Process -FilePath $pyExe -ArgumentList ('\"' + $mainPy + '\"') | Out-Null\r\n"
        "  Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "  exit 0\r\n"
        "} catch {\r\n"
        "  Show-UpdateError $_.Exception.Message\r\n"
        "  exit 1\r\n"
        "}\r\n"
    )
    ps1_path.write_text(ps1_content, encoding="utf-8-sig")
    return "source_ps1", str(ps1_path)


def launch_updater_script(script_path: str) -> None:
    """Spawn the detached updater script (.ps1 or legacy .bat) right before the application exits."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    if str(script_path).lower().endswith(".ps1"):
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            script_path,
        ]
    else:
        cmd = ["cmd.exe", "/c", script_path]
    subprocess.Popen(cmd, creationflags=flags, close_fds=True)
