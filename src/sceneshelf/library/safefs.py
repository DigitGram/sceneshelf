"""The only place where SceneShelf changes files in your folders.

The rules, enforced here and checked by ``tests/test_safety.py``:

* Nothing is ever deleted. Whatever SceneShelf takes away is renamed into
  ``.sceneshelf-trash/`` at the top of the same library or inbox folder: instant,
  on the same volume, and complete. Only you empty that folder.
* Every path must lie strictly inside a configured library or inbox folder,
  never be one of those folders itself, and never be inside the trash.
* Folders are moved by rename only. Across volumes SceneShelf refuses instead
  of copying and deleting.
* A target that exists is never overwritten, with one exception: a small,
  non-audio file inside a release (NFO, SFV, M3U, JPG) can be replaced after a
  verified backup copy of the old one exists.
* The only ``unlink`` removes the hardlink probe file this module created a
  moment earlier.
* SceneShelf's own files (uploaded dumps, backups, cached pictures, SRRs) are written
  here too: under a temporary name first, so a cut-off write never looks complete.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import shutil
import time
import uuid
import zlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterable

from ..i18n import _

log = logging.getLogger(__name__)

TRASH_DIR = ".sceneshelf-trash"
PROBE_PREFIX = ".sceneshelf-probe-"
AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".m4a", ".wav", ".ape", ".wv", ".aac", ".opus", ".mp2", ".wma", ".dsf"}
MAX_REPLACE_BYTES = 32 * 1024 * 1024


def _remove_empty_upwards(folder: Path, allowed: Callable[[Path], bool], levels: int = 8) -> None:
    """The only rmdir in SceneShelf: it removes empty folders, going up while ``allowed`` says so."""
    for _unused in range(levels):
        if not allowed(folder):
            return
        try:
            folder.rmdir()  # only ever succeeds on an empty folder
        except OSError:
            return
        folder = folder.parent


def take_empty_folder(folder: Path) -> bool:
    """Remove an empty folder a user made to ask for something; False if there is no such folder."""
    if not folder.is_dir():
        return False
    _remove_empty_upwards(folder, lambda f: f == folder, levels=1)
    return not folder.exists()


class SafetyError(RuntimeError):
    """SceneShelf refused a file operation that could lose data."""


def save_new_file(source, target: Path) -> int:
    """Copy an uploaded file into SceneShelf's own config folder; an existing file is never overwritten.

    The data goes into ``<target>.<random>.part`` first and gets its real name only
    when it is complete, so a cut-off upload never looks like a finished file.
    Returns the number of bytes written.
    """
    if target.exists():
        raise FileExistsError(_("%(name)s is already there", name=target.name))
    part = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.part")
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        shutil.copyfileobj(source, handle, 1024 * 1024)
        handle.flush()
        os.fsync(handle.fileno())
        size = handle.tell()
    try:
        rename_noreplace(part, target)
    except FileExistsError:  # someone else was quicker: keep theirs, ours stays as the .part file
        raise FileExistsError(_("%(name)s is already there", name=target.name)) from None
    return size


def save_under_a_free_name(data: bytes, folder: Path, names: Iterable[str]) -> str:
    """Write one of SceneShelf's own files in /config (a backup) under the first of ``names`` that is free.

    The data goes into a temporary file of its own first, and the kernel decides which name is free,
    so two backups made at the same moment never mix or replace each other. Returns the name used.
    """
    part = folder / f".{uuid.uuid4().hex}.part"
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    for name in names:
        try:
            rename_noreplace(part, folder / name)
            return name
        except FileExistsError:
            continue
    raise FileExistsError(_("no free name for %(name)s; it stays as it is", name=part.name))


def replace_own_file(target: Path, write: Callable[[BinaryIO], None], private: bool = True) -> int:
    """Write one of SceneShelf's own files (a backup, a cached picture, an SRR) in full, then swap it in.

    Only for files SceneShelf can make again or rotates, never for files in a library or inbox.
    ``write`` fills ``<target>.part``; the old file stays untouched until the new one
    is complete and synced, so a failed or stopped backup never costs the last good one.
    The fixed ``.part`` name means a failed attempt leaves one stale file, not one per try;
    two callers must not write the same target at once.
    Backups hold API keys and the login, so only SceneShelf's own user may read them (0600), unless
    ``private`` is off: the SRR folder may be a shared one.
    Returns the size of the new file.
    """
    part = target.with_name(target.name + ".part")
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o666), "wb") as handle:
        if private:
            os.fchmod(handle.fileno(), 0o600)  # a stale .part may be older and wider
        write(handle)
        handle.flush()
        os.fsync(handle.fileno())
        size = handle.tell()
    os.replace(part, target)
    return size


_libc = None
RENAME_NOREPLACE = 1


def rename_noreplace(src: Path | str, dst: Path | str) -> None:
    """Rename, but fail with FileExistsError when ``dst`` exists, decided by the kernel in one step.

    Checking first and renaming after leaves a moment in which another program could create
    ``dst``, and a plain rename would then replace a file. Linux's renameat2(RENAME_NOREPLACE)
    has no such moment. File systems without it (some network shares) get the check-then-rename.
    """
    global _libc
    if _libc is None:
        try:
            _libc = ctypes.CDLL(None, use_errno=True)
            _libc.renameat2  # noqa: B018 - glibc 2.28 and newer
        except (OSError, AttributeError):
            _libc = False
    if _libc:
        at_cwd = -100
        if _libc.renameat2(at_cwd, os.fsencode(src), at_cwd, os.fsencode(dst), RENAME_NOREPLACE) == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
            raise OSError(err, os.strerror(err), str(src), None, str(dst)) if err != errno.EEXIST \
                else FileExistsError(err, os.strerror(err), str(dst))
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
    os.rename(src, dst)


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


class SafeFS:
    def __init__(self, library_roots: list[str], inbox_roots: list[str]):
        self.library = [Path(r) for r in library_roots if r]
        self.inbox = [Path(r) for r in inbox_roots if r]

    # -- where a path belongs -------------------------------------------------------
    def root_of(self, path: Path, roots: list[Path] | None = None) -> Path | None:
        """The configured folder that strictly contains ``path`` (never the folder itself)."""
        real = _real(path)
        for root in self.library + self.inbox if roots is None else roots:
            real_root = _real(root)
            if real != real_root and real_root in real.parents:
                return real_root
        return None

    def _require(self, path: Path, roots: list[Path], what: str) -> Path:
        root = self.root_of(path, roots)
        if root is None:
            raise SafetyError(_("%(what)s: %(path)s is not inside %(roots)s",
                                what=_(what), path=path, roots=', '.join(map(str, roots)) or _("a configured folder")))
        if TRASH_DIR in _real(path).relative_to(root).parts:
            raise SafetyError(_("%(what)s: %(path)s is inside the trash folder", what=_(what), path=path))
        return root

    @property
    def everywhere(self) -> list[Path]:
        return self.library + self.inbox

    # -- operations ----------------------------------------------------------------
    def rename(self, src: Path, dst: Path) -> None:
        """Move a folder or file by rename. Never overwrites, never crosses volumes."""
        self._require(src, self.everywhere, "move")
        self._require(dst, self.everywhere, "move")
        if not os.path.lexists(src):
            raise SafetyError(_("move: %(src)s does not exist", src=src))
        if os.path.lexists(dst):
            raise SafetyError(_("move: %(dst)s already exists", dst=dst))
        real_src, real_dst = _real(src), _real(dst)
        if real_src in real_dst.parents or real_dst in real_src.parents:
            raise SafetyError(_("move: %(src)s and %(dst)s contain each other", src=src, dst=dst))
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            rename_noreplace(src, dst)
        except FileExistsError as exc:
            raise SafetyError(_("move: %(dst)s already exists", dst=dst)) from exc
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise SafetyError(_("move: %(src)s and %(dst)s are on different volumes; SceneShelf only renames",
                                    src=src, dst=dst)) from exc
            raise

    def to_trash(self, path: Path) -> Path:
        """Take a file or folder away without losing it."""
        root = self._require(path, self.everywhere, "trash")
        rel = _real(path).relative_to(root)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        target = root / TRASH_DIR / f"{stamp}-{uuid.uuid4().hex[:6]}" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            rename_noreplace(path, target)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise SafetyError(_("trash: %(path)s is on another volume than %(root)s; left in place",
                                    path=path, root=root)) from exc
            raise
        log.info("moved to trash: %s -> %s", path, target)
        return target

    def from_trash(self, trashed: Path, dst: Path) -> None:
        """Put something back from the trash folder (undo). Never overwrites."""
        root = self.root_of(trashed, self.everywhere)
        if root is None or TRASH_DIR not in _real(trashed).relative_to(root).parts:
            raise SafetyError(_("untrash: %(trashed)s is not in a trash folder", trashed=trashed))
        self._require(dst, self.everywhere, "untrash")
        if os.path.lexists(dst):
            raise SafetyError(_("untrash: %(dst)s already exists", dst=dst))
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            rename_noreplace(trashed, dst)
        except FileExistsError as exc:
            raise SafetyError(_("untrash: %(dst)s already exists", dst=dst)) from exc
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise SafetyError(_("untrash: %(trashed)s and %(dst)s are on different volumes",
                                    trashed=trashed, dst=dst)) from exc
            raise
        # The folders the item sat in inside the trash are empty now.
        trash = root / TRASH_DIR
        _remove_empty_upwards(trashed.parent, lambda f: f != trash and trash in f.parents)

    def remove_empty_dirs(self, folder: Path) -> None:
        """Remove now-empty folders upwards, stopping below the configured folder."""
        def allowed(f: Path) -> bool:
            root = self.root_of(f)
            return root is not None and TRASH_DIR not in _real(f).relative_to(root).parts
        _remove_empty_upwards(folder, allowed)

    @staticmethod
    def staging(dst: Path) -> Path:
        """Hidden sibling a release is built in before it gets its real name."""
        return dst.parent / f".{dst.name}.sceneshelf-partial"

    def _stage(self, dst: Path, what: str) -> Path:
        self._require(dst, self.library, what)
        if os.path.lexists(dst):
            raise SafetyError(_("%(what)s: %(dst)s already exists", what=_(what), dst=dst))
        stage = self.staging(dst)
        if os.path.lexists(stage):
            self.to_trash(stage)  # left over from a crash: links or copies of a source that still exists
        return stage

    def link_tree(self, src: Path, dst: Path) -> None:
        """Hardlink a release folder into the library (the download keeps seeding).

        The links are made in a hidden folder that gets the release's name only
        when it is complete, so a crash never leaves half a release behind.
        Symlinks in the download stay out: following them would pull in files from elsewhere.
        """
        self._require(src, self.everywhere, "hardlink")
        stage = self._stage(dst, "hardlink")
        try:
            for root, _dirs, files in os.walk(src):  # never descends into a linked folder
                target = stage / Path(root).relative_to(src)
                target.mkdir(parents=True, exist_ok=True)
                for name in files:
                    if (Path(root) / name).is_symlink():
                        log.info("hardlink: left out the symlink %s", Path(root) / name)
                        continue
                    os.link(Path(root) / name, target / name, follow_symlinks=False)
            self.rename(stage, dst)
        except (OSError, SafetyError):
            if os.path.lexists(stage):
                self.to_trash(stage)  # only links of the source; nothing is lost
            raise

    def copy_tree(self, src: Path, dst: Path) -> None:
        self._require(src, self.everywhere, "copy")
        stage = self._stage(dst, "copy")
        try:
            def links(folder: str, names: list[str]) -> list[str]:  # symlinks stay out, as in link_tree
                return [n for n in names if os.path.islink(os.path.join(folder, n))]

            shutil.copytree(src, stage, copy_function=shutil.copy2, ignore=links)
            self.rename(stage, dst)
        except (OSError, SafetyError):
            if os.path.lexists(stage):
                self.to_trash(stage)  # a partial copy; the source is untouched
            raise

    def write_new(self, target: Path, data: bytes) -> bool:
        """Add a file to a release folder; never touches an existing file."""
        self._require(target, self.library, "write")
        try:
            with open(target, "xb") as handle:
                handle.write(data)
            return True
        except FileExistsError:
            return False

    def replace_small_file(self, folder: Path, relname: str, data: bytes, backup_dir: Path) -> tuple[Path, Path | None]:
        """Replace one damaged small file of a release, keeping a verified backup of the old one.

        The new file gets its own inode, so a seeding hardlinked copy stays as it is.
        """
        target = folder / relname
        if not folder.is_dir():  # moved or gone since the check: never create a release folder anew
            raise SafetyError(_("replace: %(folder)s is not there any more", folder=folder))
        if _real(folder) not in _real(target).parents:
            raise SafetyError(_("replace: %(relname)s points outside %(folder)s",
                                relname=repr(relname), folder=folder))
        self._require(target, self.library, "replace")
        if os.path.splitext(relname)[1].lower() in AUDIO_EXTS:
            raise SafetyError(_("replace: %(relname)s is audio; SceneShelf never replaces audio", relname=relname))
        if len(data) > MAX_REPLACE_BYTES:
            raise SafetyError(_("replace: %(relname)s is too large for a repair", relname=relname))
        backup = None
        if os.path.lexists(target):
            if not target.is_file() or target.is_symlink():
                raise SafetyError(_("replace: %(target)s is not a plain file", target=target))
            if target.stat().st_size > MAX_REPLACE_BYTES:
                raise SafetyError(_("replace: %(target)s is too large for a repair", target=target))
            # Two releases with the same folder name, repaired in the same second, get their own backups.
            stamp = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"
            backup = backup_dir / folder.name / stamp / relname
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
            if backup.stat().st_size != target.stat().st_size:
                raise SafetyError(_("replace: the backup of %(target)s is incomplete; nothing changed",
                                    target=target))
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:6]}.sceneshelf-tmp")
        with open(tmp, "xb") as handle:
            handle.write(data)
        os.replace(tmp, target)
        return target, backup

    def restore_track(self, folder: Path, relname: str, chunks, size: int, crc32: int) -> tuple[Path, Path]:
        """Rebuild one audio file (original tags around its own audio), proven bit-exact.

        The rebuilt file is written next to the track and checked against the size and
        CRC32 the SRS demands. Only then the current track goes into the trash folder
        (a rename, so nothing is lost) and the rebuilt one takes its place. Any
        mismatch leaves the track untouched.
        """
        target = folder / relname
        if _real(folder) not in _real(target).parents:
            raise SafetyError(_("restore: %(relname)s points outside %(folder)s",
                                relname=repr(relname), folder=folder))
        self._require(target, self.library, "restore")
        if not target.is_file() or target.is_symlink():
            raise SafetyError(_("restore: %(target)s is not a plain file", target=target))
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:6]}.sceneshelf-tmp")
        written, crc = 0, 0
        try:
            with open(tmp, "xb") as handle:
                for chunk in chunks:
                    handle.write(chunk)
                    written += len(chunk)
                    crc = zlib.crc32(chunk, crc)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            if tmp.exists():
                self.to_trash(tmp)
            raise
        if written != size or (crc & 0xFFFFFFFF) != (crc32 & 0xFFFFFFFF):
            self.to_trash(tmp)
            raise SafetyError(_("restore: the rebuilt %(relname)s does not match the SRS; nothing changed",
                                relname=relname))
        old = self.to_trash(target)
        try:
            self.rename(tmp, target)
        except Exception:
            self.from_trash(old, target)  # put the track back where it was
            raise
        return target, old

    def probe_hardlink(self, src_dir: Path, dst_dir: Path) -> bool:
        """Really try a hardlink: two bind mounts of one disk still fail with EXDEV."""
        dst_dir.mkdir(parents=True, exist_ok=True)
        name = f"{PROBE_PREFIX}{uuid.uuid4().hex}"
        probe_src, probe_dst = src_dir / name, dst_dir / name
        created: list[Path] = []
        try:
            with open(probe_src, "xb"):
                pass
            created.append(probe_src)
            os.link(probe_src, probe_dst)
            created.append(probe_dst)
            return True
        except OSError:
            return False
        finally:
            for path in created:  # only the empty probe files made just above
                if path.name.startswith(PROBE_PREFIX):
                    try:
                        path.unlink()
                    except OSError:
                        pass

    def trash_size(self) -> tuple[int, int]:
        """(entries, bytes) waiting in the trash folders."""
        entries, size = 0, 0
        for root in self.everywhere:
            trash = root / TRASH_DIR
            if not trash.is_dir():
                continue
            for dirpath, _dirs, files in os.walk(trash):
                for name in files:
                    entries += 1
                    try:
                        size += os.lstat(os.path.join(dirpath, name)).st_size
                    except OSError:
                        pass
        return entries, size
