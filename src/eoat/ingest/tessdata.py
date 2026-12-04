"""Cross-platform helpers to detect, install, and verify Tesseract & language packs."""

from __future__ import annotations

import contextlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx
import pymupdf

TESSDATA_FAST_BASE_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/main"
_TESSDATA_DIR_RE = re.compile(r'in\s+"([^"]+)"')


def eoat_tessdata_dir() -> Path:
    """User-local fallback directory for downloaded `.traineddata` files."""
    return Path.home() / ".local" / "share" / "eoat" / "tessdata"


def detect_platform_install_hint() -> tuple[str, list[str] | None]:
    """Return `(human_install_command, auto_cmd_or_none)` for macOS, Debian/Ubuntu, or RHEL/CentOS."""
    system = platform.system().lower()
    if system == "darwin":
        cmd = ["brew", "install", "tesseract"] if shutil.which("brew") else None
        return "brew install tesseract", cmd

    if system == "windows":
        return (
            "Use the Ubuntu shell in WSL (`wsl --install -d Ubuntu`), then run: sudo apt update && sudo apt install -y tesseract-ocr",
            None,
        )

    os_id = ""
    id_like = ""
    os_release = Path("/etc/os-release")
    if os_release.exists():
        for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("ID="):
                os_id = line.split("=", 1)[1].strip().strip('"').lower()
            elif line.startswith("ID_LIKE="):
                id_like = line.split("=", 1)[1].strip().strip('"').lower()

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if "debian" in os_id or "ubuntu" in os_id or "debian" in id_like or shutil.which("apt-get"):
        if is_root:
            return "apt-get update && apt-get install -y tesseract-ocr", None
        return "sudo apt-get update && sudo apt-get install -y tesseract-ocr", [
            "sudo",
            "apt-get",
            "install",
            "-y",
            "tesseract-ocr",
        ]

    if any(tok in f"{os_id} {id_like}" for tok in ("rhel", "centos", "fedora", "rocky", "almalinux")):
        pkg_mgr = "dnf" if shutil.which("dnf") else "yum"
        if is_root:
            return f"{pkg_mgr} install -y tesseract", [pkg_mgr, "install", "-y", "tesseract"]
        return f"sudo {pkg_mgr} install -y tesseract", ["sudo", pkg_mgr, "install", "-y", "tesseract"]

    return "Install `tesseract` via your OS package manager", None


def inspect_tesseract(
    *,
    extra_tessdata_dir: Path | None = None,
) -> tuple[bool, Path | None, set[str]]:
    """Return `(binary_installed, system_tessdata_dir, available_langs)`."""
    if shutil.which("tesseract") is None:
        return False, None, set()

    proc = subprocess.run(
        ["tesseract", "--list-langs"],
        capture_output=True,
        text=True,
        check=False,
    )
    output = f"{proc.stdout}\n{proc.stderr}"
    sys_dir: Path | None = None
    langs: set[str] = set()

    for idx, line in enumerate(output.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if idx == 0 or "available languages" in stripped.lower():
            match = _TESSDATA_DIR_RE.search(stripped)
            if match:
                sys_dir = Path(match.group(1))
            continue
        langs.add(stripped)

    local_dir = extra_tessdata_dir or eoat_tessdata_dir()
    if local_dir.exists():
        for td_file in local_dir.glob("*.traineddata"):
            langs.add(td_file.stem)

    return True, sys_dir, langs


def find_missing_langs(ocr_lang: str, available_langs: set[str]) -> list[str]:
    """Return language codes in `ocr_lang` (supports `a+b`) that are not installed."""
    requested = [part.strip() for part in ocr_lang.split("+") if part.strip()]
    return [code for code in requested if code not in available_langs]


def tessdata_dir_for_run(
    ocr_lang: str,
    *,
    extra_tessdata_dir: Path | None = None,
) -> Path | None:
    """Return `--tessdata-dir` if any requested language lives in EOAT's local tessdata."""
    local_dir = extra_tessdata_dir or eoat_tessdata_dir()
    if not local_dir.exists():
        return None
    parts = [part.strip() for part in ocr_lang.split("+") if part.strip()]
    if any((local_dir / f"{part}.traineddata").exists() for part in parts):
        return local_dir
    return None


def _link_system_tessdata(system_dir: Path | None, local_dir: Path) -> None:
    """Symlink system traineddata/configs into `local_dir` so `a+b` multi-lang works on Linux."""
    if system_dir is None or not system_dir.exists():
        return
    for item in system_dir.iterdir():
        target = local_dir / item.name
        if target.exists():
            continue
        if item.suffix == ".traineddata" or item.name in {"configs", "tessconfigs"}:
            with contextlib.suppress(OSError):
                target.symlink_to(item)


def install_tesseract_binary() -> bool:
    """Attempt to install the `tesseract` binary using the detected OS package manager."""
    if shutil.which("tesseract") is not None:
        return True
    _hint, cmd = detect_platform_install_hint()
    if not cmd:
        return False
    if cmd[:2] == ["sudo", "apt-get"]:
        subprocess.run(["sudo", "apt-get", "update"], check=False)
    proc = subprocess.run(cmd, check=False)
    return proc.returncode == 0 and shutil.which("tesseract") is not None


def download_traineddata(
    lang_code: str,
    *,
    system_tessdata_dir: Path | None = None,
    extra_tessdata_dir: Path | None = None,
    client: httpx.Client | None = None,
) -> Path:
    """Download `<lang_code>.traineddata` from `tessdata_fast` into a writable tessdata dir."""
    if system_tessdata_dir is not None and system_tessdata_dir.exists() and os.access(
        system_tessdata_dir, os.W_OK
    ):
        target_dir = system_tessdata_dir
    else:
        target_dir = extra_tessdata_dir or eoat_tessdata_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        _link_system_tessdata(system_tessdata_dir, target_dir)

    dest = target_dir / f"{lang_code}.traineddata"
    url = f"{TESSDATA_FAST_BASE_URL}/{lang_code}.traineddata"

    owns_client = client is None
    http = client or httpx.Client(timeout=60.0, follow_redirects=True)
    try:
        resp = http.get(url)
        resp.raise_for_status()
        data = resp.content
        if len(data) < 1024:
            raise RuntimeError(
                f"Downloaded `{lang_code}.traineddata` looks incomplete ({len(data)} bytes)."
            )

        fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), prefix=f".{lang_code}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            tmp_path.replace(dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return dest
    finally:
        if owns_client:
            http.close()


def verify_tesseract_lang(
    ocr_lang: str,
    *,
    extra_tessdata_dir: Path | None = None,
) -> tuple[bool, str]:
    """Smoke-test that Tesseract initializes and runs cleanly with `ocr_lang`."""
    if shutil.which("tesseract") is None:
        return False, "Tesseract binary not found in PATH."

    cmd = ["tesseract"]
    extra_dir = tessdata_dir_for_run(ocr_lang, extra_tessdata_dir=extra_tessdata_dir)
    if extra_dir is not None:
        cmd.extend(["--tessdata-dir", str(extra_dir)])

    pix = pymupdf.Pixmap(pymupdf.csGRAY, 80, 30, bytes([255] * 2400), False)
    try:
        png_bytes = pix.tobytes("png")
    finally:
        del pix

    with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
        tmp.write(png_bytes)
        tmp.flush()
        proc = subprocess.run(
            [*cmd, tmp.name, "stdout", "-l", ocr_lang],
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.returncode == 0:
        return True, "ok"
    return False, (proc.stderr or proc.stdout).strip()
