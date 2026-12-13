#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ==============================================================================
# Rime 统一声明式运维与加密同步引擎 (tools/rime_ctl.py)
# 仅使用 Python 3 标准库，跨 macOS / Windows / Linux 行为完全一致。
#
# 子命令:
#   init        初始化/迁移环境、密钥、配置向导、后台守护进程并部署
#   apply       基于 upstream.lock + private/profile.env 幂等对账并按需部署
#   sync        防死循环增量双向同步（Git 透明加密 + 跨端词频隔离）
#   update-lock 查询上游最新 commit 与 Release SHA-256 并更新 upstream.lock
#   status      输出全链路健康状态表
#   git-clean / git-smudge / git-textconv  Git 透明认证加密过滤器
# ==============================================================================

from __future__ import annotations

import argparse
import base64
import ctypes
import datetime
import fnmatch
import getpass
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

if os.name == "nt":
    import msvcrt
else:
    import fcntl


# ------------------------------------------------------------------------------
# 全局常量与路径解析
# ------------------------------------------------------------------------------

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
LOCK_FILE = REPO_ROOT / "upstream.lock"
PRIVATE_DIR = REPO_ROOT / "private"

MAGIC_HEADER = b"RIMEENC1\n"
PBKDF2_SALT = b"RimeConfig-GitFilter-v1"
PBKDF2_ITERS = 200_000
PBKDF2_DKLEN = 64  # 32B K_enc + 32B K_mac => 128 hex chars

KEYCHAIN_SERVICE_NEW = "rime-config-crypt"
KEYCHAIN_SERVICE_LEGACY = "rime-vault"

SYNC_COOLDOWN_SECONDS = 15.0
GITHUB_MIRRORS = ("", "https://ghproxy.net/", "https://ghfast.top/")
USER_AGENT = "RimeConfig-Ctl/2.0"

_WEASEL_STOPPED_FOR_UNLOCK = False

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import rime_generator  # noqa: E402


class DecryptionError(Exception):
    """密文认证失败（口令错误或密文损坏）"""


def get_platform() -> str:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return "Darwin"
    if sys_name == "Windows":
        return "Windows"
    return "Linux"


def get_default_rime_dir(plat: Optional[str] = None) -> Path:
    plat = plat or get_platform()
    home = Path.home()
    if plat == "Darwin":
        return home / "Library" / "Rime"
    if plat == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "Rime"
        return home / "AppData" / "Roaming" / "Rime"
    fcitx5_parent = home / ".local" / "share" / "fcitx5"
    rime_default = home / ".local" / "share" / "rime"
    if fcitx5_parent.is_dir() and not rime_default.exists():
        return fcitx5_parent / "rime"
    return rime_default


def get_rime_dir(plat: Optional[str] = None) -> Path:
    override = os.environ.get("RIME_DIR")
    if override:
        return Path(override).expanduser()
    return get_default_rime_dir(plat)


def is_custom_rime_dir(rime_dir: Path, plat: Optional[str] = None) -> bool:
    try:
        return rime_dir.resolve() != get_default_rime_dir(plat).resolve()
    except OSError:
        return bool(os.environ.get("RIME_DIR"))


def get_cache_dir(plat: Optional[str] = None) -> Path:
    override = os.environ.get("RIME_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    plat = plat or get_platform()
    home = Path.home()
    if plat == "Darwin":
        return home / "Library" / "Caches" / "rime-config"
    if plat == "Windows":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "rime-config" / "cache"
        return home / "AppData" / "Local" / "rime-config" / "cache"
    return home / ".cache" / "rime-config"


def log_info(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(msg)


def log_err(msg: str) -> None:
    print(msg, file=sys.stderr)


def notify_user(title: str, message: str, subtitle: str = "") -> None:
    plat = get_platform()
    try:
        if plat == "Darwin":
            safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
            safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
            if subtitle:
                safe_sub = subtitle.replace("\\", "\\\\").replace('"', '\\"')
                script = f'display notification "{safe_msg}" with title "{safe_title}" subtitle "{safe_sub}"'
            else:
                script = f'display notification "{safe_msg}" with title "{safe_title}"'
            subprocess.run(
                ["osascript", "-e", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        elif plat == "Linux" and shutil.which("notify-send"):
            subprocess.run(
                ["notify-send", title, message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
    except Exception:
        pass


# ------------------------------------------------------------------------------
# 加密子系统：PBKDF2 + 确定性 AES-256-CTR + Encrypt-then-MAC (HMAC-SHA256)
# ------------------------------------------------------------------------------

def is_valid_key_hex(val: Optional[str]) -> bool:
    if not val or len(val) != PBKDF2_DKLEN * 2:
        return False
    try:
        bytes.fromhex(val)
        return True
    except ValueError:
        return False


def derive_master_key_hex(passphrase: str) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        PBKDF2_SALT,
        PBKDF2_ITERS,
        dklen=PBKDF2_DKLEN,
    )
    return dk.hex()


def find_openssl() -> str:
    candidates: List[str] = []
    which_ssl = shutil.which("openssl")
    if which_ssl:
        candidates.append(which_ssl)
    if get_platform() == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates.extend([
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files (x86)\Git\usr\bin\openssl.exe",
            os.path.join(local_app, r"Programs\Git\usr\bin\openssl.exe") if local_app else "",
        ])
    else:
        candidates.append("/usr/bin/openssl")

    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise RuntimeError("未找到 OpenSSL 可执行文件，请确保已安装 openssl 或 Git for Windows。")


def _run_powershell_encoded(
    script: str,
    env: Optional[Dict[str, str]] = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    ps_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _dpapi_protect_windows(secret_text: str, out_path: Path) -> bool:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "Add-Type -AssemblyName System.Security\n"
        "$bytes = [Convert]::FromBase64String($env:_RIME_DPAPI_B64)\n"
        "$enc = [System.Security.Cryptography.ProtectedData]::Protect("
        "$bytes, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)\n"
        "[System.IO.File]::WriteAllBytes($env:_RIME_DPAPI_PATH, $enc)\n"
    )
    env = dict(os.environ)
    env["_RIME_DPAPI_B64"] = base64.b64encode(secret_text.encode("utf-8")).decode("ascii")
    env["_RIME_DPAPI_PATH"] = str(out_path)
    proc = _run_powershell_encoded(ps_script, env=env, timeout=15)
    return proc.returncode == 0 and out_path.is_file()


def _dpapi_unprotect_windows(in_path: Path) -> Optional[str]:
    if not in_path.is_file():
        return None
    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "Add-Type -AssemblyName System.Security\n"
        "$enc = [System.IO.File]::ReadAllBytes($env:_RIME_DPAPI_PATH)\n"
        "$dec = [System.Security.Cryptography.ProtectedData]::Unprotect("
        "$enc, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)\n"
        "[Console]::Out.Write([Convert]::ToBase64String($dec))\n"
    )
    env = dict(os.environ)
    env["_RIME_DPAPI_PATH"] = str(in_path)
    proc = _run_powershell_encoded(ps_script, env=env, timeout=15)
    if proc.returncode == 0 and proc.stdout:
        try:
            raw_bytes = base64.b64decode(proc.stdout.strip().encode("ascii"))
            return raw_bytes.decode("utf-8").strip()
        except Exception:
            return None
    return None


def _linux_key_file() -> Path:
    return Path.home() / ".config" / "rime-config" / "crypt.key"


def save_crypt_key(key_hex: str, rime_dir: Optional[Path] = None) -> bool:
    if not is_valid_key_hex(key_hex):
        return False
    if os.environ.get("RIME_DISABLE_OS_KEYSTORE") == "1":
        return True
    plat = get_platform()
    rime_dir = rime_dir or get_rime_dir(plat)
    try:
        if plat == "Darwin":
            account = os.environ.get("USER") or getpass.getuser()
            proc = subprocess.run(
                [
                    "security",
                    "add-generic-password",
                    "-U",
                    "-s",
                    KEYCHAIN_SERVICE_NEW,
                    "-a",
                    account,
                    "-w",
                    key_hex,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return proc.returncode == 0
        if plat == "Windows":
            return _dpapi_protect_windows(key_hex, rime_dir / ".crypt_key.dpapi")
        if shutil.which("secret-tool"):
            account = os.environ.get("USER") or getpass.getuser()
            proc = subprocess.run(
                [
                    "secret-tool",
                    "store",
                    "--label=Rime Config Crypt Key",
                    "service",
                    KEYCHAIN_SERVICE_NEW,
                    "account",
                    account,
                ],
                input=key_hex,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                return True
        kf = _linux_key_file()
        kf.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(kf.parent, 0o700)
        kf.write_text(key_hex + "\n", encoding="utf-8")
        os.chmod(kf, 0o600)
        return True
    except Exception:
        return False


def delete_crypt_key(rime_dir: Optional[Path] = None) -> None:
    if os.environ.get("RIME_DISABLE_OS_KEYSTORE") == "1":
        return
    plat = get_platform()
    rime_dir = rime_dir or get_rime_dir(plat)
    try:
        if plat == "Darwin":
            subprocess.run(
                ["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE_NEW],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        elif plat == "Windows":
            dpapi = rime_dir / ".crypt_key.dpapi"
            if dpapi.exists():
                dpapi.unlink()
        else:
            if shutil.which("secret-tool"):
                subprocess.run(
                    ["secret-tool", "clear", "service", KEYCHAIN_SERVICE_NEW],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
            kf = _linux_key_file()
            if kf.exists():
                kf.unlink()
    except Exception:
        pass


def _read_os_crypt_key(rime_dir: Path) -> Optional[str]:
    plat = get_platform()
    try:
        if plat == "Darwin":
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE_NEW, "-w"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip()
                if is_valid_key_hex(val):
                    return val.lower()
            return None
        if plat == "Windows":
            val = _dpapi_unprotect_windows(rime_dir / ".crypt_key.dpapi")
            if is_valid_key_hex(val):
                return val.lower()  # type: ignore[union-attr]
            return None
        if shutil.which("secret-tool"):
            proc = subprocess.run(
                ["secret-tool", "lookup", "service", KEYCHAIN_SERVICE_NEW],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip()
                if is_valid_key_hex(val):
                    return val.lower()
        kf = _linux_key_file()
        if kf.is_file():
            val = kf.read_text(encoding="utf-8").strip()
            if is_valid_key_hex(val):
                return val.lower()
    except Exception:
        pass
    return None


def _migrate_legacy_passphrase(rime_dir: Path) -> Optional[str]:
    """无感迁移旧版凭据 (macOS rime-vault / Windows .vault_pass.dpapi / 明文 .vault_pass)。"""
    plat = get_platform()
    legacy_pass: Optional[str] = None
    legacy_plain = rime_dir / ".vault_pass"

    try:
        if plat == "Darwin":
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE_LEGACY, "-w"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                legacy_pass = proc.stdout.strip()
        elif plat == "Windows":
            val = _dpapi_unprotect_windows(rime_dir / ".vault_pass.dpapi")
            if val:
                legacy_pass = val
    except Exception:
        pass

    if not legacy_pass and legacy_plain.is_file():
        try:
            txt = legacy_plain.read_text(encoding="utf-8", errors="ignore").strip()
            if txt:
                legacy_pass = txt
        except OSError:
            pass

    if not legacy_pass:
        return None

    key_hex = derive_master_key_hex(legacy_pass)
    saved = save_crypt_key(key_hex, rime_dir)
    if saved and legacy_plain.is_file():
        try:
            legacy_plain.unlink()
        except OSError:
            pass
    return key_hex


def load_crypt_key(allow_migrate: bool = True, rime_dir: Optional[Path] = None) -> Optional[str]:
    env_key = os.environ.get("RIME_CRYPT_KEY", "").strip()
    if is_valid_key_hex(env_key):
        return env_key.lower()

    env_pass = os.environ.get("RIME_VAULT_PASS", "").strip()
    if env_pass:
        return derive_master_key_hex(env_pass)

    if os.environ.get("RIME_DISABLE_OS_KEYSTORE") == "1":
        return None

    rime_dir = rime_dir or get_rime_dir()
    key = _read_os_crypt_key(rime_dir)
    if key:
        return key

    if allow_migrate:
        return _migrate_legacy_passphrase(rime_dir)
    return None


def encrypt_bytes(data: bytes, key_hex: str) -> bytes:
    if not data:
        return b""
    if data.startswith(MAGIC_HEADER):
        return data
    if not is_valid_key_hex(key_hex):
        raise ValueError("无效的加密密钥格式")

    # 统一 UTF-8 文本换行符为 LF，确保 Windows 与 macOS 对同一明文产出完全一致的密文
    try:
        data.decode("utf-8")
        data = data.replace(b"\r\n", b"\n")
    except UnicodeDecodeError:
        pass

    k_enc_hex = key_hex[:64]
    k_mac = bytes.fromhex(key_hex[64:])
    iv = hmac.new(k_mac, b"SIV-v1\x00" + data, hashlib.sha256).digest()[:16]

    openssl_bin = find_openssl()
    proc = subprocess.run(
        [openssl_bin, "enc", "-aes-256-ctr", "-K", k_enc_hex, "-iv", iv.hex(), "-nosalt"],
        input=data,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"OpenSSL 加密失败 (exit={proc.returncode})")

    ct = proc.stdout
    tag = hmac.new(k_mac, b"TAG-v1\x00" + iv + ct, hashlib.sha256).digest()
    return MAGIC_HEADER + base64.encodebytes(iv + tag + ct)


def decrypt_bytes(raw: bytes, key_hex: str) -> bytes:
    if not raw.startswith(MAGIC_HEADER):
        return raw
    if not is_valid_key_hex(key_hex):
        raise DecryptionError("无效的解密密钥格式")

    try:
        payload = base64.b64decode(raw[len(MAGIC_HEADER) :], validate=False)
    except Exception as exc:
        raise DecryptionError(f"密文 Base64 解码失败: {exc}") from exc

    if len(payload) < 48:
        raise DecryptionError("密文长度损坏（小于 IV+MAC 最小长度）")

    iv = payload[:16]
    tag = payload[16:48]
    ct = payload[48:]

    k_enc_hex = key_hex[:64]
    k_mac = bytes.fromhex(key_hex[64:])
    expected_tag = hmac.new(k_mac, b"TAG-v1\x00" + iv + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise DecryptionError("HMAC-SHA256 认证失败：同步口令不匹配或密文已被篡改")

    openssl_bin = find_openssl()
    proc = subprocess.run(
        [openssl_bin, "enc", "-d", "-aes-256-ctr", "-K", k_enc_hex, "-iv", iv.hex(), "-nosalt"],
        input=ct,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise DecryptionError(f"OpenSSL 解密失败 (exit={proc.returncode})")
    return proc.stdout


def cmd_git_clean(_args: argparse.Namespace) -> int:
    data = sys.stdin.buffer.read()
    if not data:
        return 0
    if data.startswith(MAGIC_HEADER):
        sys.stdout.buffer.write(data)
        return 0

    key_hex = load_crypt_key(allow_migrate=True)
    if not key_hex:
        log_err("❌ [rime-crypt] 未配置本地加密密钥，已拒绝暂存明文隐私文件！请先运行 ./rime.sh init（或设置 RIME_VAULT_PASS / RIME_CRYPT_KEY）。")
        return 1

    try:
        enc = encrypt_bytes(data, key_hex)
    except Exception as exc:
        log_err(f"❌ [rime-crypt] 加密失败: {exc}")
        return 1
    sys.stdout.buffer.write(enc)
    return 0


def cmd_git_smudge(_args: argparse.Namespace) -> int:
    raw = sys.stdin.buffer.read()
    if not raw.startswith(MAGIC_HEADER):
        sys.stdout.buffer.write(raw)
        return 0

    key_hex = load_crypt_key(allow_migrate=True)
    if not key_hex:
        log_err("ℹ️ [rime-crypt] 尚未配置密钥，保留密文检出。运行 ./rime.sh init 即可透明解锁。")
        sys.stdout.buffer.write(raw)
        return 0

    try:
        plain = decrypt_bytes(raw, key_hex)
    except DecryptionError as exc:
        log_err(f"❌ [rime-crypt] 解密失败（已熔断，拒绝产出错误明文）: {exc}")
        log_err("💡 如需重设密码，请运行 ./rime.sh init --reset-key")
        return 1
    sys.stdout.buffer.write(plain)
    return 0


def cmd_git_textconv(args: argparse.Namespace) -> int:
    target = Path(args.file)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        log_err(f"❌ [rime-crypt] 无法读取文件 {target}: {exc}")
        return 1

    if not raw.startswith(MAGIC_HEADER):
        sys.stdout.buffer.write(raw)
        return 0

    key_hex = load_crypt_key(allow_migrate=True)
    if not key_hex:
        log_err("ℹ️ [rime-crypt] 尚未配置密钥，无法渲染明文 diff。运行 ./rime.sh init 解锁。")
        sys.stdout.buffer.write(raw)
        return 0

    try:
        plain = decrypt_bytes(raw, key_hex)
    except DecryptionError as exc:
        log_err(f"❌ [rime-crypt] textconv 解密失败: {exc}")
        return 1
    sys.stdout.buffer.write(plain)
    return 0


def configure_git_filters(repo_root: Path = REPO_ROOT) -> bool:
    if not (repo_root / ".git").exists():
        return False
    py_posix = Path(sys.executable).as_posix()
    script_posix = (repo_root / "tools" / "rime_ctl.py").as_posix()
    prefix = f'"{py_posix}" "{script_posix}"'

    settings = [
        ("filter.rime-crypt.clean", f"{prefix} git-clean"),
        ("filter.rime-crypt.smudge", f"{prefix} git-smudge"),
        ("filter.rime-crypt.required", "false"),
        ("diff.rime-crypt.textconv", f"{prefix} git-textconv"),
    ]
    for k, v in settings:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "config", "--local", k, v],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            return False
    return True


def read_private_bytes(path: Path, key_hex: Optional[str] = None) -> Optional[bytes]:
    if not path.is_file():
        return None
    raw = path.read_bytes()
    if raw.startswith(MAGIC_HEADER):
        key = key_hex or load_crypt_key(allow_migrate=True)
        if not key:
            return None
        try:
            return decrypt_bytes(raw, key)
        except DecryptionError:
            return None
    return raw


# ------------------------------------------------------------------------------
# Lockfile 与上游版本检查 (upstream.lock / update-lock)
# ------------------------------------------------------------------------------

def load_lock(lock_path: Path = LOCK_FILE) -> dict:
    if not lock_path.is_file():
        raise FileNotFoundError(f"未找到上游版本锁文件: {lock_path}")
    return json.loads(lock_path.read_text(encoding="utf-8"))


def save_lock(data: dict, lock_path: Path = LOCK_FILE) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    lock_path.write_text(text, encoding="utf-8")


def _github_headers() -> Dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _query_git_head_commit(repo_url: str, branch: str) -> Optional[str]:
    proc = subprocess.run(
        ["git", "ls-remote", repo_url, f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and len(parts[0]) == 40:
            return parts[0].lower()
    return None


def _query_github_release_asset(release_api: str, asset_name: str) -> Optional[Tuple[str, Optional[str]]]:
    req = urllib.request.Request(release_api, headers=_github_headers())
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    for asset in data.get("assets", []):
        if asset.get("name") == asset_name:
            dl_url = asset.get("browser_download_url", "")
            digest = asset.get("digest", "")
            sha = None
            if isinstance(digest, str) and digest.startswith("sha256:"):
                sha = digest.split("sha256:", 1)[1].strip().lower()
            return (dl_url, sha)
    return None


def cmd_update_lock(args: argparse.Namespace) -> int:
    lock = load_lock(LOCK_FILE)
    before_snapshot = json.dumps(
        {k: v for k, v in lock.items() if k != "updated_at"}, sort_keys=True
    )
    changes: List[str] = []

    for fw_name, fw_info in lock.get("frameworks", {}).items():
        repo_url = fw_info["repo"]
        branch = fw_info.get("branch", "main")
        log_info(f"🔍 查询上游底座 {fw_name} ({branch})...")
        commit = _query_git_head_commit(repo_url, branch)
        if not commit:
            log_err(f"⚠️ 查询 {fw_name} 失败，保留锁定版本 {fw_info.get('commit', '')[:8]}")
            continue
        if commit != fw_info.get("commit"):
            old_short = (fw_info.get("commit") or "")[:8]
            fw_info["commit"] = commit
            base_repo = repo_url[:-4] if repo_url.endswith(".git") else repo_url
            fw_info["archive_url"] = f"{base_repo}/archive/{commit}.tar.gz"
            changes.append(f"{fw_name}:{old_short}->{commit[:8]}")
            log_info(f"  ⬆️ {fw_name}: {old_short} -> {commit[:8]}")
        else:
            log_info(f"  ✅ {fw_name}: 已是最新 ({commit[:8]})")

    for asset_key, asset_info in lock.get("assets", {}).items():
        api_url = asset_info["release_api"]
        asset_name = asset_info["name"]
        log_info(f"🔍 查询上游资源 {asset_key} ({asset_name})...")
        try:
            res = _query_github_release_asset(api_url, asset_name)
        except Exception as exc:
            log_err(f"⚠️ 查询 {asset_key} Release API 失败: {exc}")
            continue
        if not res:
            log_err(f"⚠️ 未在 Release 中找到资源 {asset_name}")
            continue
        dl_url, sha = res
        updated_this = False
        if dl_url and dl_url != asset_info.get("url"):
            asset_info["url"] = dl_url
            updated_this = True
        if sha and sha != asset_info.get("sha256"):
            old_sha = (asset_info.get("sha256") or "")[:8]
            asset_info["sha256"] = sha
            changes.append(f"{asset_key}:{old_sha}->{sha[:8]}")
            log_info(f"  ⬆️ {asset_key}: {old_sha} -> {sha[:8]}")
            updated_this = True
        if not updated_this:
            log_info(f"  ✅ {asset_key}: 已是最新 ({(asset_info.get('sha256') or '')[:12]})")

    after_snapshot = json.dumps(
        {k: v for k, v in lock.items() if k != "updated_at"}, sort_keys=True
    )
    if before_snapshot == after_snapshot:
        log_info("✨ upstream.lock 已是最新，无上游变更。")
        return 0

    lock["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    save_lock(lock, LOCK_FILE)
    log_info(f"✅ 已更新 upstream.lock ({', '.join(changes)})")

    if args.commit:
        summary = ", ".join(changes) if changes else "refresh"
        subprocess.run(["git", "-C", str(REPO_ROOT), "add", "upstream.lock"], check=True)
        subprocess.run(
            ["git", "-C", str(REPO_ROOT), "commit", "-m", f"chore(lock): update upstream ({summary})"],
            check=True,
        )
        log_info("✅ 已自动提交 upstream.lock 变更。")
    return 0


# ------------------------------------------------------------------------------
# 文件哈希、原子同步与增量上游缓存 (ensure_upstream_cache)
# ------------------------------------------------------------------------------

def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def cached_file_sha256(path: Path) -> Optional[str]:
    """利用 `<mtime_ns>:<size>:<sha256>` sidecar 实现 0.1ms 快速校验。"""
    if not path.is_file():
        return None
    st = path.stat()
    sidecar = Path(str(path) + ".sha256")
    if sidecar.is_file():
        try:
            parts = sidecar.read_text(encoding="utf-8").strip().split(":")
            if len(parts) == 3 and int(parts[0]) == st.st_mtime_ns and int(parts[1]) == st.st_size:
                return parts[2].lower()
        except (OSError, ValueError):
            pass
    sha = file_sha256(path)
    try:
        sidecar.write_text(f"{st.st_mtime_ns}:{st.st_size}:{sha}\n", encoding="utf-8")
    except OSError:
        pass
    return sha


def write_sha256_sidecar(path: Path, sha: str) -> None:
    try:
        st = path.stat()
        sidecar = Path(str(path) + ".sha256")
        sidecar.write_text(f"{st.st_mtime_ns}:{st.st_size}:{sha.lower()}\n", encoding="utf-8")
    except OSError:
        pass


def download_with_mirrors(
    url: str,
    dest_file: Path,
    expected_sha256: Optional[str] = None,
    quiet: bool = False,
) -> bool:
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    part_file = Path(str(dest_file) + ".part")
    part_meta = Path(str(dest_file) + ".part.sha")

    if expected_sha256:
        expected_sha256 = expected_sha256.lower()
        if part_file.exists():
            prev_sha = part_meta.read_text(encoding="utf-8").strip() if part_meta.is_file() else ""
            if prev_sha != expected_sha256:
                part_file.unlink(missing_ok=True)
        part_meta.write_text(expected_sha256 + "\n", encoding="utf-8")

    urls = [f"{mirror}{url}" if mirror else url for mirror in GITHUB_MIRRORS]
    for candidate_url in urls:
        log_info(f"   ⬇️ 正在下载: {candidate_url}", quiet=quiet)
        try:
            req = urllib.request.Request(candidate_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                h = hashlib.sha256()
                with part_file.open("wb") as fout:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        fout.write(chunk)
                        h.update(chunk)
            got_sha = h.hexdigest().lower()
            if expected_sha256 and got_sha != expected_sha256:
                log_err(f"   ⚠️ SHA-256 校验不匹配 (got {got_sha[:12]} != expected {expected_sha256[:12]})，尝试下一镜像...")
                part_file.unlink(missing_ok=True)
                continue
            os.replace(part_file, dest_file)
            part_meta.unlink(missing_ok=True)
            if expected_sha256:
                write_sha256_sidecar(dest_file, got_sha)
            return True
        except Exception as exc:
            log_err(f"   ⚠️ 下载源失败 ({exc})，尝试备选源...")
            part_file.unlink(missing_ok=True)

    return False


def _safe_extract_tarball(tar_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        # 剥离顶层单目录（例如 rime-frost-<commit>/）
        top_dirs = {m.name.split("/", 1)[0] for m in members if m.name and not m.name.startswith(".")}
        strip_prefix = (next(iter(top_dirs)) + "/") if len(top_dirs) == 1 else ""

        for member in members:
            rel_name = member.name
            if strip_prefix and rel_name.startswith(strip_prefix):
                rel_name = rel_name[len(strip_prefix) :]
            elif strip_prefix and rel_name == strip_prefix.rstrip("/"):
                continue
            if not rel_name or rel_name in (".", "./"):
                continue

            target = (dest_dir / rel_name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise RuntimeError(f"检测到非法压缩包路径穿越: {member.name}")

            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is not None:
                    with src_f, target.open("wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)


def _swap_dir_atomic(stage_dir: Path, target_dir: Path) -> None:
    backup_dir = target_dir.parent / f".{target_dir.name}.old.{os.getpid()}"
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    if target_dir.exists():
        os.replace(target_dir, backup_dir)
    try:
        os.replace(stage_dir, target_dir)
    except Exception:
        if backup_dir.exists() and not target_dir.exists():
            os.replace(backup_dir, target_dir)
        raise
    finally:
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _ensure_framework_cache(
    profile: Dict[str, str],
    lock: dict,
    cache_dir: Path,
    quiet: bool = False,
) -> Tuple[Path, str]:
    fw_name = (profile.get("RIME_FRAMEWORK") or "rime-frost").strip()
    fw_dir = cache_dir / "frameworks" / fw_name
    marker = fw_dir / ".locked_commit"

    if fw_name == "custom":
        custom_repo = (profile.get("RIME_CUSTOM_REPO") or "").strip()
        if not custom_repo:
            raise RuntimeError("RIME_FRAMEWORK=custom 但未设置 RIME_CUSTOM_REPO")
        target_commit = _query_git_head_commit(custom_repo, "main") or _query_git_head_commit(custom_repo, "master") or "HEAD"
        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == target_commit and any(
            p.name != ".locked_commit" for p in fw_dir.iterdir()
        ):
            log_info(f"✨ 自定义底座已是最新 ({target_commit[:8]})", quiet=quiet)
            return fw_dir, target_commit
        archive_url = ""
        repo_url = custom_repo
    else:
        fw_lock = lock.get("frameworks", {}).get(fw_name)
        if not fw_lock:
            raise RuntimeError(f"upstream.lock 中未定义底座框架: {fw_name}")
        target_commit = fw_lock["commit"]
        repo_url = fw_lock["repo"]
        archive_url = fw_lock.get("archive_url", "")

        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == target_commit and any(
            p.name != ".locked_commit" for p in fw_dir.iterdir()
        ):
            log_info(f"✨ 底座已是最新锁定版本 ({fw_name} @ {target_commit[:8]})", quiet=quiet)
            return fw_dir, target_commit

    log_info(f"📦 正在拉取底座缓存 {fw_name} @ {target_commit[:8]} ...", quiet=quiet)
    fw_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=f".stage_{fw_name}_", dir=str(fw_dir.parent)))
    stage_dir = stage_parent / "extracted"
    stage_dir.mkdir(parents=True, exist_ok=True)

    fetched = False
    try:
        if archive_url:
            tar_path = stage_parent / f"{fw_name}.tar.gz"
            if download_with_mirrors(archive_url, tar_path, expected_sha256=None, quiet=quiet):
                try:
                    _safe_extract_tarball(tar_path, stage_dir)
                    fetched = any(stage_dir.iterdir())
                except Exception as exc:
                    log_err(f"⚠️ 解压底座压缩包失败: {exc}")

        if not fetched:
            # 备选：浅克隆指定 commit
            for mirror in GITHUB_MIRRORS:
                clone_url = f"{mirror}{repo_url}" if mirror else repo_url
                git_tmp = stage_parent / "git_clone"
                if git_tmp.exists():
                    shutil.rmtree(git_tmp, ignore_errors=True)
                proc = subprocess.run(
                    ["git", "clone", "--depth=1", clone_url, str(git_tmp)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                    check=False,
                )
                if proc.returncode == 0:
                    if len(target_commit) == 40:
                        subprocess.run(
                            ["git", "-C", str(git_tmp), "fetch", "--depth=1", "origin", target_commit],
                            capture_output=True,
                            timeout=120,
                            check=False,
                        )
                        subprocess.run(
                            ["git", "-C", str(git_tmp), "checkout", "--detach", "FETCH_HEAD"],
                            capture_output=True,
                            timeout=60,
                            check=False,
                        )
                    shutil.rmtree(git_tmp / ".git", ignore_errors=True)
                    if stage_dir.exists():
                        shutil.rmtree(stage_dir)
                    os.replace(git_tmp, stage_dir)
                    fetched = True
                    break

        if fetched:
            (stage_dir / ".locked_commit").write_text(target_commit + "\n", encoding="utf-8")
            _swap_dir_atomic(stage_dir, fw_dir)
            log_info(f"✅ 底座缓存就绪 ({fw_name} @ {target_commit[:8]})", quiet=quiet)
            return fw_dir, target_commit
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)

    # 离线兜底：若已有旧缓存则继续使用
    if fw_dir.is_dir() and any(p.name != ".locked_commit" for p in fw_dir.iterdir()):
        old_commit = marker.read_text(encoding="utf-8").strip() if marker.is_file() else "cached"
        log_err(f"⚠️ 无法联网更新底座，回退使用本地已有缓存 ({fw_name} @ {old_commit[:8]})")
        return fw_dir, old_commit

    raise RuntimeError(f"无法拉取底座框架 {fw_name}，请检查网络连接。")


def _deduplicate_moetype(raw_moe: Path, fw_dir: Path, out_path: Path, quiet: bool = False) -> None:
    cn_dicts = fw_dir / "cn_dicts"
    rime_words: Set[str] = set()
    if cn_dicts.is_dir():
        for root, _, files in os.walk(cn_dicts):
            for fn in files:
                if fn.endswith(".dict.yaml") or fn.endswith(".txt"):
                    fp = Path(root) / fn
                    with fp.open("r", encoding="utf-8", errors="ignore") as f:
                        in_body = False
                        for line in f:
                            if line.strip() == "...":
                                in_body = True
                                continue
                            if not in_body or not line.strip() or line.startswith("#"):
                                continue
                            parts = line.split("\t")
                            if parts and parts[0].strip():
                                rime_words.add(parts[0].strip())

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.parent / f".{out_path.name}.tmp.{os.getpid()}"
    kept = 0
    removed = 0
    with raw_moe.open("r", encoding="utf-8", errors="ignore") as fin, tmp_out.open(
        "w", encoding="utf-8", newline="\n"
    ) as fout:
        in_body = False
        for line in fin:
            stripped = line.strip()
            if not in_body:
                if stripped == "...":
                    in_body = True
                    fout.write("...\n")
                elif re.match(r"^name:\s*.*$", stripped):
                    fout.write("name: moe\n")
                else:
                    fout.write(line.rstrip("\r\n") + "\n")
                continue
            if not stripped or stripped.startswith("#"):
                fout.write(line.rstrip("\r\n") + "\n")
                continue
            word = stripped.split("\t", 1)[0].strip()
            if word in rime_words:
                removed += 1
            else:
                kept += 1
                fout.write(line.rstrip("\r\n") + "\n")
    os.replace(tmp_out, out_path)
    log_info(f"🌸 MoeType 去重完成：保留独有词条 {kept:,}，剔除重复 {removed:,}", quiet=quiet)


def ensure_upstream_cache(
    profile: Dict[str, str],
    lock: dict,
    cache_dir: Path,
    quiet: bool = False,
    rime_dir: Optional[Path] = None,
) -> Dict[str, Optional[Path]]:
    fw_dir, fw_commit = _ensure_framework_cache(profile, lock, cache_dir, quiet=quiet)
    assets_dir = cache_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    result: Dict[str, Optional[Path]] = {
        "framework_dir": fw_dir,
        "wanxiang_gram": None,
        "moe_dict": None,
    }

    # 1. 万象语言模型
    if (profile.get("RIME_MODEL") or "wanxiang_lts").strip().lower() == "wanxiang_lts":
        wx_lock = lock.get("assets", {}).get("wanxiang_lts", {})
        locked_sha = (wx_lock.get("sha256") or "").lower()
        wx_url = wx_lock.get("url", "")
        wx_name = wx_lock.get("name", "wanxiang-lts-zh-hans.gram")
        cached_gram = assets_dir / wx_name

        cur_sha = cached_file_sha256(cached_gram)
        if cur_sha and locked_sha and cur_sha == locked_sha:
            log_info(f"✨ 万象语言模型已是最新锁定版本 ({locked_sha[:12]})", quiet=quiet)
            result["wanxiang_gram"] = cached_gram
        else:
            seeded = False
            local_rime_dir = rime_dir or get_rime_dir()
            local_gram = local_rime_dir / wx_name
            if locked_sha and local_gram.is_file():
                local_sha = file_sha256(local_gram).lower()
                if local_sha == locked_sha:
                    tmp_seed = assets_dir / f".{wx_name}.seed.{os.getpid()}"
                    try:
                        shutil.copy2(local_gram, tmp_seed)
                        os.replace(tmp_seed, cached_gram)
                        write_sha256_sidecar(cached_gram, local_sha)
                        log_info(f"✨ 已从本地 {local_gram} 复用万象语言模型至缓存 ({locked_sha[:12]})", quiet=quiet)
                        result["wanxiang_gram"] = cached_gram
                        seeded = True
                    finally:
                        if tmp_seed.exists():
                            tmp_seed.unlink(missing_ok=True)
            if not seeded:
                log_info("🧠 正在拉取万象 LTS 语言模型 (~382MB)...", quiet=quiet)
                if wx_url and download_with_mirrors(wx_url, cached_gram, expected_sha256=locked_sha or None, quiet=quiet):
                    log_info("✅ 万象语言模型下载并校验通过！", quiet=quiet)
                    result["wanxiang_gram"] = cached_gram
                elif cached_gram.is_file():
                    log_err("⚠️ 万象模型下载失败，回退使用本地已有缓存。")
                    result["wanxiang_gram"] = cached_gram
                else:
                    raise RuntimeError("万象语言模型首次下载失败，请检查网络连接。")

    # 2. MoeType 萌娘百科词库（按 (moetype_sha, fw_commit) 缓存去重产物）
    if (profile.get("RIME_ENABLE_MOE") or "false").strip().lower() == "true":
        moe_lock = lock.get("assets", {}).get("moetype", {})
        locked_sha = (moe_lock.get("sha256") or "").lower()
        moe_url = moe_lock.get("url", "")
        raw_moe = assets_dir / moe_lock.get("name", "toneless_moe.dict.yaml")

        cur_sha = cached_file_sha256(raw_moe)
        if not (cur_sha and locked_sha and cur_sha == locked_sha):
            log_info("🌸 正在拉取 MoeType 原始词库...", quiet=quiet)
            if moe_url and download_with_mirrors(moe_url, raw_moe, expected_sha256=locked_sha or None, quiet=quiet):
                cur_sha = locked_sha or cached_file_sha256(raw_moe)
            elif raw_moe.is_file():
                log_err("⚠️ MoeType 下载失败，回退使用本地缓存。")
            else:
                log_err("⚠️ MoeType 下载失败，跳过本次萌娘百科词库挂载。")
                raw_moe = Path("")

        if raw_moe and raw_moe.is_file():
            key_hash = hashlib.sha256(f"{cur_sha or ''}:{fw_commit}".encode("utf-8")).hexdigest()[:12]
            dedup_moe = assets_dir / f"moe.dedup.{key_hash}.dict.yaml"
            if dedup_moe.is_file():
                log_info(f"✨ MoeType 去重缓存命中 ({key_hash})", quiet=quiet)
            else:
                _deduplicate_moetype(raw_moe, fw_dir, dedup_moe, quiet=quiet)
                # 清理旧版本去重缓存
                for old_f in assets_dir.glob("moe.dedup.*.dict.yaml"):
                    if old_f.name != dedup_moe.name:
                        old_f.unlink(missing_ok=True)
            result["moe_dict"] = dedup_moe

    return result


# ------------------------------------------------------------------------------
# 画像读写与冗余过滤规则
# ------------------------------------------------------------------------------

def parse_profile_text(text: str) -> Dict[str, str]:
    profile = dict(rime_generator.DEFAULT_PROFILE)
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, v = s.split("=", 1)
            profile[k.strip()] = v.strip().strip("\"'")
    return profile


def format_profile_env(profile: Dict[str, str]) -> str:
    fw = profile.get("RIME_FRAMEWORK", "rime-frost")
    custom_repo = profile.get("RIME_CUSTOM_REPO", "")
    schema = profile.get("RIME_SCHEMA", "rime_frost")
    model = profile.get("RIME_MODEL", "wanxiang_lts")
    custom_model = profile.get("RIME_CUSTOM_MODEL_URL", "")
    moe = str(profile.get("RIME_ENABLE_MOE", "false")).strip().lower()
    cells = str(profile.get("RIME_ENABLE_CELLS", "false")).strip().lower()
    tencent = str(profile.get("RIME_ENABLE_TENCENT", "true")).strip().lower()
    custom_dict = profile.get("RIME_CUSTOM_DICT_URL", "")
    return (
        "# ==============================================================================\n"
        "# Rime 用户个性化偏好画像 (private/profile.env)\n"
        "# ==============================================================================\n"
        f'RIME_FRAMEWORK="{fw}"\n'
        f'RIME_CUSTOM_REPO="{custom_repo}"\n'
        f'RIME_SCHEMA="{schema}"\n'
        f'RIME_MODEL="{model}"\n'
        f'RIME_CUSTOM_MODEL_URL="{custom_model}"\n'
        f"RIME_ENABLE_MOE={moe}\n"
        f"RIME_ENABLE_CELLS={cells}\n"
        f"RIME_ENABLE_TENCENT={tencent}\n"
        f'RIME_CUSTOM_DICT_URL="{custom_dict}"\n'
    )


def load_active_profile(rime_dir: Path, key_hex: Optional[str] = None) -> Tuple[Dict[str, str], str]:
    candidates = [
        (PRIVATE_DIR / "profile.env", "private/profile.env"),
        (REPO_ROOT / ".rime_profile", ".rime_profile"),
        (rime_dir / ".rime_profile", f"{rime_dir}/.rime_profile"),
        (REPO_ROOT / ".rime_profile.example", ".rime_profile.example"),
    ]
    for path, label in candidates:
        if not path.is_file():
            continue
        raw = read_private_bytes(path, key_hex=key_hex)
        if raw is None:
            continue
        return parse_profile_text(raw.decode("utf-8", errors="ignore")), label
    return dict(rime_generator.DEFAULT_PROFILE), "defaults"


ALWAYS_REDUNDANT_PATTERNS = (
    "bopomofo*",
    "cangjie5*",
    "stroke*",
    "t9.*",
    "rime_frost_t9.*",
    "rime_frost_14key*",
    "rime_frost_stroke_t9*",
    "melt_eng_t9.*",
    "rime_frost_moqi*",
    "zh-moqi.gram",
    "luna_pinyin.*",
    "luna_quanpin*",
    "terra_pinyin*",
    "cn_dicts_common",
    "cn_dicts_wb",
    "symbols_caps_v.yaml",
    "others",
    "recipe.yaml",
    "trash",
    ".git",
    ".git*",
    ".github",
    ".vscode",
    ".DS_Store",
    ".locked_commit",
    "README.md",
    "LICENSE",
    "AGENTS.md",
)


def is_redundant_entry(name: str, active_schema: str, plat: str) -> bool:
    # 关键依赖永远保留：rime_frost_aux* (`` 反查) 与 radical_pinyin* (u 拆字)
    if fnmatch.fnmatch(name, "rime_frost_aux*") or fnmatch.fnmatch(name, "radical_pinyin*"):
        return False

    for pat in ALWAYS_REDUNDANT_PATTERNS:
        if fnmatch.fnmatch(name, pat):
            return True

    # 跨系统前端隔离
    if plat == "Darwin" and fnmatch.fnmatch(name, "weasel.*"):
        return True
    if plat == "Windows" and fnmatch.fnmatch(name, "squirrel.*"):
        return True
    if plat == "Linux" and (fnmatch.fnmatch(name, "weasel.*") or fnmatch.fnmatch(name, "squirrel.*")):
        return True

    # 双拼方案过滤：若当前是某种双拼，仅保留 active_schema.*，过滤其它双拼方案
    if fnmatch.fnmatch(name, "double_pinyin*") or fnmatch.fnmatch(name, "rime_frost_double_pinyin*"):
        if "double_pinyin" in active_schema:
            if name == active_schema or name.startswith(active_schema + "."):
                return False
            return True
        return True

    # 五笔方案过滤
    if fnmatch.fnmatch(name, "rime_frost_wubi86*") or fnmatch.fnmatch(name, "wubi*"):
        return "wubi" not in active_schema.lower()

    # 雾凇方案过滤
    if fnmatch.fnmatch(name, "rime_ice.*.yaml") or name == "rime_ice.userdb":
        return "rime_ice" not in active_schema.lower()

    return False


# ------------------------------------------------------------------------------
# 幂等文件对账 (apply)
# ------------------------------------------------------------------------------

def _stop_weasel_processes_windows() -> None:
    global _WEASEL_STOPPED_FOR_UNLOCK
    if os.name != "nt":
        return
    for img in ("WeaselDeployer.exe", "WeaselServer.exe"):
        subprocess.run(
            ["taskkill", "/F", "/IM", img],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    _WEASEL_STOPPED_FOR_UNLOCK = True
    time.sleep(0.5)


def _unlock_weasel_once_windows() -> bool:
    if os.name != "nt" or _WEASEL_STOPPED_FOR_UNLOCK:
        return False
    _stop_weasel_processes_windows()
    return True


def sync_file_if_changed(src: Path, dst: Path, fast_large: bool = False) -> bool:
    if dst.is_file():
        src_st = src.stat()
        dst_st = dst.stat()
        if fast_large:
            if dst_st.st_size == src_st.st_size and int(dst_st.st_mtime) == int(src_st.st_mtime):
                return False
        elif dst_st.st_size == src_st.st_size and file_sha256(src) == file_sha256(dst):
            return False

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    try:
        shutil.copy2(src, tmp)
        try:
            os.replace(tmp, dst)
        except PermissionError:
            if _unlock_weasel_once_windows():
                os.replace(tmp, dst)
            else:
                raise
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return True


def write_bytes_if_changed(data: bytes, dst: Path) -> bool:
    if dst.is_file() and dst.stat().st_size == len(data):
        if dst.read_bytes() == data:
            return False

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    try:
        tmp.write_bytes(data)
        try:
            os.replace(tmp, dst)
        except PermissionError:
            if _unlock_weasel_once_windows():
                os.replace(tmp, dst)
            else:
                raise
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return True


def remove_if_exists(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False

    def _do_remove() -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()

    try:
        _do_remove()
    except PermissionError:
        if _unlock_weasel_once_windows():
            _do_remove()
        else:
            raise
    return True


def get_installation_id(rime_dir: Path) -> str:
    inst_file = rime_dir / "installation.yaml"
    if inst_file.is_file():
        try:
            for line in inst_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"^\s*installation_id:\s*[\"']?([^\"'#\s]+)[\"']?", line)
                if m:
                    return m.group(1).strip()
        except OSError:
            pass
    host = socket.gethostname().split(".")[0]
    sanitized = re.sub(r"[^A-Za-z0-9_-]", "", host)
    return sanitized or "default"


def find_squirrel_app() -> Optional[Path]:
    override = os.environ.get("SQUIRREL_APP")
    candidates = []
    if override:
        candidates.append(Path(override))
    candidates.extend([
        Path("/Library/Input Methods/Squirrel.app"),
        Path.home() / "Library" / "Input Methods" / "Squirrel.app",
    ])
    for c in candidates:
        if c.is_dir():
            return c
    return None


def find_weasel_bins() -> Tuple[Optional[Path], Optional[Path]]:
    roots = [
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
    ]
    deployer: Optional[Path] = None
    server: Optional[Path] = None
    for root in roots:
        base = Path(root) / "Rime"
        if not base.is_dir():
            continue
        for p in sorted(base.glob("weasel-*"), reverse=True):
            d = p / "WeaselDeployer.exe"
            s = p / "WeaselServer.exe"
            if d.is_file() and deployer is None:
                deployer = d
            if s.is_file() and server is None:
                server = s
    return deployer, server


def check_build_artifacts(rime_dir: Path, plat: str, strict_frontend: bool = True) -> Tuple[bool, List[str]]:
    missing: List[str] = []
    build_dir = rime_dir / "build"

    if not (build_dir / "default.yaml").is_file():
        missing.append("build/default.yaml")

    if not list(build_dir.glob("*.schema.yaml")):
        missing.append("build/*.schema.yaml")

    if strict_frontend:
        if plat == "Darwin" and not (build_dir / "squirrel.yaml").is_file():
            missing.append("build/squirrel.yaml")
        elif plat == "Windows" and not (build_dir / "weasel.yaml").is_file():
            missing.append("build/weasel.yaml")

    frost_schema = rime_dir / "rime_frost.schema.yaml"
    if frost_schema.is_file():
        try:
            if "rime_frost_aux" in frost_schema.read_text(encoding="utf-8", errors="ignore"):
                if not (build_dir / "rime_frost_aux.table.bin").is_file():
                    missing.append("build/rime_frost_aux.table.bin")
        except OSError:
            pass

    return (len(missing) == 0), missing


def _is_macos_squirrel_enabled() -> bool:
    """检查鼠须管是否已在 macOS 启用输入源中（优先查实时 Carbon TIS，回退 defaults）。"""
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")

        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        carbon.TISCreateInputSourceList.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        carbon.TISCreateInputSourceList.restype = ctypes.c_void_p
        carbon.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        carbon.TISGetInputSourceProperty.restype = ctypes.c_void_p

        kID = ctypes.c_void_p.in_dll(carbon, "kTISPropertyInputSourceID").value
        arr = carbon.TISCreateInputSourceList(None, False)
        if arr:
            try:
                count = cf.CFArrayGetCount(arr)
                buf = ctypes.create_string_buffer(256)
                for i in range(count):
                    src = cf.CFArrayGetValueAtIndex(arr, i)
                    prop = carbon.TISGetInputSourceProperty(src, kID) if src else None
                    if prop and cf.CFStringGetCString(prop, buf, 256, 0x08000100):
                        if "im.rime.inputmethod.Squirrel" in buf.value.decode("utf-8", errors="ignore"):
                            return True
            finally:
                cf.CFRelease(arr)
    except Exception:
        pass

    proc = subprocess.run(
        ["defaults", "read", "com.apple.HIToolbox", "AppleEnabledInputSources"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return "im.rime.inputmethod.Squirrel" in proc.stdout


def _ensure_macos_enabled_input_source(quiet: bool = False) -> bool:
    if _is_macos_squirrel_enabled():
        return True

    log_info("⚠️ 鼠须管未在用户启用输入源列表中，正在自动注册...", quiet=quiet)
    subprocess.run(
        [
            "defaults",
            "write",
            "com.apple.HIToolbox",
            "AppleEnabledInputSources",
            "-array-add",
            '{InputSourceKind = "Input Mode"; "Bundle ID" = "im.rime.inputmethod.Squirrel"; "Input Mode" = "im.rime.inputmethod.Squirrel.Hans";}',
        ],
        check=False,
    )
    subprocess.run(["killall", "TextInputMenuAgent"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    time.sleep(1)
    return _is_macos_squirrel_enabled()


def _select_macos_squirrel_input_source(
    target_id: str = "im.rime.inputmethod.Squirrel.Hans",
    quiet: bool = False,
) -> bool:
    """使用 macOS Carbon TIS API 启用并选中鼠须管输入源。"""
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")

        kCFStringEncodingUTF8 = 0x08000100

        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        carbon.TISCreateInputSourceList.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        carbon.TISCreateInputSourceList.restype = ctypes.c_void_p
        carbon.TISEnableInputSource.argtypes = [ctypes.c_void_p]
        carbon.TISEnableInputSource.restype = ctypes.c_int32
        carbon.TISSelectInputSource.argtypes = [ctypes.c_void_p]
        carbon.TISSelectInputSource.restype = ctypes.c_int32

        kTISPropertyInputSourceID = ctypes.c_void_p.in_dll(carbon, "kTISPropertyInputSourceID").value
        key_cb = ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
        val_cb = ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))

        cf_target = cf.CFStringCreateWithCString(None, target_id.encode("utf-8"), kCFStringEncodingUTF8)
        if not cf_target:
            return False

        cf_dict = None
        src_list = None
        try:
            keys = (ctypes.c_void_p * 1)(kTISPropertyInputSourceID)
            vals = (ctypes.c_void_p * 1)(cf_target)
            cf_dict = cf.CFDictionaryCreate(None, keys, vals, 1, key_cb, val_cb)
            if not cf_dict:
                return False

            src_list = carbon.TISCreateInputSourceList(cf_dict, True)
            if not src_list or cf.CFArrayGetCount(src_list) < 1:
                return False

            src = cf.CFArrayGetValueAtIndex(src_list, 0)
            if not src:
                return False

            carbon.TISEnableInputSource(src)
            status = carbon.TISSelectInputSource(src)
            if status == 0:
                log_info(f"⌨️ 已激活 macOS 输入源: {target_id}", quiet=quiet)
                return True
            return False
        finally:
            if src_list:
                cf.CFRelease(src_list)
            if cf_dict:
                cf.CFRelease(cf_dict)
            cf.CFRelease(cf_target)
    except Exception:
        return False


def deploy_rime(rime_dir: Path, plat: str, quiet: bool = False, force: bool = False) -> bool:
    custom_dir = is_custom_rime_dir(rime_dir, plat)

    if plat == "Darwin":
        squirrel_app = find_squirrel_app()
        if not squirrel_app:
            log_err("❌ 未找到 Squirrel.app，请先安装鼠须管。")
            return False

        shared_dir = squirrel_app / "Contents" / "SharedSupport"
        deployer = squirrel_app / "Contents" / "MacOS" / "rime_deployer"
        squirrel_bin = squirrel_app / "Contents" / "MacOS" / "Squirrel"

        if not deployer.is_file():
            log_err(f"❌ 未找到 rime_deployer: {deployer}")
            return False

        build_dir = rime_dir / "build"
        if force and build_dir.is_dir():
            for entry in list(build_dir.iterdir()):
                remove_if_exists(entry)
        build_dir.mkdir(parents=True, exist_ok=True)
        log_info(f"🔧 正在编译 Rime 方案与词库 -> {build_dir} ...", quiet=quiet)
        proc = subprocess.run(
            [str(deployer), "--build", str(rime_dir), str(shared_dir), str(build_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            log_err(f"❌ rime_deployer 编译失败 (exit={proc.returncode}):")
            if proc.stdout.strip():
                log_err(proc.stdout.strip())
            if proc.stderr.strip():
                log_err(proc.stderr.strip())
            return False
        log_info("✅ 方案与词库编译完成", quiet=quiet)

        # Squirrel GUI --reload 固定作用于 ~/Library/Rime；自定义测试 RIME_DIR 时跳过 GUI 干扰
        if not custom_dir:
            sq_yaml = build_dir / "squirrel.yaml"
            # 始终移除旧的 build/squirrel.yaml，防止因 last_build_time 已更新导致 Squirrel --reload 跳过写入
            sq_yaml.unlink(missing_ok=True)

            pgrep = subprocess.run(
                ["pgrep", "-f", "Squirrel.app/Contents/MacOS/Squirrel"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if pgrep.returncode != 0:
                log_info("🚀 正在拉起 Squirrel 进程...", quiet=quiet)
                subprocess.run(["open", "-a", str(squirrel_app)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                for _ in range(15):
                    time.sleep(1)
                    if subprocess.run(
                        ["pgrep", "-f", "Squirrel.app/Contents/MacOS/Squirrel"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    ).returncode == 0:
                        time.sleep(1.5)
                        break

            sq_yaml.unlink(missing_ok=True)
            subprocess.run([str(squirrel_bin), "--reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

            reloaded = False
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if sq_yaml.is_file():
                    reloaded = True
                    break
                time.sleep(0.2)
            if not reloaded:
                log_err("❌ build/squirrel.yaml 刷新超时，分应用中英文切换可能未生效")
                return False

            _ensure_macos_enabled_input_source(quiet=quiet)

        ok, missing = check_build_artifacts(rime_dir, plat, strict_frontend=not custom_dir)
        if not ok:
            log_err(f"❌ 部署产物校验失败，缺失: {', '.join(missing)}")
            return False
        log_info("🎉 Rime 部署完成且产物校验通过！", quiet=quiet)
        return True

    if plat == "Windows":
        deployer, server = find_weasel_bins()
        if not deployer:
            log_err("❌ 未找到 WeaselDeployer.exe，请确认已安装小狼毫 (Weasel)。")
            return False

        # 仅在启动前清理可能卡死的旧进程，绝不在部署途中强杀！
        subprocess.run(
            ["taskkill", "/F", "/IM", "WeaselDeployer.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        log_info("🔧 正在调用 WeaselDeployer /deploy 并等待完成...", quiet=quiet)
        proc = subprocess.run([str(deployer), "/deploy"], timeout=120, check=False)
        if proc.returncode != 0:
            log_err(f"❌ WeaselDeployer /deploy 返回非零退出码: {proc.returncode}")
            return False

        if server and server.is_file():
            subprocess.Popen(
                [str(server)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )

        ok, missing = check_build_artifacts(rime_dir, plat, strict_frontend=not custom_dir)
        if not ok:
            log_err(f"❌ Windows 部署产物校验失败，缺失: {', '.join(missing)}")
            return False
        log_info("🎉 Windows 小狼毫部署完成且校验通过！", quiet=quiet)
        return True

    # Linux
    deployer_bin = shutil.which("rime_deployer")
    if deployer_bin:
        shared = os.environ.get("SHARED_DATA_DIR", "/usr/share/rime-data")
        build_dir = rime_dir / "build"
        build_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [deployer_bin, "--build", str(rime_dir), shared, str(build_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            log_err(f"❌ rime_deployer 编译失败: {proc.stderr.strip() or proc.stdout.strip()}")
            return False

    ibus_dir = Path.home() / ".config" / "ibus" / "rime"
    if not custom_dir and ibus_dir.is_dir() and ibus_dir.resolve() != rime_dir.resolve():
        for root, _, files in os.walk(rime_dir):
            rel_root = Path(root).relative_to(rime_dir)
            if rel_root.parts and rel_root.parts[0] in ("sync", "build"):
                continue
            for fn in files:
                sync_file_if_changed(Path(root) / fn, ibus_dir / rel_root / fn)

    if not custom_dir and shutil.which("fcitx5-remote"):
        subprocess.run(["fcitx5-remote", "-r"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    log_info("🎉 Linux Rime 部署完成！", quiet=quiet)
    return True


def reconcile_apply(
    force: bool = False,
    quiet: bool = False,
    no_deploy: bool = False,
    rime_dir: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
) -> Tuple[int, bool, bool]:
    """执行五层声明式幂等对账与按需部署。

    返回: (exit_code, changed, remote_userdb_changed)
    """
    global _WEASEL_STOPPED_FOR_UNLOCK
    _WEASEL_STOPPED_FOR_UNLOCK = False
    plat = get_platform()
    rime_dir = rime_dir or get_rime_dir(plat)
    cache_dir = cache_dir or get_cache_dir(plat)

    if rime_dir.exists() and rime_dir.resolve() == REPO_ROOT.resolve():
        log_err("❌ 安全保护触发：RIME_DIR 与源码仓库目录相同，已中止！")
        return 1, False, False

    rime_dir.mkdir(parents=True, exist_ok=True)
    key_hex = load_crypt_key(allow_migrate=True, rime_dir=rime_dir)
    profile, profile_src = load_active_profile(rime_dir, key_hex=key_hex)
    active_schema = (profile.get("RIME_SCHEMA") or "rime_frost").strip()
    log_info(
        f"📋 对账画像 [{profile_src}]: framework={profile['RIME_FRAMEWORK']}, "
        f"schema={active_schema}, model={profile['RIME_MODEL']}, "
        f"moe={profile['RIME_ENABLE_MOE']}, cells={profile['RIME_ENABLE_CELLS']}, "
        f"tencent={profile['RIME_ENABLE_TENCENT']}",
        quiet=quiet,
    )

    lock = load_lock(LOCK_FILE)
    cached = ensure_upstream_cache(profile, lock, cache_dir, quiet=quiet, rime_dir=rime_dir)
    fw_dir = cached["framework_dir"]
    assert fw_dir is not None

    # 目标状态清单 (rel_posix -> Path 或 bytes)，后层覆盖前层，确保每个文件只对比/写入一次！
    desired_files: Dict[str, Path] = {}
    desired_bytes: Dict[str, bytes] = {}
    large_files: Set[str] = set()
    removals: List[Path] = []

    def set_file(rel: str, src: Path, is_large: bool = False) -> None:
        desired_bytes.pop(rel, None)
        desired_files[rel] = src
        if is_large:
            large_files.add(rel)
        else:
            large_files.discard(rel)

    def set_bytes(rel: str, data: bytes) -> None:
        desired_files.pop(rel, None)
        large_files.discard(rel)
        desired_bytes[rel] = data

    # --- Layer 1: 上游底座（在映射期即过滤冗余方案） ---
    for root, dirs, files in os.walk(fw_dir):
        rel_root = Path(root).relative_to(fw_dir)
        # 在目录遍历阶段直接剪枝冗余子目录
        kept_dirs: List[str] = []
        for d in dirs:
            if not rel_root.parts and is_redundant_entry(d, active_schema, plat):
                continue
            if d in (".git", "__pycache__"):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fn in files:
            if not rel_root.parts and is_redundant_entry(fn, active_schema, plat):
                continue
            if fn in (".DS_Store", ".locked_commit"):
                continue
            rel_posix = (rel_root / fn).as_posix()
            set_file(rel_posix, Path(root) / fn)

    # --- Layer 2: 锁定二进制大模型 & 去重扩展词库 ---
    wx_gram = cached.get("wanxiang_gram")
    if wx_gram and wx_gram.is_file():
        set_file("wanxiang-lts-zh-hans.gram", wx_gram, is_large=True)
    else:
        removals.append(rime_dir / "wanxiang-lts-zh-hans.gram")

    moe_dict = cached.get("moe_dict")
    if moe_dict and moe_dict.is_file():
        set_file("moe.dict.yaml", moe_dict)
    else:
        removals.append(rime_dir / "moe.dict.yaml")
        removals.append(rime_dir / ".moe_digest")

    # --- Layer 3: 仓库公开覆盖层 ---
    public_files = (
        "rime_frost_aux.schema.yaml",
        "rime_frost_aux.dict.yaml",
        "symbols_v.yaml",
        "snippets.yaml",
    )
    for fn in public_files:
        p = REPO_ROOT / fn
        if p.is_file():
            set_file(fn, p)

    lua_dir = REPO_ROOT / "lua"
    if lua_dir.is_dir():
        for root, _, files in os.walk(lua_dir):
            rel_root = Path(root).relative_to(REPO_ROOT)
            for fn in files:
                if fn.endswith(".lua"):
                    set_file((rel_root / fn).as_posix(), Path(root) / fn)

    # 平台前端配置 + 可选用户覆盖融合 (*.user.yaml)
    frontend_cfg = "squirrel" if plat == "Darwin" else ("weasel" if plat == "Windows" else None)
    if frontend_cfg:
        base_cfg = REPO_ROOT / f"{frontend_cfg}.custom.yaml"
        if base_cfg.is_file():
            user_yaml_bytes = read_private_bytes(PRIVATE_DIR / f"{frontend_cfg}.user.yaml", key_hex=key_hex)
            if user_yaml_bytes is None:
                legacy_user = REPO_ROOT / f"{frontend_cfg}.user.yaml"
                if legacy_user.is_file():
                    user_yaml_bytes = legacy_user.read_bytes()
            if user_yaml_bytes is not None:
                with tempfile.TemporaryDirectory(prefix="rime_merge_") as td:
                    tmp_user = Path(td) / f"{frontend_cfg}.user.yaml"
                    tmp_out = Path(td) / f"{frontend_cfg}.custom.yaml"
                    tmp_user.write_bytes(user_yaml_bytes)
                    rime_generator.merge_user_yaml(str(base_cfg), str(tmp_user), str(tmp_out))
                    set_bytes(f"{frontend_cfg}.custom.yaml", tmp_out.read_bytes())
            else:
                set_file(f"{frontend_cfg}.custom.yaml", base_cfg)

    # --- Layer 4: 动态渲染层（严禁写入 REPO_ROOT！） ---
    with tempfile.TemporaryDirectory(prefix="rime_gen_") as gen_dir:
        generated_paths = rime_generator.generate_all(profile, gen_dir)
        for gp in generated_paths:
            gpath = Path(gp)
            set_bytes(gpath.name, gpath.read_bytes())

    # --- Layer 5: 私有解密层 ---
    phrase_bytes = read_private_bytes(PRIVATE_DIR / "custom_phrase.txt", key_hex=key_hex)
    if phrase_bytes is not None:
        set_bytes("custom_phrase.txt", phrase_bytes)
    elif (REPO_ROOT / "custom_phrase.example.txt").is_file():
        set_file("custom_phrase.txt", REPO_ROOT / "custom_phrase.example.txt")

    snippets_custom_bytes = read_private_bytes(PRIVATE_DIR / "snippets.custom.yaml", key_hex=key_hex)
    if snippets_custom_bytes is not None:
        set_bytes("snippets.custom.yaml", snippets_custom_bytes)
    elif (REPO_ROOT / "snippets.custom.example.yaml").is_file():
        set_file("snippets.custom.yaml", REPO_ROOT / "snippets.custom.example.yaml")

    # 统一写入对账（仅当内容真正变化时落盘）
    changed = False
    written_count = 0
    for rel, src_path in desired_files.items():
        if sync_file_if_changed(src_path, rime_dir / rel, fast_large=(rel in large_files)):
            changed = True
            written_count += 1
    for rel, content in desired_bytes.items():
        if write_bytes_if_changed(content, rime_dir / rel):
            changed = True
            written_count += 1

    # 同步其它设备的词频快照（不覆盖本机目录，也不算作编译输入，单独记录 remote_userdb_changed）
    remote_userdb_changed = False
    local_id = get_installation_id(rime_dir)
    priv_sync_dir = PRIVATE_DIR / "sync"
    if priv_sync_dir.is_dir():
        for dev_dir in sorted(priv_sync_dir.iterdir()):
            if not dev_dir.is_dir() or dev_dir.name == local_id:
                continue
            for txt_file in sorted(dev_dir.glob("*.userdb.txt")):
                dec = read_private_bytes(txt_file, key_hex=key_hex)
                if dec is None:
                    continue
                dst = rime_dir / "sync" / dev_dir.name / txt_file.name
                if write_bytes_if_changed(dec, dst):
                    remote_userdb_changed = True

    # 清理显式禁用资源 + 冗余残留（RIME_DIR 与 RIME_DIR/build）
    pruned_count = 0
    for rem in removals:
        if remove_if_exists(rem):
            changed = True
            pruned_count += 1

    protected_top = {"sync", "build", "installation.yaml", "user.yaml", ".crypt_key.dpapi"}
    for entry in list(rime_dir.iterdir()):
        if entry.name in protected_top:
            continue
        if entry.name.endswith(".userdb") and entry.name != "rime_ice.userdb":
            continue
        if is_redundant_entry(entry.name, active_schema, plat):
            if remove_if_exists(entry):
                changed = True
                pruned_count += 1

    build_dir = rime_dir / "build"
    if build_dir.is_dir():
        for entry in list(build_dir.iterdir()):
            if is_redundant_entry(entry.name, active_schema, plat):
                if remove_if_exists(entry):
                    pruned_count += 1

    if written_count > 0 or pruned_count > 0:
        log_info(f"🔄 对账完成：更新 {written_count} 个文件，清理 {pruned_count} 个冗余项", quiet=quiet)

    weasel_stopped = _WEASEL_STOPPED_FOR_UNLOCK
    _WEASEL_STOPPED_FOR_UNLOCK = False
    custom_dir = is_custom_rime_dir(rime_dir, plat)

    if no_deploy:
        if weasel_stopped and plat == "Windows" and not custom_dir:
            _, server = find_weasel_bins()
            if server and server.is_file():
                subprocess.Popen(
                    [str(server)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                )
        return 0, changed, remote_userdb_changed

    artifacts_ok, _ = check_build_artifacts(rime_dir, plat, strict_frontend=not custom_dir)
    if not changed and not force and artifacts_ok and not weasel_stopped:
        log_info("✨ 配置与词库无变化且编译产物完整，跳过重新部署", quiet=quiet)
        return 0, False, remote_userdb_changed

    ok = deploy_rime(rime_dir, plat, quiet=quiet, force=force)
    return (0 if ok else 1), changed, remote_userdb_changed


def cmd_apply(args: argparse.Namespace) -> int:
    rc, _, _ = reconcile_apply(
        force=args.force,
        quiet=args.quiet,
        no_deploy=args.no_deploy,
    )
    return rc


# ------------------------------------------------------------------------------
# 防死循环双向同步 (sync)
# ------------------------------------------------------------------------------

class SyncFileLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fp = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            try:
                if not self.lock_path.is_file() or self.lock_path.stat().st_size == 0:
                    with self.lock_path.open("ab") as init_fp:
                        if init_fp.tell() == 0:
                            init_fp.write(b"0")
                            init_fp.flush()
            except OSError:
                pass
            try:
                self._fp = self.lock_path.open("r+b")
            except OSError:
                self._fp = None
                return False
        else:
            self._fp = self.lock_path.open("a+", encoding="utf-8")
        try:
            if os.name == "nt":
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self._fp.close()
            self._fp = None
            return False

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fp.close()
            self._fp = None


def _read_cooldown(cooldown_file: Path) -> float:
    try:
        return float(cooldown_file.read_text(encoding="utf-8").strip())
    except Exception:
        return 0.0


def _write_cooldown(cooldown_file: Path) -> None:
    try:
        cooldown_file.parent.mkdir(parents=True, exist_ok=True)
        cooldown_file.write_text(f"{time.time():.3f}\n", encoding="utf-8")
    except OSError:
        pass


def _export_macos_text_replacements(quiet: bool = False) -> None:
    """macOS Send-Only：安全只读导出 iCloud 文本替换。TCC 无权限时静默保护现有文件不覆盖！"""
    db_path = Path.home() / "Library" / "KeyboardServices" / "TextReplacements.db"
    if not db_path.is_file():
        return

    phrase_map: Dict[Tuple[str, str], str] = {}
    uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        cur = conn.cursor()
        cur.execute("SELECT ZSHORTCUT, ZPHRASE FROM ZTEXTREPLACEMENTENTRY WHERE ZWASDELETED = 0;")
        for sc, phrase in cur.fetchall():
            if sc and phrase:
                sc_s = str(sc).strip()
                ph_s = str(phrase).strip()
                if sc_s and ph_s:
                    phrase_map[(ph_s, sc_s)] = "1000"
    except (sqlite3.Error, PermissionError, OSError) as exc:
        log_err(f"⚠️ 无法读取系统 TextReplacements.db（可能缺少 TCC 权限）: {exc}；保留现有 private/custom_phrase.txt 不变。")
        return
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not phrase_map:
        return

    lines = [
        "# Rime table",
        "# coding: utf-8",
        "#@/db_name\tcustom_phrase.txt",
        "#@/db_type\ttabledb",
        "#",
        "# 苹果系统「文本替换 (iCloud)」全量同步表 (全拼 26键)",
        "# 格式：文字<Tab>编码<Tab>权重",
        "#",
        "# 此行之后不能写注释",
        "",
    ]
    for (phrase, sc), weight in sorted(phrase_map.items(), key=lambda x: (x[0][1], x[0][0])):
        lines.append(f"{phrase}\t{sc}\t{weight}")
    content = ("\n".join(lines) + "\n").encode("utf-8")

    dst = PRIVATE_DIR / "custom_phrase.txt"
    if dst.is_file() and dst.read_bytes().startswith(MAGIC_HEADER):
        return
    if write_bytes_if_changed(content, dst):
        log_info(f"🍎 已更新 iCloud 文本替换短语 ({len(phrase_map)} 条)", quiet=quiet)


def normalize_snippets_yaml(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    out: List[str] = []
    blank_run = 0
    for ln in lines:
        if ln == "":
            blank_run += 1
            if blank_run <= 1:
                out.append("")
        else:
            blank_run = 0
            out.append(ln)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


def _sync_user_edited_private_files(rime_dir: Path, plat: str, quiet: bool = False) -> None:
    # 1. snippets.custom.yaml
    rime_snip = rime_dir / "snippets.custom.yaml"
    priv_snip = PRIVATE_DIR / "snippets.custom.yaml"
    example_snip = REPO_ROOT / "snippets.custom.example.yaml"

    if rime_snip.is_file():
        rime_raw = rime_snip.read_bytes()
        is_example = example_snip.is_file() and rime_raw == example_snip.read_bytes()
        if not is_example:
            priv_locked = priv_snip.is_file() and priv_snip.read_bytes().startswith(MAGIC_HEADER)
            if not priv_locked:
                should_copy = (not priv_snip.is_file()) or (
                    rime_snip.stat().st_mtime > priv_snip.stat().st_mtime + 0.5
                )
                if should_copy:
                    norm = normalize_snippets_yaml(rime_raw.decode("utf-8", errors="ignore")).encode("utf-8")
                    if write_bytes_if_changed(norm, priv_snip):
                        log_info("📝 已同步本地修改的 snippets.custom.yaml -> private/", quiet=quiet)

    # 2. *.user.yaml (squirrel.user.yaml / weasel.user.yaml)
    cfg = "squirrel" if plat == "Darwin" else ("weasel" if plat == "Windows" else None)
    if cfg:
        rime_user = rime_dir / f"{cfg}.user.yaml"
        priv_user = PRIVATE_DIR / f"{cfg}.user.yaml"
        if rime_user.is_file():
            priv_locked = priv_user.is_file() and priv_user.read_bytes().startswith(MAGIC_HEADER)
            if not priv_locked and (
                not priv_user.is_file() or rime_user.stat().st_mtime > priv_user.stat().st_mtime + 0.5
            ):
                if sync_file_if_changed(rime_user, priv_user):
                    log_info(f"🎨 已同步本地 {cfg}.user.yaml -> private/", quiet=quiet)


def _trigger_frontend_userdb_sync(plat: str, quiet: bool = False) -> None:
    if plat == "Darwin":
        app = find_squirrel_app()
        if app:
            sq_bin = app / "Contents" / "MacOS" / "Squirrel"
            if sq_bin.is_file():
                log_info("🔄 触发 Squirrel --sync 导出/合并词频...", quiet=quiet)
                subprocess.run([str(sq_bin), "--sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                time.sleep(1.5)
    elif plat == "Windows":
        deployer, _ = find_weasel_bins()
        if deployer:
            log_info("🔄 触发 WeaselDeployer /sync 导出/合并词频...", quiet=quiet)
            subprocess.run([str(deployer), "/sync"], timeout=60, check=False)
    else:
        mgr = shutil.which("rime_dict_manager")
        if mgr:
            subprocess.run([mgr, "-s"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _has_dirty_non_private_tracked_changes(repo_root: Path = REPO_ROOT) -> bool:
    """检查仓库中是否存在 private/ 之外的已跟踪修改、暂存或冲突变更。"""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return False
    tokens = proc.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        paths = [entry[3:]]
        if ("R" in xy or "C" in xy) and i < len(tokens):
            paths.append(tokens[i])
            i += 1
        if xy in ("??", "!!"):
            continue
        for p in paths:
            if p != "private" and not p.startswith("private/"):
                return True
    return False


def cmd_sync(args: argparse.Namespace) -> int:
    plat = get_platform()
    rime_dir = get_rime_dir(plat)
    cache_dir = get_cache_dir(plat)
    quiet = args.quiet

    lock = SyncFileLock(cache_dir / "sync.lock")
    if not lock.acquire():
        log_info("⏳ 检测到另一个 sync 进程正在运行，本次跳过。", quiet=quiet)
        return 0

    cooldown_file = cache_dir / "sync.cooldown"
    try:
        if args.auto:
            elapsed = time.time() - _read_cooldown(cooldown_file)
            if 0 <= elapsed < SYNC_COOLDOWN_SECONDS:
                log_info(f"⏳ 冷却保护期内 ({elapsed:.1f}s < {SYNC_COOLDOWN_SECONDS:.0f}s)，跳过本次自动触发。", quiet=quiet)
                return 0

        key_hex = load_crypt_key(allow_migrate=True, rime_dir=rime_dir)
        if key_hex:
            configure_git_filters(REPO_ROOT)

        # Step 1: macOS Send-Only iCloud Text Replacements
        if plat == "Darwin":
            _export_macos_text_replacements(quiet=quiet)

        # Step 2: Sync user-edited snippets.custom.yaml & *.user.yaml
        _sync_user_edited_private_files(rime_dir, plat, quiet=quiet)

        # Step 3: Per-device UserDB Export
        local_id = get_installation_id(rime_dir)
        if not args.auto and not is_custom_rime_dir(rime_dir, plat):
            _trigger_frontend_userdb_sync(plat, quiet=quiet)

        profile, _ = load_active_profile(rime_dir, key_hex=key_hex)
        active_schema = (profile.get("RIME_SCHEMA") or "rime_frost").strip()

        local_sync_src = rime_dir / "sync" / local_id
        local_sync_dst = PRIVATE_DIR / "sync" / local_id
        if local_sync_src.is_dir():
            for txt_f in sorted(local_sync_src.glob("*.userdb.txt")):
                stem_base = txt_f.name.replace(".userdb.txt", "")
                if is_redundant_entry(f"{stem_base}.userdb", active_schema, plat) or stem_base == "luna_pinyin":
                    continue
                sync_file_if_changed(txt_f, local_sync_dst / txt_f.name)

        # Step 4: Git Pull -> Commit -> Push
        if (REPO_ROOT / ".git").exists():
            if args.auto and _has_dirty_non_private_tracked_changes(REPO_ROOT):
                log_info("⏸️ 检测到公共配置/脚本有未提交修改，后台自动同步跳过 Git 操作", quiet=quiet)
            else:
                pull_proc = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "pull", "--rebase", "--autostash", "origin", "main"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if pull_proc.returncode != 0:
                    git_dir = REPO_ROOT / ".git"
                    if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
                        subprocess.run(["git", "-C", str(REPO_ROOT), "rebase", "--abort"], check=False)
                    err_msg = pull_proc.stderr.strip() or pull_proc.stdout.strip()
                    log_err(f"❌ Git pull --rebase 失败（已自动中止变基，仓库保持安全）:\n{err_msg}")
                    notify_user("Rime 同步失败", "Git 拉取冲突，请在终端运行 ./rime.sh sync 检查")
                    return 1

                if key_hex and PRIVATE_DIR.is_dir():
                    add_proc = subprocess.run(
                        ["git", "-C", str(REPO_ROOT), "add", "private/"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                    )
                    if add_proc.returncode != 0:
                        log_err(f"❌ git add private/ 失败:\n{add_proc.stderr.strip()}")
                        return 1

                    diff_rc = subprocess.run(
                        ["git", "-C", str(REPO_ROOT), "diff", "--cached", "--quiet"],
                        check=False,
                    ).returncode
                    if diff_rc == 1:
                        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        commit_msg = f"🔒Sync:[Private] {local_id} {ts}"
                        c_proc = subprocess.run(
                            ["git", "-C", str(REPO_ROOT), "commit", "-m", commit_msg],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            check=False,
                        )
                        if c_proc.returncode != 0:
                            log_err(f"❌ git commit 失败:\n{c_proc.stderr.strip()}")
                            return 1

                        pushed = False
                        for attempt in range(3):
                            p_proc = subprocess.run(
                                ["git", "-C", str(REPO_ROOT), "push", "origin", "main"],
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                                check=False,
                            )
                            if p_proc.returncode == 0:
                                pushed = True
                                break
                            if attempt < 2:
                                subprocess.run(
                                    ["git", "-C", str(REPO_ROOT), "pull", "--rebase", "--autostash", "origin", "main"],
                                    capture_output=True,
                                    check=False,
                                )
                                time.sleep(2)
                        if pushed:
                            log_info(f"🎉 已加密提交并推送到远端 ({commit_msg})", quiet=quiet)
                            notify_user("Rime 同步成功", f"{local_id} 隐私词频与短语已安全同步")
                        else:
                            log_err("⚠️ Git push 失败，提交已保留在本地，下次联网将自动推送。")
                            return 1
                    else:
                        log_info("✨ private/ 无新增改动。", quiet=quiet)

        # Step 5: Converge Local State
        rc, _, remote_userdb_changed = reconcile_apply(
            force=False,
            quiet=quiet,
            no_deploy=False,
            rime_dir=rime_dir,
            cache_dir=cache_dir,
        )
        if remote_userdb_changed and not is_custom_rime_dir(rime_dir, plat):
            _write_cooldown(cooldown_file)
            _trigger_frontend_userdb_sync(plat, quiet=quiet)
        _write_cooldown(cooldown_file)
        return rc
    finally:
        lock.release()


# ------------------------------------------------------------------------------
# 初始化与跨平台守护进程配置 (init)
# ------------------------------------------------------------------------------

def _find_sample_encrypted_private_file() -> Optional[Path]:
    if not PRIVATE_DIR.is_dir():
        return None
    for p in sorted(PRIVATE_DIR.rglob("*")):
        if p.is_file():
            try:
                with p.open("rb") as f:
                    if f.read(len(MAGIC_HEADER)) == MAGIC_HEADER:
                        return p
            except OSError:
                pass
    return None


def _unlock_or_setup_key(auto: bool, reset_key: bool, rime_dir: Path) -> Optional[str]:
    if reset_key:
        delete_crypt_key(rime_dir)

    sample_enc = _find_sample_encrypted_private_file()
    sample_raw = sample_enc.read_bytes() if sample_enc else None

    key_hex = load_crypt_key(allow_migrate=True, rime_dir=rime_dir)
    if key_hex and sample_raw:
        try:
            decrypt_bytes(sample_raw, key_hex)
            log_info("✅ 已验证本地加密密钥与仓库密文匹配！")
            return key_hex
        except DecryptionError:
            log_err("⚠️ 本地缓存密钥无法解密仓库中的密文文件，需要重新输入口令。")
            if auto or not sys.stdin.isatty():
                return None
            delete_crypt_key(rime_dir)
            key_hex = None
    elif key_hex:
        log_info("✅ 已就绪本地加密密钥。")
        return key_hex

    if auto or not sys.stdin.isatty():
        if sample_raw:
            log_err("⚠️ 自动模式下未提供 RIME_VAULT_PASS / RIME_CRYPT_KEY，仓库私有密文将保持锁定状态。")
        return None

    print("\n" + "=" * 56)
    print("🔐 Rime 私有配置端到端加密密钥设置 (AES-256-CTR + HMAC)")
    print("   多台设备输入相同同步密码即可透明互通（密码绝不明文落盘）。")
    print("=" * 56)

    while True:
        pw = getpass.getpass("[Key] 请输入同步密码（留空跳过加密）: ").strip()
        if not pw:
            print("⚠️ 已跳过密钥设置。")
            return None

        derived = derive_master_key_hex(pw)
        if sample_raw:
            try:
                decrypt_bytes(sample_raw, derived)
                print("✅ 密码验证通过！（已成功试解密仓库密文）")
                save_crypt_key(derived, rime_dir)
                return derived
            except DecryptionError:
                print("❌ 密码错误，无法解密仓库中的现有密文，请重试！")
                continue
        else:
            pw2 = getpass.getpass("[Key] 请再次输入同步密码以确认: ").strip()
            if pw != pw2:
                print("❌ 两次输入不一致，请重新输入！")
                continue
            save_crypt_key(derived, rime_dir)
            print("✅ 密钥已安全存入系统凭据库（Keychain / DPAPI）！")
            return derived


def _smudge_locked_tracked_private_files() -> None:
    if not (REPO_ROOT / ".git").exists() or not PRIVATE_DIR.is_dir():
        return
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "private/"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return
    locked_files: List[str] = []
    for rel in proc.stdout.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        p = REPO_ROOT / rel
        if p.is_file():
            try:
                with p.open("rb") as f:
                    if f.read(len(MAGIC_HEADER)) == MAGIC_HEADER:
                        locked_files.append(rel)
            except OSError:
                pass
    if locked_files:
        for rel in locked_files:
            (REPO_ROOT / rel).unlink(missing_ok=True)
        subprocess.run(
            ["git", "-C", str(REPO_ROOT), "checkout", "-f", "HEAD", "--", *locked_files],
            check=False,
        )
        log_info(f"🔓 已透明解锁 {len(locked_files)} 个受保护私有文件。")


def _install_frontend_if_missing(plat: str) -> None:
    if plat == "Darwin":
        was_installed = find_squirrel_app() is not None
        if was_installed:
            log_info("✅ 检测到已安装 Squirrel (鼠须管)")
        else:
            log_info("🔍 未检测到 Squirrel，正在尝试自动安装...")
            if shutil.which("brew"):
                subprocess.run(["brew", "install", "--cask", "squirrel"], check=False)
            else:
                log_err("⚠️ 未安装 Homebrew，请手动从 https://github.com/rime/squirrel/releases 安装 Squirrel。")
        app = find_squirrel_app()
        if app:
            already_enabled = was_installed and _is_macos_squirrel_enabled()
            if not already_enabled:
                sq_bin = app / "Contents" / "MacOS" / "Squirrel"
                if sq_bin.is_file():
                    subprocess.run([str(sq_bin), "--register-input-source"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                    subprocess.run([str(sq_bin), "--enable-input-source"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    elif plat == "Windows":
        deployer, _ = find_weasel_bins()
        if deployer:
            log_info("✅ 检测到已安装小狼毫 (Weasel)")
        elif shutil.which("winget"):
            log_info("📦 正在通过 winget 安装小狼毫 (Weasel)...")
            subprocess.run(
                ["winget", "install", "--id", "Rime.Weasel", "-e", "--accept-package-agreements", "--accept-source-agreements"],
                check=False,
            )
    else:
        if not shutil.which("fcitx5") and not shutil.which("ibus"):
            log_info("ℹ️ 未检测到 fcitx5 或 ibus，请通过系统包管理器安装 fcitx5-rime。")


WINDOWS_FONT_REGISTRY_MAP: Dict[str, List[str]] = {
    "SourceHanSerifSC-Heavy.otf": [
        "Source Han Serif SC Heavy (OpenType)",
        "思源宋体 Heavy (OpenType)",
    ],
    "SourceHanSerifTC-Heavy.otf": [
        "Source Han Serif TC Heavy (OpenType)",
    ],
    "SymbolsNerdFont-Regular.ttf": [
        "Symbols Nerd Font (TrueType)",
    ],
    "SymbolsNerdFontMono-Regular.ttf": [
        "Symbols Nerd Font Mono (TrueType)",
    ],
}


def _install_fonts_if_missing(plat: str) -> None:
    fonts_src = REPO_ROOT / "fonts"
    if not fonts_src.is_dir():
        return
    font_files = [p for p in sorted(fonts_src.iterdir()) if p.is_file() and p.suffix.lower() in (".otf", ".ttf")]
    if not font_files:
        return

    if plat == "Darwin":
        dst_dir = Path.home() / "Library" / "Fonts"
        dst_dir.mkdir(parents=True, exist_ok=True)
        installed_any = False
        for ff in font_files:
            if (dst_dir / ff.name).is_file() or (Path("/Library/Fonts") / ff.name).is_file():
                continue
            shutil.copy2(ff, dst_dir / ff.name)
            installed_any = True
        if installed_any:
            log_info("🔤 已安装思源宋体与 Symbols Nerd Font，正在刷新 macOS 字体缓存...")
            for ff in font_files:
                target = dst_dir / ff.name
                if target.is_file():
                    target.touch()
            subprocess.run(["killall", "fontd"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            log_info("✅ 字体已安装，跳过。")
    elif plat == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        win_dir = os.environ.get("WINDIR", r"C:\Windows")
        user_fonts = Path(local_app) / "Microsoft" / "Windows" / "Fonts"
        sys_fonts = Path(win_dir) / "Fonts"
        missing = [ff for ff in font_files if not (user_fonts / ff.name).is_file() and not (sys_fonts / ff.name).is_file()]
        if not missing:
            log_info("✅ Windows 字体已安装，跳过。")
            return
        user_fonts.mkdir(parents=True, exist_ok=True)
        ps_lines: List[str] = [
            "$regPath = 'HKCU:\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts'",
            "if (-not (Test-Path $regPath)) { New-Item -Path $regPath -Force | Out-Null }",
        ]
        for ff in missing:
            dst = user_fonts / ff.name
            shutil.copy2(ff, dst)
            ext_label = "OpenType" if ff.suffix.lower() == ".otf" else "TrueType"
            reg_names = WINDOWS_FONT_REGISTRY_MAP.get(ff.name, [f"{ff.stem} ({ext_label})"])
            ps_path = str(dst).replace("'", "''")
            for rname in reg_names:
                ps_name = rname.replace("'", "''")
                ps_lines.append(
                    f"Set-ItemProperty -Path $regPath -Name '{ps_name}' -Value '{ps_path}' -Force -ErrorAction SilentlyContinue"
                )
        _run_powershell_encoded("\n".join(ps_lines) + "\n", timeout=30)
        log_info(f"🔤 已安装并精准注册 {len(missing)} 个字体文件！")
    else:
        dst_dir = Path.home() / ".local" / "share" / "fonts"
        dst_dir.mkdir(parents=True, exist_ok=True)
        installed_any = False
        for ff in font_files:
            if (dst_dir / ff.name).is_file() or (Path("/usr/share/fonts") / ff.name).is_file():
                continue
            shutil.copy2(ff, dst_dir / ff.name)
            installed_any = True
        if installed_any and shutil.which("fc-cache"):
            subprocess.run(["fc-cache", "-f", str(dst_dir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _run_profile_wizard(auto: bool, skip_wizard: bool, rime_dir: Path) -> None:
    target = PRIVATE_DIR / "profile.env"
    if target.is_file():
        return

    # 优先平滑迁移旧 .rime_profile
    for legacy in (REPO_ROOT / ".rime_profile", rime_dir / ".rime_profile"):
        if legacy.is_file():
            PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy, target)
            log_info(f"📋 已从 {legacy.name} 迁移用户画像至 private/profile.env")
            return

    profile = dict(rime_generator.DEFAULT_PROFILE)
    if auto or skip_wizard or not sys.stdin.isatty():
        PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
        target.write_text(format_profile_env(profile), encoding="utf-8")
        log_info("📋 已生成默认画像 private/profile.env")
        return

    print("\n" + "=" * 56)
    print("🛠️  Rime 个性化配置向导（直接回车采用推荐默认值）")
    print("=" * 56)

    print("\n【第 1 步】底座框架:")
    print("  1. 白霜拼音 (rime-frost) [推荐]")
    print("  2. 雾凇拼音 (rime-ice)")
    print("  3. 自定义 GitHub 仓库")
    fw_c = input("👉 请选择 [1-3, 默认 1]: ").strip() or "1"
    if fw_c == "2":
        profile["RIME_FRAMEWORK"] = "rime-ice"
        profile["RIME_SCHEMA"] = "rime_ice"
    elif fw_c == "3":
        owner_repo = input("👉 请输入 GitHub 仓库 (owner/repo): ").strip()
        if owner_repo:
            profile["RIME_FRAMEWORK"] = "custom"
            profile["RIME_CUSTOM_REPO"] = f"https://github.com/{owner_repo}.git"
    else:
        profile["RIME_FRAMEWORK"] = "rime-frost"

    if profile["RIME_FRAMEWORK"] == "rime-frost":
        print("\n【第 2 步】主输入模式:")
        print("  1. 经典全拼 [推荐]   2. 小鹤双拼   3. 自然码双拼   4. 微软双拼   5. 五笔 86")
        sc_c = input("👉 请选择 [1-5, 默认 1]: ").strip() or "1"
        schema_map = {
            "2": "rime_frost_double_pinyin_flypy",
            "3": "rime_frost_double_pinyin",
            "4": "rime_frost_double_pinyin_mspy",
            "5": "rime_frost_wubi86",
        }
        profile["RIME_SCHEMA"] = schema_map.get(sc_c, "rime_frost")

    print("\n【第 3 步】AI 语法语言模型:")
    print("  1. 万象 LTS (~382MB) [推荐]   2. 跳过")
    m_c = input("👉 请选择 [1-2, 默认 1]: ").strip() or "1"
    profile["RIME_MODEL"] = "none" if m_c == "2" else "wanxiang_lts"

    print("\n【第 4 步】扩展词库（多选空格分隔，例如 1 2；输入 4 全部跳过）:")
    print("  1. MoeType 萌娘百科   2. 专业细胞词库   3. 腾讯社交词库   4. 全部跳过")
    d_c = input("👉 请选择 [默认 3]: ").strip() or "3"
    if "4" in d_c:
        profile["RIME_ENABLE_MOE"] = "false"
        profile["RIME_ENABLE_CELLS"] = "false"
        profile["RIME_ENABLE_TENCENT"] = "false"
    else:
        profile["RIME_ENABLE_MOE"] = "true" if "1" in d_c else "false"
        profile["RIME_ENABLE_CELLS"] = "true" if "2" in d_c else "false"
        profile["RIME_ENABLE_TENCENT"] = "true" if "3" in d_c else "false"

    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    target.write_text(format_profile_env(profile), encoding="utf-8")
    print("✅ 画像已保存至 private/profile.env\n")


def _setup_background_automation(plat: str, rime_dir: Path) -> None:
    local_id = get_installation_id(rime_dir)
    dev_sync_dir = rime_dir / "sync" / local_id
    dev_sync_dir.mkdir(parents=True, exist_ok=True)

    if plat == "Darwin":
        launch_dir = Path.home() / "Library" / "LaunchAgents"
        launch_dir.mkdir(parents=True, exist_ok=True)
        plist_dst = launch_dir / "com.rheatin.rime.sync.plist"
        template = REPO_ROOT / "com.rheatin.rime.sync.plist"
        if not template.is_file():
            log_err("⚠️ 未找到 com.rheatin.rime.sync.plist 模板，跳过 launchd 配置。")
            return

        subprocess.run(["launchctl", "unload", str(plist_dst)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        rendered = (
            template.read_text(encoding="utf-8")
            .replace("TARGET_SCRIPT_PATH", str(REPO_ROOT / "rime.sh"))
            .replace("TARGET_DEVICE_SYNC_PATH", str(dev_sync_dir))
            .replace("TARGET_HOME_DIR", str(Path.home()))
        )
        plist_dst.write_text(rendered, encoding="utf-8")
        subprocess.run(["launchctl", "load", str(plist_dst)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        log_info(f"⚡ 已激活 macOS launchd 定时拉取与监听服务 (WatchPath: sync/{local_id}, StartInterval: 3600s)")
    elif plat == "Windows":
        # 彻底清理旧版死循环守护脚本与快捷方式，并解析用户 Startup 目录
        ps_cleanup = (
            "$startup = [Environment]::GetFolderPath('Startup')\n"
            "Remove-Item -Path (Join-Path $startup 'RimeSyncWatcher.vbs') -Force -ErrorAction SilentlyContinue\n"
            "Remove-Item -Path (Join-Path $startup 'RimeSyncWatcher.lnk') -Force -ErrorAction SilentlyContinue\n"
            "if ($env:_RIME_LEGACY_VBS) {\n"
            "    Remove-Item -Path $env:_RIME_LEGACY_VBS -Force -ErrorAction SilentlyContinue\n"
            "}\n"
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'sync_watcher\\.ps1' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }\n"
            "schtasks /delete /tn 'RimeSyncWatcher' /f 2>$null | Out-Null\n"
            "if ($startup) {\n"
            "    [Console]::Out.Write([Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($startup)))\n"
            "}\n"
        )
        cleanup_env = dict(os.environ)
        cleanup_env["_RIME_LEGACY_VBS"] = str(rime_dir / "RimeSyncWatcher.vbs")
        cleanup_proc = _run_powershell_encoded(ps_cleanup, env=cleanup_env, timeout=30)

        startup_dir: Optional[Path] = None
        if cleanup_proc.returncode == 0 and cleanup_proc.stdout.strip():
            try:
                startup_str = base64.b64decode(cleanup_proc.stdout.strip().encode("ascii")).decode("utf-8").strip()
                if startup_str:
                    startup_dir = Path(startup_str)
            except Exception:
                startup_dir = None
        if startup_dir is None:
            appdata = os.environ.get("APPDATA")
            if appdata:
                startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"

        # 注册干净的每小时 + 登录自动拉取计划任务（无管理员权限时登录触发平滑回退为一次性 Startup VBS）
        rime_ps1 = REPO_ROOT / "rime.ps1"
        task_cmd = f'powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{rime_ps1}" sync -Auto'
        subprocess.run(
            ["schtasks", "/create", "/tn", "RimeConfigPullSync", "/tr", task_cmd, "/sc", "hourly", "/mo", "1", "/f"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        logon_proc = subprocess.run(
            ["schtasks", "/create", "/tn", "RimeConfigLogonSync", "/tr", task_cmd, "/sc", "onlogon", "/f"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        logon_vbs = (startup_dir / "RimeConfigLogonSync.vbs") if startup_dir else None
        if logon_proc.returncode == 0:
            if logon_vbs and logon_vbs.exists():
                try:
                    logon_vbs.unlink()
                except OSError:
                    pass
            log_info("⚡ 已清理旧版 Windows 监听进程并注册 RimeConfigPullSync / RimeConfigLogonSync 计划任务")
        else:
            if logon_vbs is not None:
                try:
                    logon_vbs.parent.mkdir(parents=True, exist_ok=True)
                    vbs_cmd = task_cmd.replace('"', '""')
                    vbs_content = f'CreateObject("WScript.Shell").Run "{vbs_cmd}", 0, False\r\n'
                    vbs_enc = "ascii" if vbs_content.isascii() else "utf-16"
                    logon_vbs.write_text(vbs_content, encoding=vbs_enc)
                    log_info(
                        "⚡ 已清理旧版 Windows 监听进程，注册每小时计划任务 RimeConfigPullSync，"
                        "并写入一次性登录触发器 RimeConfigLogonSync.vbs（标准用户模式）"
                    )
                except OSError as exc:
                    log_err(f"⚠️ 写入登录启动项 RimeConfigLogonSync.vbs 失败: {exc}")
            else:
                log_info("⚡ 已清理旧版 Windows 监听进程并注册每小时计划任务 RimeConfigPullSync")


def cmd_init(args: argparse.Namespace) -> int:
    plat = get_platform()
    rime_dir = get_rime_dir(plat)
    cache_dir = get_cache_dir(plat)
    custom_dir = is_custom_rime_dir(rime_dir, plat)

    log_info("🚀 开始初始化 Rime 声明式运维环境...")
    configure_git_filters(REPO_ROOT)

    key_hex = _unlock_or_setup_key(auto=args.auto, reset_key=args.reset_key, rime_dir=rime_dir)
    if key_hex:
        _smudge_locked_tracked_private_files()

    if not custom_dir:
        _install_frontend_if_missing(plat)
        _install_fonts_if_missing(plat)

    _run_profile_wizard(auto=args.auto, skip_wizard=args.skip_wizard, rime_dir=rime_dir)

    if not custom_dir:
        _write_cooldown(cache_dir / "sync.cooldown")
        _setup_background_automation(plat, rime_dir)

    rc, _, _ = reconcile_apply(
        force=False,
        quiet=False,
        no_deploy=args.no_deploy,
        rime_dir=rime_dir,
        cache_dir=cache_dir,
    )
    if rc == 0:
        if plat == "Darwin" and not custom_dir:
            _select_macos_squirrel_input_source(quiet=False)
        log_info("🎉 Rime 初始化与首次对账部署全部完成！")
    return rc


# ------------------------------------------------------------------------------
# 状态诊断面板 (status)
# ------------------------------------------------------------------------------

def _git_config_get(key: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "config", "--local", "--get", key],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def cmd_status(_args: argparse.Namespace) -> int:
    plat = get_platform()
    rime_dir = get_rime_dir(plat)
    cache_dir = get_cache_dir(plat)
    key_hex = load_crypt_key(allow_migrate=False, rime_dir=rime_dir)
    profile, profile_src = load_active_profile(rime_dir, key_hex=key_hex)

    try:
        lock = load_lock(LOCK_FILE)
    except Exception:
        lock = {}

    fw_name = profile.get("RIME_FRAMEWORK", "rime-frost")
    fw_locked = (lock.get("frameworks", {}).get(fw_name, {}).get("commit") or "-")[:12]
    fw_marker = cache_dir / "frameworks" / fw_name / ".locked_commit"
    fw_cached = (fw_marker.read_text(encoding="utf-8").strip()[:12]) if fw_marker.is_file() else "not cached"
    fw_state = "up-to-date" if fw_cached == fw_locked and fw_locked != "-" else ("stale" if fw_cached != "not cached" else "not cached")

    wx_locked = (lock.get("assets", {}).get("wanxiang_lts", {}).get("sha256") or "-")[:12]
    wx_cached_path = cache_dir / "assets" / "wanxiang-lts-zh-hans.gram"
    wx_cached_sha = (cached_file_sha256(wx_cached_path) or "")[:12]
    wx_state = "disabled" if profile.get("RIME_MODEL") != "wanxiang_lts" else (
        "up-to-date" if wx_cached_sha == wx_locked else ("stale" if wx_cached_sha else "not cached")
    )

    moe_locked = (lock.get("assets", {}).get("moetype", {}).get("sha256") or "-")[:12]
    moe_cached_path = cache_dir / "assets" / "toneless_moe.dict.yaml"
    moe_cached_sha = (cached_file_sha256(moe_cached_path) or "")[:12]
    moe_state = "disabled" if profile.get("RIME_ENABLE_MOE", "").lower() != "true" else (
        "up-to-date" if moe_cached_sha == moe_locked else ("stale" if moe_cached_sha else "not cached")
    )

    filter_ok = bool(_git_config_get("filter.rime-crypt.clean") and _git_config_get("filter.rime-crypt.smudge"))

    daemon_status = "n/a"
    if plat == "Darwin":
        plist_p = Path.home() / "Library" / "LaunchAgents" / "com.rheatin.rime.sync.plist"
        loaded = subprocess.run(
            ["launchctl", "list", "com.rheatin.rime.sync"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode == 0
        daemon_status = f"loaded ({plist_p.name})" if loaded else ("installed (unloaded)" if plist_p.is_file() else "not configured")
    elif plat == "Windows":
        q = subprocess.run(
            ["schtasks", "/query", "/tn", "RimeConfigPullSync"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode == 0
        daemon_status = "scheduled (RimeConfigPullSync)" if q else "not configured"

    artifacts_ok, missing = check_build_artifacts(rime_dir, plat, strict_frontend=not is_custom_rime_dir(rime_dir, plat))
    deploy_state = "healthy" if artifacts_ok else f"missing: {', '.join(missing)}"

    rows = [
        ("OS / Platform", f"{plat} ({platform.machine()})"),
        ("Repo Root", str(REPO_ROOT)),
        ("Rime Dir", f"{rime_dir} ({'exists' if rime_dir.is_dir() else 'missing'})"),
        ("Cache Dir", str(cache_dir)),
        ("Device ID", get_installation_id(rime_dir)),
        ("Active Profile", f"{profile_src} -> {fw_name} / {profile.get('RIME_SCHEMA')}"),
        ("Features", f"model={profile.get('RIME_MODEL')}, moe={profile.get('RIME_ENABLE_MOE')}, cells={profile.get('RIME_ENABLE_CELLS')}, tencent={profile.get('RIME_ENABLE_TENCENT')}"),
        ("Lock Framework", f"{fw_name} lock={fw_locked} cache={fw_cached} [{fw_state}]"),
        ("Lock Wanxiang", f"lock={wx_locked} cache={wx_cached_sha or '-'} [{wx_state}]"),
        ("Lock MoeType", f"lock={moe_locked} cache={moe_cached_sha or '-'} [{moe_state}]"),
        ("Encryption Key", "configured" if key_hex else "missing"),
        ("Git Filter", "configured" if filter_ok else "missing"),
        ("Daemon / Task", daemon_status),
        ("Deploy Build", deploy_state),
    ]

    width = max(len(k) for k, _ in rows)
    print("=" * 72)
    print("Rime Declarative Control Plane Status")
    print("=" * 72)
    for k, v in rows:
        print(f"  {k:<{width}} : {v}")
    print("=" * 72)
    return 0


# ------------------------------------------------------------------------------
# CLI 入口
# ------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rime_ctl.py",
        description="Rime 统一声明式配置管理、加密同步与部署引擎",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化/迁移环境、密钥、配置向导、后台守护进程并部署")
    p_init.add_argument("--auto", action="store_true", help="非交互自动模式")
    p_init.add_argument("--reset-key", action="store_true", help="重置本地存储的加密密钥")
    p_init.add_argument("--skip-wizard", action="store_true", help="跳过交互式画像向导")
    p_init.add_argument("--no-deploy", action="store_true", help="仅对账不触发前端部署（用于隔离测试）")
    p_init.set_defaults(func=cmd_init)

    p_apply = sub.add_parser("apply", help="声明式幂等对账与按需部署")
    p_apply.add_argument("--force", action="store_true", help="强制重新编译部署")
    p_apply.add_argument("--quiet", "-q", action="store_true", help="静默模式")
    p_apply.add_argument("--no-deploy", action="store_true", help="仅对账不触发前端部署（用于隔离测试）")
    p_apply.set_defaults(func=cmd_apply)

    p_sync = sub.add_parser("sync", help="防死循环双向同步（Git 透明加密 + 跨端词频）")
    p_sync.add_argument("--auto", action="store_true", help="后台自动模式（受冷却保护）")
    p_sync.add_argument("--quiet", "-q", action="store_true", help="静默模式")
    p_sync.set_defaults(func=cmd_sync)

    p_lock = sub.add_parser("update-lock", help="查询上游最新版本并更新 upstream.lock")
    p_lock.add_argument("--commit", action="store_true", help="若 lockfile 有变化则自动 git commit")
    p_lock.set_defaults(func=cmd_update_lock)

    p_status = sub.add_parser("status", help="输出系统与配置健康状态表")
    p_status.set_defaults(func=cmd_status)

    p_clean = sub.add_parser("git-clean", help="Git filter clean（明文 -> RIMEENC1 确定性认证密文）")
    p_clean.set_defaults(func=cmd_git_clean)

    p_smudge = sub.add_parser("git-smudge", help="Git filter smudge（RIMEENC1 -> 明文）")
    p_smudge.set_defaults(func=cmd_git_smudge)

    p_textconv = sub.add_parser("git-textconv", help="Git diff textconv（透明明文 diff）")
    p_textconv.add_argument("file", help="待渲染文件路径")
    p_textconv.set_defaults(func=cmd_git_textconv)

    return parser


def _configure_utf8_stdio(include_stdout: bool = True) -> None:
    streams = (sys.stdout, sys.stderr) if include_stdout else (sys.stderr,)
    for stream in streams:
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    is_binary_filter = (
        any(a in ("git-clean", "git-smudge", "git-textconv") for a in raw_args)
        and not any(a in ("-h", "--help") for a in raw_args)
    )
    _configure_utf8_stdio(include_stdout=not is_binary_filter)

    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
