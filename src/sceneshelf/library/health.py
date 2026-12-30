"""Health check of one release folder.

Order of trust for the reference file list:

1. srrdb ``details`` (names, sizes, CRCs; costs no download),
2. an SRR file (in the folder, or in SceneShelf's SRR cache),
3. the release's own SFV.

Audio files are verified by CRC (cached by size and mtime). Small files that
differ from the reference are judged by content (see ``scene.compare``); only
for those does SceneShelf need the reference bytes, which come from an SRR. An
SRR is downloaded at most once per release and kept.
"""

from __future__ import annotations

import logging
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .. import i18n
from ..i18n import _, _n
from .. import APP_NAME, __version__
from ..db import Database
from ..scene import compare, jpeg, m3u, sfv, srr, srr_music, srs
from ..sources.srrdb import Srrdb, SrrdbLimitReached, SrrdbRelease, SrrdbUnavailable
from . import release_name
from .scanner import AUDIO_EXTS, foreign_dirs

log = logging.getLogger(__name__)

SMALL_EXTS = {".sfv", ".nfo", ".m3u", ".m3u8", ".jpg", ".jpeg", ".png", ".cue", ".log", ".txt", ".diz"}
IGNORED_LOCAL = {".srr", ".srs", ".part", ".!qb", ".tmp"}
ISSUE_ACTIONS = {"replace", "retag", "review", "redownload"}
UPLOAD_EXTS = {".nfo", ".sfv", ".m3u", ".m3u8", ".jpg", ".jpeg", ".png", ".cue", ".log"}  # what srrdb keeps
REPAIR_ACTIONS = {"replace", "retag"}  # SceneShelf can fix these from the SRR


@dataclass(slots=True)
class Finding:
    filename: str
    kind: str
    action: str  # keep | replace | retag | review | redownload | info
    detail: str
    upload_candidate: bool = False
    data: bytes | None = field(default=None, repr=False)  # reference bytes for "replace"


@dataclass(slots=True)
class CheckResult:
    status: str  # ok | attention | unverified | error
    detail: str
    reference: str  # srrdb | srr | files | sfv | none
    findings: list[Finding]
    srr_data: bytes | None = None  # an SRR worth caching (downloaded or created)
    srr_origin: str = ""  # srrdb | own
    srr_path: Path | None = None  # the srrdb SRR that srr_data replaces
    fetched: dict[str, bytes] = field(default_factory=dict)  # files downloaded on their own
    name: str = ""  # the release name, when the folder is not named like it
    unproven: bool = False  # not every track has a checksum to compare it with

    @property
    def to_repair(self) -> list[Finding]:
        return [f for f in self.findings if f.action in REPAIR_ACTIONS and f.data is not None]


def _size(n: float) -> str:
    for unit in ("bytes", "KB", "MB"):
        if n < 1024:
            return f"{i18n.decimal(n, 0 if unit == 'bytes' else 1)} {_('bytes') if unit == 'bytes' else unit}"
        n /= 1024
    return f"{i18n.decimal(n, 1)} GB"


class HealthChecker:
    def __init__(self, db: Database, srrdb: Srrdb | None, srr_dir: Path, jpeg_policy: str = "prefer_larger",
                 verify_audio: bool = True, create_own_srr: bool = True,
                 own_for_srrdb: bool = False, srr_dirs: list[Path] | None = None,
                 free_nfos: Callable[[str], Iterable[bytes]] | None = None,
                 file_list: Callable[[str], list[tuple[str, int]]] | None = None,
                 similar_names: Callable[[str], list[str]] | None = None):
        self.db = db
        self.file_list = file_list  # exact names and sizes from predataba.se's files.sql, when imported
        self.similar_names = similar_names  # PreDB names with the same words as a folder name
        self.free_nfos = free_nfos  # NFO copies from sources without a daily limit, tried before srrdb
        self.srrdb = srrdb
        self.srr_dir = srr_dir  # where new SRRs go
        self.srr_dirs = list(dict.fromkeys([srr_dir, *(srr_dirs or [])]))  # where SRRs may already be
        self.own_for_srrdb = own_for_srrdb
        self.jpeg_policy = jpeg_policy
        self.verify_audio = verify_audio
        self.create_own_srr = create_own_srr

    # -- helpers -------------------------------------------------------------
    def crc(self, path: Path) -> str:
        stat = path.stat()
        row = self.db.one("SELECT size, mtime_ns, crc FROM crc_cache WHERE path=?", (str(path),))
        if row and row["size"] == stat.st_size and row["mtime_ns"] == stat.st_mtime_ns:
            return row["crc"]
        value = sfv.crc32_file(path)
        self.db.execute(
            "INSERT INTO crc_cache(path, size, mtime_ns, crc) VALUES(?,?,?,?) ON CONFLICT(path) DO UPDATE "
            "SET size=excluded.size, mtime_ns=excluded.mtime_ns, crc=excluded.crc",
            (str(path), stat.st_size, stat.st_mtime_ns, value),
        )
        return value

    def own_srr_path(self, name: str) -> Path:
        """Where a new own SRR goes; an existing one may also be in an older SRR folder (see has_own_srr)."""
        return self.srr_dir / f"{name}.sceneshelf.srr"

    def has_own_srr(self, name: str) -> bool:
        for path in (d / f"{name}.sceneshelf.srr" for d in self.srr_dirs):
            try:
                srr.read_file(path)
                return True
            except (OSError, srr.SrrError):  # not there, or cut off by a crash: it is made (again)
                continue
        return False

    def _find_srr(self, name: str, folder: Path, include_own: bool) -> tuple[srr.Srr | None, bool]:
        """An SRR for the release: srrdb's (in the folder or cached), or SceneShelf's own.

        SceneShelf's own SRR is a snapshot of the local files. It is a reference
        only for releases srrdb does not know; it can never repair a file that
        srrdb says is wrong, and matching it does not make a release verified.
        Returns the SRR and whether it is SceneShelf's own.
        """
        candidates = [d / f"{name}.srr" for d in self.srr_dirs]  # first: the copy that is kept up to date
        candidates += [p for p in sorted(folder.glob("*.srr")) if not p.name.endswith(".sceneshelf.srr")]
        if include_own:
            candidates += [d / f"{name}.sceneshelf.srr" for d in self.srr_dirs]
        for path in candidates:
            if path.is_file():
                try:
                    return srr.read_file(path), path.name.endswith(".sceneshelf.srr")
                except srr.SrrError as exc:
                    log.warning("ignoring broken SRR %s: %s", path, exc)
        return None, False

    @staticmethod
    def local_files(folder: Path) -> dict[str, Path]:
        """Map lower-case relative name -> path (subfolders such as CD1/ included)."""
        out: dict[str, Path] = {}
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith((".", "@"))]
            for name in files:
                path = Path(root) / name
                rel = path.relative_to(folder).as_posix()
                out[rel.lower()] = path
        return out

    # -- main ----------------------------------------------------------------
    def check(self, folder: Path, allow_download: bool = True, verify_audio: bool = False) -> CheckResult:
        """``verify_audio``: compare the CRC of every track, even when that is switched off in the settings."""
        verify_audio = verify_audio or self.verify_audio
        name = folder.name
        local_all = self.local_files(folder)
        foreign = foreign_dirs(folder)  # an old script's backup folder and the like: no part of the release

        def without(dirs: list[str]) -> dict[str, Path]:
            skip = {d.lower() for d in dirs}
            return {k: p for k, p in local_all.items() if k.split("/", 1)[0] not in skip or "/" not in k}

        local = without(foreign)
        findings: list[Finding] = []
        details: SrrdbRelease | None = None
        srrdb_error = ""
        right = ""
        if self.srrdb:
            try:
                details = self.srrdb.details(name)
                if details is None and (right := release_name.find(self.db, self.srrdb, name, local,
                                                                   self.similar_names, self.file_list) or ""):
                    name = right  # everything below goes by the release's own name
                    details = self.srrdb.details(name)
                    findings.append(Finding(right, "wrong_name", "info",
                                            _("the folder is not named like the release; it was compared as %(name)s",
                                              name=right)))
            except SrrdbUnavailable as exc:
                srrdb_error = _("srrdb unreachable: %(exc)s", exc=exc)
        cached, cached_is_own = self._find_srr(name, folder, include_own=details is None)
        srr_obj = cached
        downloaded: bytes | None = None
        fetched: dict[str, bytes] = {}
        # srrdb's own spelling of every file it lists
        official = {f.name.lower(): f for f in details.files
                    if not f.name.lower().endswith((".srs", ".srr"))} if details else {}

        # Reference: name -> (size or None, CRC or None)
        if details:
            source = "srrdb"
            # .srs/.srr entries are SRR contents, never files of the release folder.
            reference = {key: (f.size, f.crc) for key, f in official.items()}
        else:
            source, reference = self._own_reference(name, local, srr_obj, cached_is_own)

        # A sub-folder the reference lists files in belongs to the release after all.
        listed_dirs = {k.split("/", 1)[0] for k in reference if "/" in k}
        foreign = [d for d in foreign if d.lower() not in listed_dirs]
        local = without(foreign)
        for d in foreign:
            inside = [p for k, p in local_all.items() if k.startswith(d.lower() + "/")]
            size = sum(p.stat().st_size for p in inside)
            findings.append(Finding(d + "/", "foreign_folder", "info",
                                    _n("a folder that is no part of the release: %(n)s file, %(size)s",
                                       "a folder that is no part of the release: %(n)s files, %(size)s",
                                       len(inside), size=_size(size))))

        def load_srr(fresh: bool = False) -> srr.Srr | None:
            """The SRR at hand; downloaded from srrdb when there is none, or again when ``fresh``."""
            nonlocal srr_obj, downloaded
            if (srr_obj is None or fresh) and downloaded is None and allow_download and self.srrdb and details:
                try:
                    data = self.srrdb.download_srr(details.name)
                    srr_obj, downloaded = srr.read(data), data
                except (SrrdbLimitReached, SrrdbUnavailable, FileNotFoundError, srr.SrrError) as exc:
                    log.info("no SRR for %s: %s", name, exc)
            return srr_obj

        free_cache: list[bytes] | None = None

        def free_nfo(fname: str) -> bytes | None:
            """An NFO from nfodb.ru or predataba.se, used only when it is byte for byte the released one."""
            nonlocal free_cache
            size, crc = reference.get(fname, (None, None))
            if not (fname.endswith(".nfo") and crc and self.free_nfos):
                return None
            if free_cache is None:
                try:
                    free_cache = list(self.free_nfos(name))
                except Exception as exc:  # a free source failing must not stop the check
                    log.info("free NFO sources for %s: %s", name, exc)
                    free_cache = []
            for data in free_cache:
                if sfv.crc32_bytes(data) == crc.upper() and (size is None or len(data) == size):
                    return data
            return None

        def exact(fname: str, data: bytes) -> bool:
            size, crc = reference[fname]
            return (size is None or len(data) == size) and (not crc or sfv.crc32_bytes(data) == crc.upper())

        def on_hand(fname: str) -> bytes | None:
            """The bytes srrdb lists for ``fname``, without a download that counts."""
            if (data := free_nfo(fname)) is not None:
                return data
            if srr_obj and (data := _stored(srr_obj, fname, lambda d: exact(fname, d))) is not None:
                return data
            rel = official[fname].name
            for folder_ in self.srr_dirs:
                kept = folder_ / "files" / name / rel
                if _inside(rel) and kept.is_file() and exact(fname, data := kept.read_bytes()):
                    return data
            return None

        def needed(fname: str) -> bool:
            if os.path.splitext(fname)[1] in AUDIO_EXTS:
                return False
            path, crc = local.get(fname), reference[fname][1]
            return path is None or bool(crc and self.crc(path) != crc)

        def reference_bytes(fname: str) -> bytes | None:
            if source != "srrdb":
                if (data := free_nfo(fname)) is not None:
                    return data
                item = load_srr().get(fname) if load_srr() else None
                return item.data if item else None
            if (data := on_hand(fname)) is not None:
                return data
            if not (allow_download and self.srrdb):
                return None
            rel = official[fname].name
            # srrdb counts every download: one file is fetched on its own, two or more as one SRR.
            if downloaded is None and _inside(rel) and [k for k in reference if needed(k) and on_hand(k) is None] == [fname]:
                try:
                    data = self.srrdb.download_file(details.name, rel)
                    if exact(fname, data):
                        fetched[rel] = data
                        return data
                except (SrrdbLimitReached, SrrdbUnavailable) as exc:
                    log.info("no %s for %s: %s", rel, name, exc)
                    return None
                except FileNotFoundError:
                    pass  # not on its own: the SRR may still have it
            container = load_srr(fresh=True)
            return _stored(container, fname, lambda d: exact(fname, d)) if container else None

        def track_srs(fname: str, path: Path) -> bytes | None:
            """The SRS of an audio file whose audio is intact and only its tags changed."""
            container = load_srr()
            if container is None:
                return None
            base = os.path.basename(fname).lower()
            for item in container.by_extension(".srs"):
                try:
                    info = srs.read(item.data)
                except (srs.SrsError, struct.error):
                    continue
                if info.name.lower() == base and srs.matches(info, path):
                    return item.data
            return None

        # 1) files the reference knows about
        for key, (size, crc) in reference.items():
            ext = os.path.splitext(key)[1]
            path = local.get(key)
            if ext in AUDIO_EXTS:
                if path is None:
                    findings.append(Finding(key, "missing", "redownload", _("audio file is missing")))
                    continue
                if size is not None and path.stat().st_size != size:
                    kind, detail = "size_mismatch", _("size %(found)s instead of %(size)s",
                                                      found=path.stat().st_size, size=size)
                elif verify_audio and crc and self.crc(path) != crc:
                    kind, detail = "crc_mismatch", _("audio CRC does not match")
                else:
                    continue
                if key.endswith(srs.EXTS) and (data := track_srs(key, path)) is not None:
                    findings.append(Finding(key, "tags_changed", "retag",
                                            _("the audio is intact, only the tags were changed; the original tags can be restored from the "
                                              "SRS"), data=data))
                else:
                    findings.append(Finding(key, kind, "redownload", detail))
                continue
            if path is None:
                data = reference_bytes(key)
                if data is not None:
                    findings.append(Finding(key, "missing", "replace", _("file is missing; an exact copy can be restored"),
                                            data=data))
                else:
                    findings.append(Finding(key, "missing", "review",
                                            _("file is missing; no SRR yet (srrdb's daily download limit?)") if details else
                                            _("file is missing; it can be restored once srrdb has the release")))
                continue
            if crc and self.crc(path) == crc:
                continue
            if crc is None and size is not None and path.stat().st_size == size:
                # The size matches, but a pre-allocated download has the right size and only zeros in it.
                findings.extend(self._standalone(key, path, local))
                continue
            data = reference_bytes(key)
            if data is None:
                if crc is None:
                    findings.append(Finding(key, "size_mismatch", "review",
                                            _("size %(found)s instead of %(size)s (PreDB file list); a repair needs srrdb's SRR",
                                              found=path.stat().st_size, size=size)))
                else:
                    findings.append(Finding(key, "crc_mismatch", "review",
                                            _("differs from srrdb; checking the content needs the SRR, which is not downloaded yet")))
                continue
            verdict = compare.compare(key, path.read_bytes(), data, self.jpeg_policy)
            findings.append(Finding(key, verdict.kind.value, verdict.action.value, verdict.reason,
                                    verdict.upload_candidate,
                                    data if verdict.action == compare.Action.REPLACE else None))

        # 2) local files the reference does not know
        pre_listed: dict[str, int] | None = None
        if source == "srrdb" and self.file_list:
            pre_listed = {fname.lower().rsplit("/", 1)[-1]: size for fname, size in self.file_list(name)} or None
        for key, path in local.items():
            ext = os.path.splitext(key)[1]
            if key in reference or ext in IGNORED_LOCAL:
                continue
            if source == "none" or (source == "sfv" and ext in SMALL_EXTS):
                findings.extend(self._standalone(key, path, local))
            elif source == "srrdb" and self._srrdb_lacks(key, path, reference, name, pre_listed):
                damage = self._standalone(key, path, local)
                findings.extend(damage or [Finding(key, "not_on_srrdb", "info",
                                                   _("srrdb does not have this file yet; you can upload it"),
                                                   upload_candidate=True)])
            elif reference:
                findings.append(Finding(key, "unknown_file", "info", _("not part of the release")))

        if source in ("none", "sfv"):
            findings.extend(self._sfv_less_checks(local, reference))

        # 3) SRR worth caching: srrdb's (downloaded, or completed), or one of a verified release.
        srr_data, origin, replaces = None, "", None
        base = srr_obj if not cached_is_own or downloaded else None
        if source == "srrdb" and base:
            data = downloaded
            # What srrdb lists and the kept SRR lacks: add it, from the library or the download.
            for key, listed_file in official.items():
                path, crc = local.get(key), reference[key][1]
                if (os.path.splitext(key)[1] not in SMALL_EXTS or not crc or not _inside(listed_file.name)
                        or _stored(base, key, lambda d: exact(key, d)) is not None):
                    continue
                if path is not None and path.stat().st_size < 16 * 1024 * 1024 and self.crc(path) == crc:
                    new = path.read_bytes()
                elif (new := fetched.get(listed_file.name)) is None:
                    continue
                if data is None:
                    data = base.path.read_bytes() if base.path else None
                if data is not None:
                    data = srr.put(data, srr.StoredFile(listed_file.name, new))
            if data is not None:
                srr_data, origin = data, "srrdb"
                replaces = cached.path if cached and not cached_is_own else None
        elif downloaded:
            srr_data, origin = downloaded, "srrdb"
        # srrdb's own SRR (with SRS) can be fetched whenever a repair needs it, so a snapshot of a release
        # srrdb has only saves that download, at about 1 MB per release: off unless asked for.
        if (srr_data is None and cached is None and self.create_own_srr
                and source in (("srrdb", "files", "sfv") if self.own_for_srrdb else ("files", "sfv"))
                and not self.has_own_srr(name)
                and not any(f.action in ISSUE_ACTIONS for f in findings)):
            srr_data, origin = self.build_srr(folder, local, name), "own"

        # Everything above compares names in lower case. What it reports carries the real spelling: the
        # file's own, or the reference's for a missing one, so a repair or upload finds the right file.
        spelled = {item.name.lower(): item.name for item in srr_obj.stored} if srr_obj else {}
        spelled |= {key: f.name for key, f in official.items()}
        spelled |= {key: path.relative_to(folder).as_posix() for key, path in local_all.items()}
        for finding in findings:
            finding.filename = spelled.get(finding.filename, finding.filename)

        status, detail = self._verdict(source, cached_is_own, reference, findings, srrdb_error)
        track_crcs = [crc for key, (_size_, crc) in reference.items() if os.path.splitext(key)[1] in AUDIO_EXTS]
        unproven = not track_crcs or not all(track_crcs)
        if source != "srrdb":  # a disc whose SFV has not arrived yet is in no reference
            unproven |= any(os.path.splitext(key)[1] in AUDIO_EXTS and key not in reference for key in local)
        return CheckResult(status, detail, source, findings, srr_data, origin, replaces, fetched, right, unproven)

    def _own_reference(self, name: str, local: dict[str, Path], srr_obj: srr.Srr | None,
                       is_own: bool) -> tuple[str, dict[str, tuple[int | None, str | None]]]:
        """What to compare a release with that srrdb does not have: (source, name -> (size or None, CRC or None))."""
        reference: dict[str, tuple[int | None, str | None]] = {}
        source = "none"
        if srr_obj and not is_own:
            source = "srr"
            reference = self._srr_reference(srr_obj)
        elif listed := (self.file_list(name) if self.file_list else []):
            # Every released file with its exact size, as listed at pre time. The CRCs come from
            # the release's own SFV (audio) and SceneShelf's own SRR (small files of the same size).
            source = "files"
            # A file listed without its folder (CD1/...) is matched by name, when that name is unique here.
            by_base: dict[str, list[str]] = {}
            for key in local:
                by_base.setdefault(key.rsplit("/", 1)[-1], []).append(key)
            for fname, size in listed:
                key = fname.lower()
                if key not in local and "/" not in key and len(by_base.get(key, [])) == 1:
                    key = by_base[key][0]
                reference[key] = (size, None)
            known: dict[str, tuple[int | None, str | None]] = {}
            if srr_obj:
                known.update(self._srr_reference(srr_obj))
            for key, path in local.items():
                if key.endswith(".sfv"):
                    prefix = key.rsplit("/", 1)[0] + "/" if "/" in key else ""
                    for fname, crc in sfv.parse_bytes(path.read_bytes()).items():
                        known.setdefault((prefix + fname).lower(), (None, crc))
            for key, (size, _unused) in reference.items():
                ref_size, crc = known.get(key, (None, None))
                if crc and ref_size in (None, size):
                    reference[key] = (size, crc)
        elif srr_obj:
            source = "srr"
            reference = self._srr_reference(srr_obj)
        else:
            for key, path in local.items():
                if key.endswith(".sfv"):
                    source = "sfv"
                    for fname, crc in sfv.parse_bytes(path.read_bytes()).items():
                        prefix = key.rsplit("/", 1)[0] + "/" if "/" in key else ""
                        reference[(prefix + fname).lower()] = (None, crc)
        return source, reference

    @staticmethod
    def _verdict(source: str, cached_is_own: bool, reference: dict, findings: list[Finding],
                 srrdb_error: str) -> tuple[str, str]:
        """Status and detail of a finished check."""
        issues = [f for f in findings if f.action in ISSUE_ACTIONS]
        if issues:
            status = "attention"
            detail = _n("%(n)s issue", "%(n)s issues", len(issues))
        elif source == "srrdb":
            status, detail = "ok", _("matches srrdb")
        elif source == "files":
            status, detail = "ok", _("complete: every file matches the PreDB file list in name and size")
            if any(crc for size, crc in reference.values()):
                detail += _(", audio checked against the SFV")
        elif source == "srr" and cached_is_own:
            status, detail = "unverified", _("unchanged since SceneShelf first saw it; release not on srrdb")
        elif source == "srr":
            status, detail = "ok", _("matches SRR")
        elif source == "sfv":
            status, detail = "unverified", _("SFV checks out; release not on srrdb") + (f" ({srrdb_error})" if srrdb_error else "")
        else:
            status, detail = "unverified", _("no SFV and no srrdb entry")
        return status, detail

    @staticmethod
    def _srrdb_lacks(key: str, path: Path, reference: dict, release: str,
                     pre_listed: dict[str, int] | None) -> bool:
        """Is this a scene file of the release that srrdb is missing (and not something a user added)?"""
        ext = os.path.splitext(key)[1]
        if ext not in UPLOAD_EXTS or path.stat().st_size > 16 * 1024 * 1024:
            return False
        if pre_listed is not None:  # the PreDB file list says exactly what was released
            return pre_listed.get(key.rsplit("/", 1)[-1]) == path.stat().st_size
        if any(os.path.splitext(other)[1] == ext for other in reference):
            return False  # srrdb has its own file of this kind; a second one is more likely an addition
        base = key.rsplit("/", 1)[-1]
        artist = release.split("-", 1)[0].lower()
        return base.startswith(("00-", "000-", "00_")) or (len(artist) > 2 and base.startswith(artist))

    @staticmethod
    def _srr_reference(container: srr.Srr) -> dict[str, tuple[int | None, str | None]]:
        reference: dict[str, tuple[int | None, str | None]] = {}
        for item in container.stored:
            if not item.name.lower().endswith(".srs"):
                reference[item.name.lower()] = (item.size, sfv.crc32_bytes(item.data))
        for sfv_file in container.by_extension(".sfv"):
            folder, slash, _name = sfv_file.name.rpartition("/")  # CD1/x.sfv lists CD1/ tracks
            for fname, crc in sfv.parse_bytes(sfv_file.data).items():
                reference.setdefault((folder + slash + fname).lower(), (None, crc))
        return reference

    def _standalone(self, key: str, path: Path, local: dict[str, Path]) -> list[Finding]:
        """Checks that need no reference at all."""
        ext = os.path.splitext(key)[1]
        if ext not in {".jpg", ".jpeg", ".nfo", ".txt", ".m3u", ".m3u8"}:
            return []  # a track or a video of some GB is not read into memory for nothing
        data = path.read_bytes()
        if ext in {".jpg", ".jpeg"}:
            result = jpeg.check(data)
            if not result.ok:
                return [Finding(key, f"jpeg_{result.status}", "review", result.detail)]
        elif ext in {".nfo", ".txt"}:
            if b"\x00" * 64 in data:
                return [Finding(key, "zero_filled", "review", _("contains zero-filled blocks"))]
        else:
            missing = [e for e in m3u.entries(data) if e not in local]
            if missing:
                return [Finding(key, "playlist_broken", "info", _n("%(n)s playlist entry not found", "%(n)s playlist entries not found",
                                                                   len(missing)))]
        return []

    def _sfv_less_checks(self, local: dict[str, Path], reference: dict) -> list[Finding]:
        out = []
        audio = [k for k in local if os.path.splitext(k)[1] in AUDIO_EXTS]
        if not any(k.endswith(".sfv") for k in local):
            out.append(Finding("*.sfv", "no_sfv", "info", _("release has no SFV")))
        if not any(k.endswith(".nfo") for k in local):
            out.append(Finding("*.nfo", "no_nfo", "info", _("release has no NFO")))
        for key in audio:
            if reference and key not in reference:
                out.append(Finding(key, "not_in_sfv", "info", _("audio file not listed in the SFV")))
        return out

    def build_srr(self, folder: Path, local: dict[str, Path] | None = None, name: str = "") -> bytes:
        """Create an SRR the way pyReScene does for music releases.

        It stores the NFO, SFV, playlists, proofs, logs, cue sheets and one SRS per
        MP3, MP2 or FLAC track (its tags, size, CRC and an audio signature), so changed
        tags can later be restored bit for bit. A track that fails its SFV gets no
        SRS: it would preserve the damage.

        One thing pyReScene cannot know: with the PreDB's file list, a file that was
        never part of the release (another release's playlist, say) stays out.
        """
        local = local or self.local_files(folder)
        name = name or folder.name
        files = {path.relative_to(folder).as_posix(): path for path in local.values()}
        good = [rel.rsplit("/", 1)[-1][:-4] for rel in files if rel.lower().endswith((".sfv", ".nfo", ".m3u"))]
        released = {n.lower().rsplit("/", 1)[-1] for n, _size_ in self.file_list(name)} if self.file_list else set()
        if not any(rel.rsplit("/", 1)[-1].lower() in released for rel in files if rel.lower().endswith(srs.EXTS)):
            released = set()  # not this release's list
        stored = [srr.StoredFile(rel, path.read_bytes()) for rel, path in sorted(files.items())
                  if srr_music.keeps(name, rel, path, good) and path.stat().st_size < 16 * 1024 * 1024
                  and (not released or rel.rsplit("/", 1)[-1].lower() in released)]
        expected: dict[str, str] = {}
        for key, path in local.items():
            if key.endswith(".sfv"):
                expected.update({os.path.basename(f).lower(): c for f, c in sfv.parse_bytes(path.read_bytes()).items()})
        names = srr_music.srs_names(sorted(files))
        for rel, srs_name in sorted(names.items()):
            want = expected.get(rel.rsplit("/", 1)[-1].lower())
            if want and self.crc(files[rel]) != want:
                continue
            try:
                stored.append(srr.StoredFile(srs_name, srs.create(files[rel])))
            except (OSError, srs.SrsError) as exc:
                log.info("no SRS for %s: %s", files[rel], exc)
        # pyReScene's order for music: NFO first, then by name.
        stored.sort(key=lambda s: "-" if s.name.lower().endswith(".nfo") else s.name)
        return srr.write(stored, f"{APP_NAME} {__version__}")


def _stored(container: srr.Srr, fname: str, ok: Callable[[bytes], bool]) -> bytes | None:
    """The stored file ``fname`` (with or without its folder) that passes ``ok``."""
    for item in container.stored:
        low = item.name.lower()
        if (low == fname or low.rsplit("/", 1)[-1] == fname) and ok(item.data):
            return item.data
    return None


def _inside(rel: str) -> bool:
    """A file name from srrdb that stays inside the folder it is written to."""
    parts = rel.replace("\\", "/").split("/")
    return all(p not in ("", ".", "..") for p in parts) and ":" not in parts[0]
