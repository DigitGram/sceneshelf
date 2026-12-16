"""Decide what a hash mismatch on a small release file really means.

A different CRC alone is no reason to replace a file: the release would no
longer match its torrent. SceneShelf replaces a file only when the local copy
is provably incomplete or damaged and the reference is not. Cosmetic
differences (line endings, trailing blanks, comments) are left alone, and a
local copy that is *more* complete than srrdb's becomes an upload candidate.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from enum import StrEnum

from ..i18n import _
from . import jpeg, m3u, nfo, sfv


class Kind(StrEnum):
    IDENTICAL = "identical"
    COSMETIC = "cosmetic"  # same content, different bytes: keep local
    LOCAL_INCOMPLETE = "local_incomplete"  # local truncated or missing entries
    LOCAL_DAMAGED = "local_damaged"  # local unreadable (zero filled, broken jpg)
    REFERENCE_INCOMPLETE = "reference_incomplete"  # srrdb has less: upload candidate
    REFERENCE_DAMAGED = "reference_damaged"
    DIFFERENT = "different"  # both plausible, content differs: user decides


class Action(StrEnum):
    KEEP = "keep"
    REPLACE = "replace"
    REVIEW = "review"


@dataclass(slots=True)
class Verdict:
    kind: Kind
    action: Action
    reason: str
    upload_candidate: bool = False


TEXT_EXTS = {".nfo", ".txt", ".cue", ".log", ".diz"}
JPEG_EXTS = {".jpg", ".jpeg"}


def _zero_damaged(data: bytes) -> bool:
    return b"\x00" * 64 in data


def _text_lines(data: bytes) -> list[str]:
    text = nfo.decode(data).replace("\r", "")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _compare_lists(local: list[str], ref: list[str], what: str) -> Verdict:
    if local == ref:
        return Verdict(Kind.COSMETIC, Action.KEEP, _("same %(what)s, only formatting differs", what=what))
    if not local:
        return Verdict(Kind.LOCAL_INCOMPLETE, Action.REPLACE, _("local file has no %(what)s", what=what))
    if not ref:
        return Verdict(Kind.REFERENCE_INCOMPLETE, Action.KEEP, _("the SRR's copy has no %(what)s", what=what), True)
    local_set, ref_set = set(local), set(ref)
    if local_set == ref_set:
        return Verdict(Kind.COSMETIC, Action.KEEP, _("same %(what)s in a different order", what=what))
    if local_set < ref_set:
        missing = len(ref_set - local_set)
        return Verdict(Kind.LOCAL_INCOMPLETE, Action.REPLACE, _("local file lacks %(missing)s of %(total)s %(what)s",
                                                                missing=missing, total=len(ref_set), what=what))
    if ref_set < local_set:
        extra = len(local_set - ref_set)
        return Verdict(Kind.REFERENCE_INCOMPLETE, Action.KEEP, _("the SRR's copy lacks %(extra)s %(what)s",
                                                                 extra=extra, what=what), True)
    return Verdict(Kind.DIFFERENT, Action.REVIEW, _("%(what)s differ on both sides; please compare them yourself",
                                                    what=what))


def _compare_text(local: bytes, ref: bytes) -> Verdict:
    if _zero_damaged(local) and not _zero_damaged(ref):
        return Verdict(Kind.LOCAL_DAMAGED, Action.REPLACE, _("local file contains zero-filled blocks"))
    if _zero_damaged(ref) and not _zero_damaged(local):
        return Verdict(Kind.REFERENCE_DAMAGED, Action.KEEP, _("the SRR's copy contains zero-filled blocks"), True)
    a, b = _text_lines(local), _text_lines(ref)
    if a == b:
        return Verdict(Kind.COSMETIC, Action.KEEP, _("same text, only line endings or trailing blanks differ"))
    joined_a, joined_b = "\n".join(a), "\n".join(b)
    # Truncation: one side is a prefix of the other (the cut may fall mid-line).
    if joined_a.strip() and len(joined_a) < len(joined_b) and joined_b.startswith(joined_a.rstrip()):
        return Verdict(Kind.LOCAL_INCOMPLETE, Action.REPLACE,
                       _("local text is cut off (%(local)s of %(total)s characters)",
                         local=len(joined_a), total=len(joined_b)))
    if joined_b.strip() and len(joined_b) < len(joined_a) and joined_a.startswith(joined_b.rstrip()):
        return Verdict(Kind.REFERENCE_INCOMPLETE, Action.KEEP, _("the SRR's copy is cut off"), True)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    only_local = sum(i2 - i1 for tag, i1, i2, _, _ in matcher.get_opcodes() if tag in ("delete", "replace"))
    only_ref = sum(j2 - j1 for tag, _, _, j1, j2 in matcher.get_opcodes() if tag in ("insert", "replace"))
    if only_local == 0 and only_ref:
        return Verdict(Kind.LOCAL_INCOMPLETE, Action.REPLACE, _("local text lacks %(n)s lines",
                                                                n=only_ref))
    if only_ref == 0 and only_local:
        return Verdict(Kind.REFERENCE_INCOMPLETE, Action.KEEP, _("the SRR's copy lacks %(n)s lines",
                                                                 n=only_local), True)
    return Verdict(Kind.DIFFERENT, Action.REVIEW,
                   _("texts differ (%(ratio)s similar)", ratio=f"{matcher.ratio():.0%}"))


def _compare_jpeg(local: bytes, ref: bytes, policy: str) -> Verdict:
    lc, rc = jpeg.check(local), jpeg.check(ref)
    if not lc.ok and rc.ok:
        return Verdict(Kind.LOCAL_DAMAGED, Action.REPLACE, _("local image is %(status)s",
                                                             status=_(lc.status.replace('_', ' '))))
    if lc.ok and not rc.ok:
        return Verdict(Kind.REFERENCE_DAMAGED, Action.KEEP,
                       _("the SRR's image is %(status)s", status=_(rc.status.replace('_', ' '))), True)
    if not lc.ok and not rc.ok:
        action = Action.REPLACE if len(ref) > len(local) else Action.KEEP
        return Verdict(Kind.DIFFERENT, action, _("both images are damaged; the larger one wins"))
    if policy == "prefer_larger":
        if len(ref) > len(local):
            return Verdict(Kind.DIFFERENT, Action.REPLACE,
                           _("both images are valid; the SRR's is larger (%(ref)s instead of %(local)s bytes)",
                             ref=len(ref), local=len(local)))
        return Verdict(Kind.DIFFERENT, Action.KEEP, _("both images are valid; the local one is at least as large"),
                       len(local) > len(ref))
    if policy == "prefer_reference":
        return Verdict(Kind.DIFFERENT, Action.REPLACE, _("both images are valid; your setting prefers the SRR's image"))
    return Verdict(Kind.DIFFERENT, Action.KEEP, _("both images are valid; your setting keeps the local image"))


def compare(filename: str, local: bytes, ref: bytes, jpeg_policy: str = "prefer_larger") -> Verdict:
    if local == ref:
        return Verdict(Kind.IDENTICAL, Action.KEEP, "identical")
    ext = "." + filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext == ".sfv":
        a = [f"{n.lower()} {c}" for n, c in sfv.parse_bytes(local).items()]
        b = [f"{n.lower()} {c}" for n, c in sfv.parse_bytes(ref).items()]
        return _compare_lists(a, b, _("checksum entries"))
    if ext in {".m3u", ".m3u8"}:
        return _compare_lists(m3u.entries(local), m3u.entries(ref), _("playlist entries"))
    if ext in JPEG_EXTS:
        return _compare_jpeg(local, ref, jpeg_policy)
    if ext in TEXT_EXTS:
        return _compare_text(local, ref)
    return Verdict(Kind.DIFFERENT, Action.REVIEW, _("binary files differ"))
