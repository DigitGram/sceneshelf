"""Sort releases into the library by template, and undo it if needed.

Templates use ``{tokens}``; the first library path is the root. Example::

    {genre}/{year}/{month}/{release}        ->  Hard Rock/2023/06/Some-Release-2023-GRP
    {year}/{month}/{day}/{genre}/{release}  ->  2023/06/08/Hard Rock/Some-Release-2023-GRP

Tokens: release, artist, title, group, year, month, day, date, genre (main genre
from the ID3 list, folder-safe), genre_full (exact genre), family (Metal, Rock, ...),
initial, source.
Date tokens use the pre time in the configured time zone. A release without a
pre time goes to ``sort_unknown_date`` instead, and so does one whose pre time is
only good to a few hours when the folder would differ within them.

Every operation is written to the journal under a batch id, so a whole run can
be undone.
"""

from __future__ import annotations

import os
import re
import string
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo

from ..i18n import _
from ..db import Database
from .safefs import SafeFS, SafetyError
from ..integrations.torrent import TorrentClient, may_have_moved
from ..scene import dates, genres, names

DATE_TOKENS = {"year", "month", "day", "date"}  # pre time
RELEASED_TOKENS = {"rel_year", "rel_month", "rel_day", "rel_date"}  # official release date
TOKENS = {"release", "artist", "title", "group", "genre", "genre_full", "family", "initial", "source"} | DATE_TOKENS \
    | RELEASED_TOKENS


class TemplateError(ValueError):
    pass


def template_tokens(template: str) -> set[str]:
    found = {field for _, field, _, _ in string.Formatter().parse(template) if field}
    unknown = found - TOKENS
    if unknown:
        raise TemplateError(_("unknown token(s): %(unknown)s", unknown=', '.join(sorted(unknown))))
    return found


def _safe(value: str) -> str:
    value = re.sub(r'[<>:"\\|?*\x00-\x1f]', "", value).replace("/", "-").strip(" .")
    return value or "_"


def check_unknown_date_template(template: str) -> None:
    """The template for releases without a pre time must work without one."""
    template_tokens(template)
    render(template, "Artist-Album-2020-GROUP", "Rock", None, "UTC", "Unknown", "-")


def safe_part(value: str) -> str:
    """One folder name: no slashes or characters other systems refuse."""
    return _safe(value)


@dataclass(slots=True)
class Plan:
    release_id: int | None
    name: str
    src: Path
    dst: Path
    reason: str = ""

    @property
    def changes(self) -> bool:
        return self.src != self.dst


def _date_values(pretime: int, tz: str) -> dict[str, str]:
    moment = datetime.fromtimestamp(pretime, timezone.utc).astimezone(ZoneInfo(tz))
    return {"year": f"{moment:%Y}", "month": f"{moment:%m}", "day": f"{moment:%d}", "date": f"{moment:%Y-%m-%d}"}


def render(template: str, name: str, genre: str | None, pretime: int | None, tz: str,
           unknown_genre: str, slash: str = "-", release_date: str | None = None,
           genre_exact: str | None = None, margin_hours: int = 0) -> str:
    """``genre`` is the main genre (ID3 list), ``genre_exact`` the genre as the NFO states it.
    ``margin_hours``: how far the pre time may be off; the date must be the same anywhere within it."""
    exact = genre_exact or genre
    tokens = template_tokens(template)
    parsed = names.parse(name)
    values = {
        "release": name,
        "artist": _safe(parsed.artist or "Unknown"),
        "title": _safe(parsed.title or name),
        "group": _safe(parsed.group or "NOGRP"),
        "genre": genres.folder_safe(genres.primary(genre), slash) if genre else _safe(unknown_genre),
        "genre_full": genres.folder_safe(exact, slash) if exact else _safe(unknown_genre),
        "family": ("Audiobook" if genre == "Audiobook" else genres.family(exact)) if exact else _safe(unknown_genre),
        "initial": parsed.initial,
        "source": parsed.source or "UNKNOWN",
    }
    if tokens & DATE_TOKENS:
        if not pretime:
            raise TemplateError(_("no pre time"))
        values.update(_date_values(pretime, tz))
        used = tokens & DATE_TOKENS
        for shift in (-margin_hours * 3600, margin_hours * 3600) if margin_hours else ():
            other = _date_values(pretime + shift, tz)
            if any(other[token] != values[token] for token in used):
                raise TemplateError(_("pre time too close to a date change to be sure"))
    if needed := tokens & RELEASED_TOKENS:
        released = dates.ReleaseDate.parse_stored(release_date)
        if released is None:
            raise TemplateError(_("no release date"))
        if needed & {"rel_month", "rel_day", "rel_date"} and released.month is None:
            raise TemplateError(_("release date %(released)s has no month", released=released))
        if needed & {"rel_day", "rel_date"} and released.day is None:
            raise TemplateError(_("release date %(released)s has no day", released=released))
        values.update(rel_year=f"{released.year:04d}", rel_month=f"{released.month or 0:02d}",
                      rel_day=f"{released.day or 0:02d}", rel_date=str(released))
    rendered = template.format(**values)
    parts = [p for p in rendered.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def sortable_name(name: str) -> bool:
    """Only scene release folders are moved: no spaces, artist, year and group present."""
    return " " not in name and names.is_music_name(name)


def plan_for(root: Path, src: Path, template: str, unknown_date_template: str, genre: str | None,
             pretime: int | None, tz: str, unknown_genre: str, slash: str, release_id: int | None = None,
             release_date: str | None = None, genre_exact: str | None = None, margin_hours: int = 0) -> Plan:
    name = src.name
    try:
        rel = render(template, name, genre, pretime, tz, unknown_genre, slash, release_date, genre_exact,
                     margin_hours)
        reason = ""
    except TemplateError as exc:
        try:
            rel = render(unknown_date_template, name, genre, None, tz, unknown_genre, slash, genre_exact=genre_exact)
        except TemplateError as no_date:  # a template for releases without a date that needs one
            return Plan(release_id, name, src, src, _("kept: %(exc)s; the template for no date: %(no_date)s",
                                                      exc=exc, no_date=no_date))
        reason = str(exc)
    if not rel.endswith(name):
        rel = f"{rel}/{name}"
    parts = Path(rel).parts
    if Path(rel).is_absolute() or ".." in parts or parts[-1] != name:
        return Plan(release_id, name, src, src, _("kept: template gives an unsafe path (%(rel)s)", rel=rel))
    return Plan(release_id, name, src, root / rel, reason)


# -- transfers -------------------------------------------------------------------

class TransferError(RuntimeError):
    pass


def can_hardlink(src_dir: Path, dst_dir: Path) -> bool:
    """Really try it: separate bind mounts of one disk still fail with EXDEV."""
    return SafeFS([str(dst_dir.parent)], [str(src_dir.parent)]).probe_hardlink(src_dir, dst_dir)


class Mover:
    """Carries out sorting plans. Every file operation goes through ``SafeFS``."""

    # A torrent client moves in the background. It must have started within CLIENT_START seconds
    # (the target folder appears) and finished within CLIENT_FINISH (the client has the torrent
    # at its new place). A client may queue moves, hence the generous start.
    CLIENT_START = 600
    CLIENT_FINISH = 6 * 3600
    poll = 2.0

    def __init__(self, db: Database, fs: SafeFS, client: TorrentClient | None = None,
                 backup_dir: Path | None = None):
        self.db = db
        self.fs = fs
        self.client = client
        self.backup_dir = backup_dir

    def _wait_for_client(self, src: Path, dst: Path) -> None:
        """Until the client has really moved the release: checking or sorting it earlier finds half a folder.

        Done is when the client has the torrent at its new place. The old folder is no sign: a client
        moves only the torrent's own files and leaves anything else there (@eaDir, Thumbs.db).
        """
        start = time.monotonic()
        while not (os.path.lexists(dst) and self.client.find(str(dst)) is not None):
            waited = time.monotonic() - start
            if not os.path.lexists(dst) and waited > self.CLIENT_START:
                raise TransferError(_("the torrent client did not start moving %(name)s; see the client for why",
                                      name=src.name))
            if waited > self.CLIENT_FINISH:
                raise TransferError(_("the torrent client is still moving %(name)s; the next scan picks it up",
                                      name=src.name))
            time.sleep(self.poll)

    def _journal(self, batch: str, op: str, src: Path, dst: Path, backup: str | None = None) -> None:
        self.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
                        (batch, op, str(src), str(dst), backup, int(time.time())))

    def transfer(self, plan: Plan, mode: str, batch: str, from_inbox: bool) -> str:
        """Carry out one plan. Returns the operation actually used."""
        src, dst = plan.src, plan.dst
        if os.path.lexists(dst):
            raise TransferError(_("target exists: %(dst)s", dst=dst))
        if self.fs.root_of(dst, self.fs.library) is None:
            raise TransferError(_("target is not inside the library: %(dst)s", dst=dst))
        op = self._choose(mode, src, dst, from_inbox)
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if op == "hardlink":
                self.fs.link_tree(src, dst)
            elif op == "client":
                torrent = self.client.find(str(src)) if self.client else None
                if torrent is None:
                    raise TransferError(_("torrent client does not know this folder"))
                content = PurePosixPath(torrent.content_path)
                # The client moves what lies in its save path: that must be exactly this folder.
                if content.name != dst.name or content.parent != PurePosixPath(torrent.save_path):
                    raise TransferError(_("torrent name differs from the folder name; cannot move via client"))
                try:
                    self.client.move(torrent, str(dst.parent))
                except Exception as exc:
                    if may_have_moved(exc):
                        self._journal(batch, op, src, dst)
                    raise
                self._journal(batch, op, src, dst)  # the client has it: Undo must work even while it moves
                self._wait_for_client(src, dst)
                return op
            elif op == "copy":
                self.fs.copy_tree(src, dst)
            else:
                self.fs.rename(src, dst)
                op = "move"
        except (OSError, SafetyError) as exc:
            self.fs.remove_empty_dirs(dst.parent)
            raise TransferError(str(exc)) from exc
        self._journal(batch, op, src, dst)
        if op == "move":
            self.fs.remove_empty_dirs(src.parent)
        return op

    def _choose(self, mode: str, src: Path, dst: Path, from_inbox: bool) -> str:
        if not from_inbox:
            # Reorganising the library: a plain rename, unless the client still seeds it.
            if self.client and self.client.seeds(str(src)):
                return "client"
            return "move"
        if mode != "auto":
            return mode
        if self.fs.probe_hardlink(src.parent, dst.parent):
            return "hardlink"
        if self.client and self.client.seeds(str(src)):
            return "client"
        return "copy"  # never break seeding silently

    def undo(self, batch: str) -> list[str]:
        problems = []
        rows = self.db.query("SELECT * FROM journal WHERE batch=? AND undone=0 ORDER BY id DESC", (batch,))
        by_client = {r["dst"] for r in self.db.query("SELECT dst FROM journal WHERE batch=? AND op='client'", (batch,))}
        awaited = set()  # folders the torrent client may still move something to
        for row in rows:
            src, dst = Path(row["src"]), Path(row["dst"])
            try:
                if row["op"] == "move":
                    self.fs.rename(dst, src)
                elif row["op"] in ("hardlink", "copy"):
                    if not src.exists():
                        raise TransferError(_("the original %(src)s is gone; keeping %(dst)s", src=src, dst=dst))
                    self.fs.to_trash(dst)  # the original is still there; the trash keeps this one too
                elif row["op"] == "client":
                    awaited.add(row["dst"])
                    if not self.client:  # fail, so that Undo stays possible
                        raise TransferError(_("no torrent client is set up; add it again to undo this move"))
                    torrent = self.client.find(str(dst))
                    if (torrent or self.client.find(str(src)) is None
                            or time.time() - row["created_at"] > self.CLIENT_FINISH):
                        awaited.discard(row["dst"])  # it has arrived, or it never will
                    if torrent is None:
                        raise TransferError(_("torrent not found in client"))
                    self.client.move(torrent, str(src.parent))  # not awaited: this runs in a page request
                elif row["op"] == "retag":
                    # the changed track is in the trash: swap it back, the restored one goes to the trash
                    if not src.exists():
                        raise TransferError(_("the changed track %(src)s is no longer in the trash", src=src))
                    self.fs.to_trash(dst)
                    self.fs.from_trash(src, dst)
                elif row["op"] == "trash":  # a duplicate or replaced copy: put it back where it was
                    if row["src"] in awaited:
                        raise TransferError(_("the torrent client may still move the new copy there; undo later, or remove the torrent in "
                                              "the client first"))
                    if row["src"] in by_client and os.path.lexists(src):
                        raise TransferError(_("%(src)s is still there: wait until the torrent client has moved the new copy away, "
                                              "move away what it left behind, then undo again", src=src))
                    self.fs.from_trash(dst, src)
                    # The entry of this path may describe the copy that had taken its place.
                    self.db.execute("UPDATE releases SET status='new', status_detail=NULL, checked_at=NULL WHERE path=?",
                                    (row["src"],))
                elif row["op"] == "replace":
                    if row["backup"]:
                        if self.backup_dir is None:
                            raise TransferError(_("no backup folder configured"))
                        self.fs.replace_small_file(dst.parent, dst.name, Path(row["backup"]).read_bytes(),
                                                   self.backup_dir)
                    else:  # the file had been missing and was restored
                        self.fs.to_trash(dst)
                self.db.execute("UPDATE journal SET undone=1 WHERE id=?", (row["id"],))
                self.fs.remove_empty_dirs(dst.parent)
            except Exception as exc:  # also a torrent client that does not answer: the other rows still go back
                problems.append(f"{dst.name}: {exc}")
        return problems


def new_batch() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
