"""live_guard.py - decides whether this copy of the code is the LIVE terminal folder.

    python live_guard.py --status               # LIVE / DEV / UNKNOWN / CONFLICT and why (exit 0 only if LIVE)
    python live_guard.py --require-live NAME    # exit 0 if LIVE, else exit 3 with one line saying why
    python live_guard.py --create-marker        # OWNER ONLY, interactive: creates the LIVE_INSTANCE marker here

It is a safety catch against accidents, NOT a security boundary: the live and development folders run as the same
Windows user, so a program can still reach live files by their full path. What it does: anything that writes to a
shared outside service (the OneDrive backup, OpenIndex, Windows Task Scheduler) asks require_live() first, and a
development copy, a cloud clone, CI or a stray copy of the folder is refused.

LIVE only when ALL of these hold (checked again on every call, never cached):
  - Windows; TRADING_BOT_NOT_LIVE is not set (that variable can only switch LIVE off, nothing can switch it on);
  - no Git checkout in this folder or any parent, and no marker in a parent folder;
  - this folder, every parent, the started script's folders and data/ + backups/ (if present) are plain folders:
    no symlink, junction or other reparse point, nothing that resolves somewhere else, on a fixed local NTFS drive
    (not a network, mapped or subst drive), not inside OneDrive;
  - LIVE_INSTANCE here is a plain file (no link, no extra hard link, 1-4096 bytes) holding exactly the expected JSON
    (no duplicate keys, right types, supported schema), and its three fingerprints match THIS folder's path, THIS
    folder's file-system identity (a copied or restored folder gets a new one) and THIS machine.
Anything else is not LIVE: DEV (a Git checkout without a marker), CONFLICT (marker and Git together) or UNKNOWN.
Any error while checking means UNKNOWN. Messages never contain paths, machine identifiers or marker contents: the
marker only stores SHA-256 fingerprints, never the path or the machine identifier themselves.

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
FORCE_OFF = "TRADING_BOT_NOT_LIVE"           # set to anything: never LIVE (tests, dev tools). Can't grant LIVE.
FIELDS = ("schema", "created_utc", "folder_sha256", "folder_id_sha256", "machine_sha256")
FINGERPRINTS = ("folder_sha256", "folder_id_sha256", "machine_sha256")
MAX_MARKER_BYTES = 4096
EXIT_NOT_LIVE = 3
LIVE, DEV, UNKNOWN, CONFLICT = "LIVE", "DEV", "UNKNOWN", "CONFLICT"
CHECKED_CHILDREN = ("data", "backups")       # live write destinations inside the folder
CI_VARS = ("CI", "GITHUB_ACTIONS")           # marker creation refuses on build machines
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
class SystemProbe:
    """The real operating system. Tests subclass this and override what they need."""

    def __init__(self):
        self.platform = sys.platform
        self.env = os.environ

    def lexists(self, p):
        return os.path.lexists(str(p))

    def realpath(self, p):
        return os.path.realpath(str(p))

    def longpath(self, p):
        """The path with Windows 8.3 short names (RUNNER~1) expanded, without following links."""
        p = str(p)
        if self.platform != "win32" or sys.platform != "win32":
            return p
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(p, buf, len(buf))
        return buf.value if 0 < n < len(buf) else p

    def is_redirected(self, p):
        """True for a symlink, junction or any other reparse point. Unreadable = True (fail closed)."""
        try:
            st = os.lstat(str(p))
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
            return True
        try:
            return bool(Path(p).is_junction())
        except (OSError, AttributeError):
            return False

    def folder_id(self, p):
        """The folder's file-system identity (volume + file index). A copy of the folder gets a new one."""
        st = os.stat(str(p))
        return f"{st.st_dev}:{st.st_ino}" if st.st_ino else None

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
        k32 = ctypes.windll.kernel32
        kind = {2: "removable", 3: "fixed", 4: "remote", 5: "cdrom", 6: "ramdisk"}.get(
            k32.GetDriveTypeW(drive + "\\"), "unknown")
        target = ctypes.create_unicode_buffer(4096)
        n = k32.QueryDosDeviceW(drive, target, len(target))
        fs = ctypes.create_unicode_buffer(261)
        ok = k32.GetVolumeInformationW(drive + "\\", None, 0, None, None, None, fs, len(fs))
        return {"type": kind, "subst": bool(n) and target.value.startswith("\\??\\"), "known": bool(n),
                "fs": fs.value if ok else ""}

    def onedrive_dirs(self):
        out = [self.env.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
        try:
            out += [str(p) for p in Path.home().glob("OneDrive*") if p.is_dir()]
        except (OSError, RuntimeError):
            pass
        return [p for p in out if p]

    def invoked_paths(self):
        """Where this code was started from: this module and the started script (as given, links not followed)."""
        out = [os.path.abspath(__file__)]
        if sys.argv and sys.argv[0] and os.path.exists(sys.argv[0]):
            out.append(os.path.abspath(sys.argv[0]))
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
    it is not inside OneDrive and, with `root`, that it really stays inside root. Empty list = no problem found."""
    probe = probe or SystemProbe()
    p = _abs(path)
    chain = [p, *p.parents]
    existing = [q for q in chain if probe.lexists(q)]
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
    for od in probe.onedrive_dirs():
        if _inside(p, os.path.abspath(od)) or _inside(real, os.path.abspath(od)) or _inside(real, probe.realpath(od)):
            probs.append("inside OneDrive")
            break
    if root is not None and not _inside(real, probe.realpath(_abs(root))):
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
    for inv in probe.invoked_paths():
        q = _abs(inv)
        if any(probe.is_redirected(x) for x in [q, *q.parents] if probe.lexists(x)):
            probs.append("the program was started through a junction, symlink or other redirect")
            break
    for child in CHECKED_CHILDREN:
        c = here / child
        if probe.lexists(c):
            probs += [f"{child}/ folder: {x}" for x in destination_problems(c, root=here, probe=probe,
                                                                           require_ntfs=True)]
    return _dedupe(probs)


def expected_fingerprints(here, probe):
    """The three fingerprints a valid marker in `here` must hold, or None if one can't be worked out."""
    real = os.path.normcase(probe.realpath(_abs(here)))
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


def read_marker(path):
    """(raw bytes, None) if the marker is a plain, singly linked, small file read in one consistent go."""
    path = str(path)
    try:
        st = os.lstat(path)
    except OSError:
        return None, "the marker can't be read"
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
        return None, "the marker is not a plain file (link or redirect)"
    if st.st_nlink != 1:
        return None, "the marker has extra hard links"
    if not 1 <= st.st_size <= MAX_MARKER_BYTES:
        return None, "the marker has the wrong size"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None, "the marker can't be read"
    try:
        fst = os.fstat(fd)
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
    if fst.st_ino != st.st_ino or fst.st_size != st.st_size or len(raw) != st.st_size:
        return None, "the marker changed while it was being read"
    return raw, None


def _identity(here, probe):
    chain = [here, *here.parents]
    git = any(probe.lexists(p / ".git") for p in chain)
    marker_here = probe.lexists(here / MARKER)
    marker_above = any(probe.lexists(p / MARKER) for p in here.parents)
    if git and (marker_here or marker_above):
        return Identity(CONFLICT, ("a LIVE_INSTANCE marker and a Git checkout in the same place",))
    if git:
        return Identity(DEV, ("a Git checkout without a LIVE_INSTANCE marker",))
    if marker_above and not marker_here:
        return Identity(UNKNOWN, ("a LIVE_INSTANCE marker in a parent folder, not in this one",))
    if not marker_here:
        return Identity(UNKNOWN, ("no LIVE_INSTANCE marker and no Git checkout",))
    if str(probe.env.get(FORCE_OFF, "")).strip():
        return Identity(UNKNOWN, (f"switched off by {FORCE_OFF}",))
    probs = _location_problems(here, probe)
    if probs:
        return Identity(UNKNOWN, tuple(probs))
    raw, why = read_marker(here / MARKER)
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
    if str(probe.env.get(FORCE_OFF, "")).strip():
        probs.append(f"{FORCE_OFF} is set")
    if any(str(probe.env.get(v, "")).strip() for v in CI_VARS):
        probs.append("running on a build machine (CI)")
    if any(probe.lexists(p / ".git") for p in [here, *here.parents]):
        probs.append("a Git checkout: markers never go in development copies")
    if any(probe.lexists(p / MARKER) for p in [here, *here.parents]):
        probs.append("a marker already exists here or in a parent folder")
    if probs:
        return probs
    return [p for p in _location_problems(here, probe) if not p.startswith("not Windows")]


def create_marker(here=None, probe=None, confirm=None, say=print, now_utc=None):
    """Create LIVE_INSTANCE in `here` exactly once. Exclusive: the content goes into a fresh temporary file first
    (O_EXCL), is flushed to disk, then hard-linked to the marker name, which fails if a marker already exists (so
    two attempts at once can't both win, and a half-written marker never appears), then the temporary name is
    removed. Returns 0 if the new marker validates as LIVE, otherwise 1."""
    probe = probe or SystemProbe()
    here = _abs(here if here is not None else _here())
    probs = creation_problems(here, probe)
    if probs:
        say("Refused: " + "; ".join(probs) + ".")
        return 1
    if not (confirm or _interactive_confirm)():
        say("Not created.")
        return 1
    want = expected_fingerprints(here, probe)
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
