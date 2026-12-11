"""live_guard.py - decides whether this copy of the code is the LIVE terminal folder.

    python live_guard.py --status               # LIVE / DEV / UNKNOWN / CONFLICT and why (exit 0 only if LIVE)
    python live_guard.py --require-live NAME    # exit 0 if LIVE, else exit 3 with one line saying why
    python live_guard.py --create-marker        # OWNER ONLY, interactive: creates the LIVE_INSTANCE marker here

It is a safety catch against accidents, NOT a security boundary: the live and development folders run as the same
Windows user, so a program can still reach live files by their full path. What it does: anything that writes to a
shared outside service (the OneDrive backup, OpenIndex, Windows Task Scheduler) asks require_live() first, and a
development copy, a cloud clone, CI or a stray copy of the folder is refused.

LIVE only when ALL of these hold (checked again on every call, never cached):
  - Windows; TRADING_BOT_NOT_LIVE is not present at all (any value, even empty, switches LIVE off; nothing can
    switch it on);
  - no Git checkout in this folder or any parent, and no marker in any parent folder (even next to a valid one here);
  - the checked folder (this module's folder unless told otherwise), every parent, and data/ + backups/ (if
    present) are plain folders: no symlink, junction or other reparse point, nothing that resolves somewhere else,
    on a fixed local NTFS drive (not a network, mapped or subst drive), not inside OneDrive; data/ and backups/ must
    also really sit inside the checked folder (by file-system identity, not by comparing path text);
  - the started script and this module (the "invoked paths"): only checked for links, i.e. neither the file nor any
    folder above it may be a symlink, junction or reparse point, and a started script file must exist. The script
    is worked out once at import from sys.argv[0] (interactive, -c, -m and stdin starts have no script file); a
    script that can't be worked out, found or inspected is never skipped, it makes the answer UNKNOWN. Drive, NTFS
    and OneDrive checks are NOT applied to invoked paths; those apply to the checked folder and the destinations;
  - LIVE_INSTANCE here is a plain file (no link, no extra hard link, 1-4096 bytes) holding exactly the expected JSON
    (no duplicate keys, right types, supported schema), and its three fingerprints match THIS folder's path, THIS
    folder's file-system identity (a copied or restored folder gets a new one) and THIS machine. The opened file
    itself is checked again (type, link count, reparse flag, identity) and must be the same file that was inspected.
Anything else is not LIVE: DEV (a Git checkout without a marker), CONFLICT (marker and Git together) or UNKNOWN.
Fail closed: a file or folder that can't be inspected (permission denied, any other system error) never counts as
"absent"; it makes the answer UNKNOWN. Any error while checking means UNKNOWN. Messages never contain paths,
machine identifiers or marker contents: the marker only stores SHA-256 fingerprints, never the path or the machine
identifier themselves.

Limits (by design, documented rather than hidden): every answer is a snapshot. Between the last check and the
caller's own write a same-user program can still swap a file or folder (time-of-check/time-of-use); the guard
narrows that window and refuses whatever it can see, but it is not an operating-system security boundary. On
Windows O_NOFOLLOW does not exist, so links on the marker itself are caught by comparing the inspected and the
opened file (identity, type, reparse flag) instead.

Every operating-system lookup goes through SystemProbe, so tests replace it with synthetic values and never touch
the real machine identifier or a real marker. Standard library only; nothing here sends anything anywhere.
"""
import argparse
import hmac
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

MARKER = "LIVE_INSTANCE"
SCHEMA = "trading-bot-live-marker/1"
FORCE_OFF = "TRADING_BOT_NOT_LIVE"           # present at all (any value, even empty): never LIVE. Can't grant LIVE.
FIELDS = ("schema", "created_utc", "folder_sha256", "folder_id_sha256", "machine_sha256")
FINGERPRINTS = ("folder_sha256", "folder_id_sha256", "machine_sha256")
MAX_MARKER_BYTES = 4096
EXIT_NOT_LIVE = 3
LIVE, DEV, UNKNOWN, CONFLICT = "LIVE", "DEV", "UNKNOWN", "CONFLICT"
CHECKED_CHILDREN = ("data", "backups")       # live write destinations inside the folder
CI_VARS = ("CI", "GITHUB_ACTIONS")           # marker creation refuses on build machines (variable present)
_REPARSE_POINT = 0x400                       # FILE_ATTRIBUTE_REPARSE_POINT
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_WHY = {"folder_sha256": "the marker was made for another folder",
        "folder_id_sha256": "the marker was made for another copy of this folder (copied, moved or restored)",
        "machine_sha256": "the marker was made on another machine"}


class NotLive(RuntimeError):
    """A shared-service operation was asked for outside the verified LIVE folder."""

    def __init__(self, operation, ident):
        self.operation, self.identity = operation, ident
        super().__init__(f"Refused: {operation} only runs in the live terminal folder. "
                         f"This copy is {ident.kind}: {'; '.join(ident.reasons)}.")


class UnsafeDestination(RuntimeError):
    """A write destination failed the folder checks (link, redirect, wrong drive, OneDrive, outside its root)."""


@dataclass(frozen=True)
class Identity:
    kind: str
    reasons: tuple

    @property
    def live(self):
        return self.kind == LIVE


# ---------------------------------------------------------------- operating-system lookups (replaced in tests)
class InspectionError(OSError):
    """A file or folder could not be inspected. Never treated as "absent" (fail closed). Carries no path."""


_K32 = None


def _kernel32():
    """kernel32 with explicit argument and result types (a private handle, so other code's ctypes setup is
    untouched). Windows only."""
    global _K32
    if _K32 is None:
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetLongPathNameW.argtypes = (w.LPCWSTR, w.LPWSTR, w.DWORD)
        k.GetLongPathNameW.restype = w.DWORD
        k.GetDriveTypeW.argtypes = (w.LPCWSTR,)
        k.GetDriveTypeW.restype = w.UINT
        k.QueryDosDeviceW.argtypes = (w.LPCWSTR, w.LPWSTR, w.DWORD)
        k.QueryDosDeviceW.restype = w.DWORD
        k.GetVolumeInformationW.argtypes = (w.LPCWSTR, w.LPWSTR, w.DWORD, w.LPDWORD, w.LPDWORD, w.LPDWORD,
                                            w.LPWSTR, w.DWORD)
        k.GetVolumeInformationW.restype = w.BOOL
        _K32 = k
    return _K32


NOT_A_FILE = ("", "-c", "-m", "-")        # sys.argv[0] for interactive/stdin, python -c, python -m (early), stdin


def discover_script(argv, getcwd=os.getcwd):
    """How this Python process was started, worked out once from sys.argv[0]:
    ("none", why) when no script file is involved (interactive, -c, -m before the module is found, stdin),
    ("file", absolute path) for a script file (relative paths resolved against the folder current at that time),
    ("error", why) when that can't be worked out. A script path is NEVER dropped because it looks missing or can't
    be inspected: whether it exists, and whether it or a folder above it is a link, is checked later, fail closed."""
    try:
        argv0 = argv[0] if argv else ""
        if not isinstance(argv0, str):
            return ("error", "the started program's name is not text")
        if argv0 in NOT_A_FILE:
            return ("none", "no script file (interactive, -c, -m or stdin)")
        return ("file", os.path.join(getcwd(), argv0) if not os.path.isabs(argv0) else os.path.abspath(argv0))
    except Exception as e:                                # fail closed
        return ("error", f"the started program could not be worked out ({type(e).__name__})")


_STARTED = discover_script(sys.argv)                      # once, at import, before the program can change folder


class SystemProbe:
    """The real operating system. Tests subclass this and override what they need."""

    def __init__(self):
        self.platform = sys.platform
        self.env = os.environ
        self.started = _STARTED                           # from discover_script(), at import time
        self.module_file = os.path.abspath(__file__)

    # --- low-level lookups (tests inject faults here)
    def lstat(self, p):
        return os.lstat(str(p))

    def stat(self, p):
        return os.stat(str(p))

    def open_read(self, p):
        return os.open(str(p), os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))

    def fstat(self, fd):
        return os.fstat(fd)

    # --- decisions built on them
    def present(self, p):
        """True if something (file, folder or link) is at p, False only if it is confirmed absent. Permission
        errors and any other failure raise InspectionError: an unreadable place never counts as absent."""
        try:
            self.lstat(p)
            return True
        except FileNotFoundError:
            return False
        except OSError as e:
            raise InspectionError(f"could not inspect a file or folder ({type(e).__name__})") from None

    def realpath(self, p):
        return os.path.realpath(str(p))

    def longpath(self, p):
        """The path with Windows 8.3 short names (RUNNER~1) expanded, without following links."""
        p = str(p)
        if self.platform != "win32" or sys.platform != "win32":
            return p
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = _kernel32().GetLongPathNameW(p, buf, len(buf))
        return buf.value if 0 < n < len(buf) else p

    def is_redirected(self, p):
        """True for a symlink, junction or any other reparse point. Unreadable = True (fail closed)."""
        try:
            st = self.lstat(p)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
            return True
        try:
            return bool(Path(p).is_junction())
        except AttributeError:
            return False
        except OSError:
            return True

    def file_id(self, p):
        """(volume, file index) of what p points to. Raises InspectionError if it can't be worked out."""
        try:
            st = self.stat(p)
        except OSError as e:
            raise InspectionError(f"could not identify a folder ({type(e).__name__})") from None
        if not st.st_ino:
            raise InspectionError("this file system gives no file identity")
        return (st.st_dev, st.st_ino)

    def folder_id(self, p):
        """The folder's file-system identity (volume + file index). A copy of the folder gets a new one."""
        try:
            dev, ino = self.file_id(p)
        except InspectionError:
            return None
        return f"{dev}:{ino}"

    def machine_id(self):
        """This Windows installation's MachineGuid (not a credential). Only ever used hashed."""
        if sys.platform != "win32":
            return None
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)) as k:
                value = winreg.QueryValueEx(k, "MachineGuid")[0]
        except OSError:
            return None
        return value if isinstance(value, str) and value.strip() else None

    def drive_info(self, p):
        """{'type': fixed/removable/remote/cdrom/ramdisk/unknown/none, 'subst': bool, 'known': bool, 'fs': name}"""
        drive = os.path.splitdrive(str(p))[0]
        if sys.platform != "win32" or len(drive) != 2 or drive[1] != ":":
            return {"type": "none", "subst": False, "known": False, "fs": ""}
        import ctypes
        k32 = _kernel32()
        kind = {2: "removable", 3: "fixed", 4: "remote", 5: "cdrom", 6: "ramdisk"}.get(
            k32.GetDriveTypeW(drive + "\\"), "unknown")
        target = ctypes.create_unicode_buffer(4096)
        n = k32.QueryDosDeviceW(drive, target, len(target))
        fs = ctypes.create_unicode_buffer(261)
        ok = k32.GetVolumeInformationW(drive + "\\", None, 0, None, None, None, fs, len(fs))
        return {"type": kind, "subst": bool(n) and target.value.startswith("\\??\\"), "known": bool(n),
                "fs": fs.value if ok else ""}

    def registry_onedrive_folders(self):
        """OneDrive folders the Windows registry knows about (see registry_onedrive_folders below). Raises
        InspectionError when the registry can't be read cleanly."""
        return registry_onedrive_folders()

    def onedrive_dirs(self):
        """Every OneDrive folder from three sources: the OneDrive* environment variables, ~/OneDrive* folders and
        (Windows) the registry. The same folder from several sources is kept once. Raises InspectionError if the
        registry can't be read cleanly (callers refuse)."""
        out = [self.env.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
        try:
            out += [str(p) for p in Path.home().glob("OneDrive*") if p.is_dir()]
        except (OSError, RuntimeError):
            pass
        out += list(self.registry_onedrive_folders())
        seen, keep = set(), []
        for p in out:
            if p and os.path.normcase(os.path.abspath(p)) not in seen:
                seen.add(os.path.normcase(os.path.abspath(p)))
                keep.append(p)
        return keep

    def invoked_paths(self):
        """Where this code was started from: this module and, if the process was started from a script file, that
        script (absolute, links not followed). Nothing is filtered out here: a script path that turns out to be
        missing or unreadable makes the location check fail. Raises InspectionError if the start can't be worked
        out."""
        kind, value = self.started
        if kind == "error":
            raise InspectionError(value)
        out = [self.module_file]
        if kind == "file":
            out.append(value)
        elif kind != "none":
            raise InspectionError("unexpected start information")
        return out


ONEDRIVE_ACCOUNTS = r"Software\Microsoft\OneDrive\Accounts"


def registry_onedrive_folders(reg=None, platform=None):
    """OneDrive folders from HKEY_CURRENT_USER\\Software\\Microsoft\\OneDrive\\Accounts, read only: each account
    subkey's "UserFolder" value and nothing else. `reg` is the winreg module (tests pass a fake).
      not Windows                                   -> [] (the registry is not touched)
      the Accounts key does not exist               -> [] (OneDrive not set up)
      Accounts can't be opened or listed            -> InspectionError
      an account has no UserFolder, or it is empty  -> that account adds no folder (OneDrive can keep keys for
                                                       accounts that are not signed in)
      UserFolder of the wrong type (not REG_SZ / REG_EXPAND_SZ), not absolute after expansion, or still holding
      an unexpanded %VAR%                          -> InspectionError
      a subkey can't be opened, or reading UserFolder fails other than "not found" -> InspectionError"""
    if (platform or sys.platform) != "win32":
        return []
    if reg is None:
        import winreg as reg
    try:
        accounts = reg.OpenKey(reg.HKEY_CURRENT_USER, ONEDRIVE_ACCOUNTS, 0, reg.KEY_READ)
    except FileNotFoundError:
        return []
    except OSError as e:
        raise InspectionError(f"the OneDrive registry key could not be opened ({type(e).__name__})") from None
    out = []
    with accounts:
        try:
            names = [reg.EnumKey(accounts, i) for i in range(reg.QueryInfoKey(accounts)[0])]
        except OSError as e:
            raise InspectionError(f"the OneDrive accounts could not be listed ({type(e).__name__})") from None
        for name in names:
            try:
                sub = reg.OpenKey(accounts, name, 0, reg.KEY_READ)
            except OSError as e:
                raise InspectionError(f"a OneDrive account could not be opened ({type(e).__name__})") from None
            with sub:
                try:
                    value, kind = reg.QueryValueEx(sub, "UserFolder")
                except FileNotFoundError:
                    continue
                except OSError as e:
                    raise InspectionError(f"a OneDrive folder could not be read ({type(e).__name__})") from None
            if kind not in (reg.REG_SZ, reg.REG_EXPAND_SZ) or not isinstance(value, str):
                raise InspectionError("a OneDrive folder value has the wrong type")
            if not value.strip():
                continue
            if kind == reg.REG_EXPAND_SZ:
                value = reg.ExpandEnvironmentStrings(value)
            if "%" in value or not os.path.isabs(value):
                raise InspectionError("a OneDrive folder value is not an absolute folder")
            out.append(value)
    return out


# ---------------------------------------------------------------- helpers
def _here():
    return Path(os.path.dirname(os.path.abspath(__file__)))


def _abs(p):
    return Path(os.path.abspath(str(p)))


def _norm(p):
    return os.path.normcase(str(p)).rstrip("\\/")


def _inside(child, parent):
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p + os.sep) or (os.altsep is not None and c.startswith(p + os.altsep))


def _within_by_identity(real, real_root, probe):
    """True if the real folder `real` is `real_root` or below it, judged by file-system identity: walks up from
    `real` comparing each folder's (volume, file index) with the root's. Raises InspectionError if that can't be
    established (unreadable folder, no file identity)."""
    want = probe.file_id(real_root)
    q = Path(real)
    while True:
        if probe.file_id(q) == want:
            return True
        if q.parent == q:
            return False
        q = q.parent


def _fingerprint(label, value):
    return hashlib.sha256(f"tbm1|{label}|{value}".encode("utf-8")).hexdigest()


def _dedupe(items):
    out = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def _drive_problems(path, probe, require_ntfs):
    info = probe.drive_info(path)
    probs = []
    if info.get("type") != "fixed":
        probs.append("not on a fixed local drive (network, removable or unknown drive)")
    if info.get("subst") or not info.get("known"):
        probs.append("on a substituted (subst) or unrecognised drive")
    if require_ntfs and str(info.get("fs", "")).upper() != "NTFS":
        probs.append("not on an NTFS drive")
    return probs


# ---------------------------------------------------------------- write destinations
def destination_problems(path, root=None, probe=None, require_ntfs=False):
    """Why `path` is not a safe place to write, as plain phrases (no paths). Checks the path and every existing
    folder above it for links/junctions/reparse points, that it resolves where it says, the drive (Windows), that
    it is not inside OneDrive and, with `root`, that it really stays inside root. A path that doesn't exist yet is
    judged through its nearest existing folder. "Inside root" is decided by file-system identity (walking up from
    the real folder until one IS the root folder), never by path text alone, so a case-different or look-alike
    folder name can't pass; if that walk can't be completed the answer is "refuse". A folder that can't be
    inspected is never treated as absent. Empty list = no problem found."""
    probe = probe or SystemProbe()
    p = _abs(path)
    chain = [p, *p.parents]
    try:
        existing = [q for q in chain if probe.present(q)]
    except InspectionError:
        return ["a folder on the way could not be inspected (permission or system error)"]
    if not existing:
        return ["no part of the path exists"]
    probs = []
    if any(probe.is_redirected(q) for q in existing):
        probs.append("a folder on the way is a junction, symlink or other redirect")
    near = existing[0]
    real_near = probe.realpath(near)
    if real_near.startswith(("\\\\", "//")) or str(p).startswith(("\\\\", "//")):
        probs.append("a network or device path")
    if _norm(real_near) != _norm(probe.longpath(near)):
        probs.append("resolves somewhere else (redirected, mapped or substituted)")
    rest = p.relative_to(near) if near != p else Path()
    real = os.path.join(real_near, str(rest)) if str(rest) not in ("", ".") else real_near
    if probe.platform == "win32":
        probs += _drive_problems(str(p), probe, require_ntfs)
        if os.path.splitdrive(real)[0].lower() != os.path.splitdrive(str(p))[0].lower():
            probs.append("resolves to another drive")
        else:
            probs += _drive_problems(real, probe, require_ntfs)
    try:
        onedrive = probe.onedrive_dirs()
    except InspectionError:
        onedrive = []
        probs.append("the OneDrive folders could not be worked out (registry unreadable)")
    for od in onedrive:
        if _inside(p, os.path.abspath(od)) or _inside(real, os.path.abspath(od)) or _inside(real, probe.realpath(od)):
            probs.append("inside OneDrive")
            break
    if root is not None:
        real_root = probe.realpath(_abs(root))
        try:
            inside = _within_by_identity(real_near, real_root, probe)
        except InspectionError:
            probs.append("could not establish that it stays inside its folder")
        else:
            if not inside or not _inside(real, real_root):
                probs.append("outside the folder it must stay in")
    return _dedupe(probs)


def require_safe_destination(path, root=None, probe=None, what="this destination"):
    probs = destination_problems(path, root=root, probe=probe)
    if probs:
        raise UnsafeDestination(f"Refused: {what} is not a safe place to write: {'; '.join(probs)}.")


# ---------------------------------------------------------------- identity
def _location_problems(here, probe):
    probs = []
    if probe.platform != "win32":
        probs.append("not Windows (the live terminal only runs on Windows)")
    probs += destination_problems(here, probe=probe, require_ntfs=True)
    try:
        invoked = list(probe.invoked_paths())
    except Exception:                          # fail closed: never drop the started script silently
        invoked = None
        probs.append("where the program was started from could not be worked out")
    for inv in invoked or ():                  # links only: see the module notes for what applies where
        q = _abs(inv)
        try:
            if not probe.present(q):
                probs.append("the started program's file could not be found")
                break
            redirected = any(probe.is_redirected(x) for x in [q, *q.parents] if probe.present(x))
        except InspectionError:
            probs.append("where the program was started from could not be inspected")
            break
        if redirected:
            probs.append("the program was started through a junction, symlink or other redirect")
            break
    for child in CHECKED_CHILDREN:
        c = here / child
        try:
            there = probe.present(c)
        except InspectionError:
            probs.append(f"{child}/ folder: could not be inspected")
            continue
        if there:
            probs += [f"{child}/ folder: {x}" for x in destination_problems(c, root=here, probe=probe,
                                                                           require_ntfs=True)]
    return _dedupe(probs)


def expected_fingerprints(here, probe):
    """The three fingerprints a valid marker in `here` must hold, or None if one can't be worked out. Used both when
    the marker is created and when it is checked, so both follow the same rules. The folder's identity is looked
    up on the real path exactly as the file system spells it (never case-folded: on a case-sensitive folder a
    case-folded path can name a DIFFERENT folder), and the path fingerprint uses that same exact spelling."""
    real = probe.realpath(_abs(here))
    fid = probe.folder_id(real)
    mid = probe.machine_id()
    if not fid or not mid:
        return None
    return {"folder_sha256": _fingerprint("folder", real),
            "folder_id_sha256": _fingerprint("folder-id", fid),
            "machine_sha256": _fingerprint("machine", str(mid).strip().lower())}


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _reject_constant(name):
    raise ValueError(f"not allowed: {name}")


def parse_marker(raw):
    """(fields dict, None) for a well-formed marker, or (None, reason). Never echoes the contents."""
    if not isinstance(raw, (bytes, bytearray)) or not 1 <= len(raw) <= MAX_MARKER_BYTES:
        return None, "the marker has the wrong size"
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return None, "the marker is not valid UTF-8"
    if text.startswith("﻿"):
        return None, "the marker starts with a byte-order mark"
    try:
        obj = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None, "the marker is not valid JSON (or repeats a field)"
    if not isinstance(obj, dict) or set(obj) != set(FIELDS):
        return None, "the marker does not have exactly the expected fields"
    if not all(isinstance(obj[k], str) for k in FIELDS):
        return None, "a marker field has the wrong type"
    if obj["schema"] != SCHEMA:
        return None, "unsupported marker schema"
    if not _UTC.fullmatch(obj["created_utc"]):
        return None, "the marker's creation time is malformed"
    if not all(_HEX64.fullmatch(obj[k]) for k in FINGERPRINTS):
        return None, "a marker fingerprint is malformed"
    return obj, None


def _same_file(a, b):
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _plain_single(st):
    return (stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & _REPARSE_POINT
            and st.st_nlink == 1)


def read_marker(path, probe=None):
    """(raw bytes, None) if the marker is a plain, singly linked, small file read in one consistent go. The path is
    inspected first, then the OPENED file is checked again (type, link count, reparse flag, identity) and must be
    the very file that was inspected; after reading, the path must still point to it."""
    probe = probe or SystemProbe()
    try:
        st = probe.lstat(path)
    except OSError:
        return None, "the marker can't be read"
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
        return None, "the marker is not a plain file (link or redirect)"
    if st.st_nlink != 1:
        return None, "the marker has extra hard links"
    if not 1 <= st.st_size <= MAX_MARKER_BYTES:
        return None, "the marker has the wrong size"
    try:
        fd = probe.open_read(path)
    except OSError:
        return None, "the marker can't be read"
    try:
        fst = probe.fstat(fd)
        if not _same_file(fst, st) or fst.st_size != st.st_size:
            return None, "the marker changed between inspection and opening"
        if not _plain_single(fst):
            return None, "the opened marker is not a plain, singly linked file"
        chunks, size = [], 0
        while size <= MAX_MARKER_BYTES:
            b = os.read(fd, MAX_MARKER_BYTES + 1 - size)
            if not b:
                break
            chunks.append(b)
            size += len(b)
    except OSError:
        return None, "the marker can't be read"
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if len(raw) != st.st_size:
        return None, "the marker changed while it was being read"
    try:
        after = probe.lstat(path)
    except OSError:
        return None, "the marker changed while it was being read"
    if not _same_file(after, st):
        return None, "the marker changed while it was being read"
    return raw, None


def _forced_off(probe):
    """TRADING_BOT_NOT_LIVE switches LIVE off whenever it is present, whatever its value (even empty)."""
    return FORCE_OFF in probe.env


def _identity(here, probe):
    chain = [here, *here.parents]
    try:
        git = any(probe.present(p / ".git") for p in chain)
        marker_here = probe.present(here / MARKER)
        marker_above = any(probe.present(p / MARKER) for p in here.parents)
    except InspectionError:
        return Identity(UNKNOWN, ("part of this folder or a parent could not be inspected (permission or system "
                                  "error), so Git and markers can't be ruled out",))
    if git and (marker_here or marker_above):
        return Identity(CONFLICT, ("a LIVE_INSTANCE marker and a Git checkout in the same place",))
    if git:
        return Identity(DEV, ("a Git checkout without a LIVE_INSTANCE marker",))
    if marker_above:
        return Identity(UNKNOWN, ("a LIVE_INSTANCE marker in a parent folder (a live folder is never inside "
                                  "another marked folder)",))
    if not marker_here:
        return Identity(UNKNOWN, ("no LIVE_INSTANCE marker and no Git checkout",))
    if _forced_off(probe):
        return Identity(UNKNOWN, (f"switched off by {FORCE_OFF}",))
    probs = _location_problems(here, probe)
    if probs:
        return Identity(UNKNOWN, tuple(probs))
    raw, why = read_marker(here / MARKER, probe)
    if why:
        return Identity(UNKNOWN, (why,))
    fields, why = parse_marker(raw)
    if why:
        return Identity(UNKNOWN, (why,))
    want = expected_fingerprints(here, probe)
    if want is None:
        return Identity(UNKNOWN, ("this folder's or this machine's identity could not be read",))
    wrong = [_WHY[k] for k in FINGERPRINTS if not hmac.compare_digest(fields[k], want[k])]
    if wrong:
        return Identity(UNKNOWN, tuple(wrong))
    return Identity(LIVE, ("a valid LIVE_INSTANCE marker for this folder and this machine",))


def identity(here=None, probe=None):
    """LIVE / DEV / UNKNOWN / CONFLICT for `here` (default: this file's folder). Worked out fresh every call.
    Never raises: any error while checking gives UNKNOWN."""
    try:
        probe = probe or SystemProbe()
        return _identity(_abs(here if here is not None else _here()), probe)
    except Exception as e:                                # fail closed, without echoing details
        return Identity(UNKNOWN, (f"could not check ({type(e).__name__})",))


def is_live(here=None, probe=None):
    return identity(here, probe).live


def require_live(operation, here=None, probe=None):
    """Call right before every write to a shared outside service. Returns the Identity, or raises NotLive."""
    ident = identity(here, probe)
    if not ident.live:
        raise NotLive(operation, ident)
    return ident


def status_line(ident):
    return f"{ident.kind}: {'; '.join(ident.reasons)}"


# ---------------------------------------------------------------- marker creation (owner only)
def _interactive_confirm(say=print):
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        say("Refused: creating the marker needs the owner at an interactive console.")
        return False
    say("This marks THIS folder as the live trading terminal. Only the owner does this, once, during a\n"
        "supervised deployment. It never overwrites an existing marker.")
    try:
        return input("Type LIVE to create the marker: ").strip() == "LIVE"
    except (EOFError, KeyboardInterrupt):
        return False


def creation_problems(here, probe):
    """Why a marker must not be created in `here` (plain phrases), empty if creation may go ahead."""
    here = _abs(here)
    probs = []
    if probe.platform != "win32":
        probs.append("not Windows")
    if _forced_off(probe):
        probs.append(f"{FORCE_OFF} is set")
    if any(v in probe.env for v in CI_VARS):
        probs.append("running on a build machine (CI)")
    chain = [here, *here.parents]
    try:
        if any(probe.present(p / ".git") for p in chain):
            probs.append("a Git checkout: markers never go in development copies")
        if any(probe.present(p / MARKER) for p in chain):
            probs.append("a marker already exists here or in a parent folder")
    except InspectionError:
        probs.append("part of this folder or a parent could not be inspected")
    if probs:
        return probs
    return [p for p in _location_problems(here, probe) if not p.startswith("not Windows")]


def _folder_snapshot(here, probe):
    """What the folder is right now: its own entry (catches a swap for a link), where it really leads and the
    identity of that folder (catches a replaced or recreated folder). Raises if any of it can't be read."""
    own = probe.lstat(here)
    real = probe.realpath(here)
    return ((own.st_dev, own.st_ino, stat.S_IFMT(own.st_mode)), os.path.normcase(real), probe.file_id(real),
            probe.is_redirected(here))


def create_marker(here=None, probe=None, confirm=None, say=print, now_utc=None):
    """Create LIVE_INSTANCE in `here` exactly once. Exclusive: the content goes into a fresh temporary file first
    (O_EXCL), is flushed to disk, then hard-linked to the marker name, which fails if a marker already exists (so
    two attempts at once can't both win, and a half-written marker never appears), then the temporary name is
    removed. All checks run before asking, and ALL of them run again after the owner confirms and before any file
    is created; the folder must also still be the very same folder (not replaced, moved or swapped for a link).
    Returns 0 if the new marker validates as LIVE, otherwise 1."""
    probe = probe or SystemProbe()
    here = _abs(here if here is not None else _here())
    try:
        probs = creation_problems(here, probe)
        before = None if probs else _folder_snapshot(here, probe)
    except Exception as e:                                # fail closed
        probs = [f"could not check this folder ({type(e).__name__})"]
    if probs:
        say("Refused: " + "; ".join(probs) + ".")
        return 1
    if not (confirm or _interactive_confirm)():
        say("Not created.")
        return 1
    # Everything again, after the (possibly long) wait for the owner and before any file is created: the folder
    # must still be the same folder, still not Git, still unmarked, still on a safe drive, not switched off.
    try:
        probs = creation_problems(here, probe)
        if not probs and _folder_snapshot(here, probe) != before:
            probs = ["the folder was replaced, moved or redirected while waiting for confirmation"]
        want = None if probs else expected_fingerprints(here, probe)
    except Exception as e:                                # fail closed
        probs, want = [f"could not check this folder again ({type(e).__name__})"], None
    if probs:
        say("Refused after confirmation: " + "; ".join(probs) + ". Nothing was created.")
        return 1
    if want is None:
        say("Refused: this folder's or this machine's identity could not be read.")
        return 1
    if now_utc is None:
        import time
        now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    body = (json.dumps(dict(schema=SCHEMA, created_utc=now_utc, **want), indent=2, sort_keys=True) + "\n").encode()
    marker = here / MARKER
    tmp = here / f".{MARKER}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
    except OSError as e:
        say(f"Refused: couldn't create a temporary file ({type(e).__name__}).")
        return 1
    try:
        try:
            view = memoryview(body)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(str(tmp), str(marker))
    except FileExistsError:
        say("Refused: a marker already exists (nothing was overwritten).")
        return 1
    except OSError as e:
        say(f"Not created ({type(e).__name__}). Nothing was overwritten.")
        return 1
    finally:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
    ident = identity(here, probe)
    if not ident.live:
        say("The marker was written but does not check out: " + status_line(ident)
            + ". Delete LIVE_INSTANCE by hand and ask for help.")
        return 1
    say("Marker created. " + status_line(ident))
    return 0


# ---------------------------------------------------------------- command line
def main(argv=None, here=None, probe=None, say=print):
    ap = argparse.ArgumentParser(description="Is this copy the live terminal folder?")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true", help="show LIVE / DEV / UNKNOWN / CONFLICT and why")
    g.add_argument("--require-live", metavar="OPERATION", help="exit 0 if LIVE, else 3")
    g.add_argument("--create-marker", action="store_true", help="owner only: mark this folder as live")
    a = ap.parse_args(argv)
    if a.create_marker:
        return create_marker(here=here, probe=probe, say=say)
    ident = identity(here, probe)
    if a.status:
        say(status_line(ident))
    elif not ident.live:
        say(str(NotLive(a.require_live, ident)))
    return 0 if ident.live else EXIT_NOT_LIVE


if __name__ == "__main__":
    sys.exit(main())
