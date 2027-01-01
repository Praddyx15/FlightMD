"""
pymavlink's dataflash readers, with what they could not read counted instead of
printed. DFReader writes "bad msg at offset ..." and struct errors to stdout, in
the middle of whatever the program prints there, and tells its caller nothing,
so a report on a damaged log looked complete.

Not every print is a loss: while it opens a file DFReader tries a GPS clock on
it, and prints "bad msg" for each GPS message that has none, all of which it
reads normally afterwards. Only what goes missing during the parse is counted.

@relation(LLR-PRS-095, LLR-PRS-096, LLR-PRS-097, scope=file)
"""

import logging
import struct
from collections import Counter

from pymavlink import DFReader

logger = logging.getLogger(__name__)

# DFReader itself ignores less than this at the end of a file: block logged
# flash is written in pages and the last one is rarely full
TAIL_BYTES = 528
# parameters are read through DFReader, not asked for by type
ALWAYS_READ = {"PARM"}


def _log(*args, **_):
    logger.debug("DFReader: %s", " ".join(str(a) for a in args))


# A module global found before the builtin, so this silences DFReader and only
# DFReader, in every thread. Redirecting sys.stdout would take the other threads'
# output with it.
DFReader.print = _log


class _Counting:
    """Counts the messages that were not read in full, by type."""

    def __init__(self, *args, **kw):
        self.incomplete: Counter = Counter()
        super().__init__(*args, **kw)
        # the clock search at the end of opening the file, see above
        self.incomplete.clear()

    def _add_msg(self, m):
        try:
            super()._add_msg(m)
        except Exception as e:
            self.incomplete[m.get_type()] += 1
            logger.debug("%s message not read fully: %s", m.get_type(), e)


class BinaryReader(_Counting, DFReader.DFReader_binary):

    def losses(self, wanted) -> list[str]:
        """What went missing, in plain words; empty for a sound log. wanted
        is the message types the caller reads. Call it after the last message."""
        lost = Counter(self.incomplete)
        wanted = set(wanted) | ALWAYS_READ
        for t, offsets in enumerate(self.offsets):
            fmt = self.formats.get(t)
            if not len(offsets) or fmt is None or fmt.name not in wanted:
                continue
            # the log describes the message as longer or shorter than its fields add up to
            if struct.calcsize(fmt.msg_struct) != fmt.len - 3:
                lost[fmt.name] = len(offsets)
        out = _messages(lost)

        skipped = self._skipped_bytes()
        if skipped:
            out.append(
                f"{_size(skipped)} of this log ({_percent(skipped / self.data_len)}) is damaged and could not "
                f"be read, so measurements are missing from this report."
            )
        return out

    def _skipped_bytes(self) -> int:
        """Bytes that belong to no message the index found."""
        known, end = 0, 0
        for t, offsets in enumerate(self.offsets):
            if len(offsets) and t in self.formats:
                known += len(offsets) * self.formats[t].len
                end = max(end, offsets[-1] + self.formats[t].len)
        # the index counts a message cut off by the end of the file in full
        known -= max(0, end - self.data_len)
        tail = max(0, self.data_len - end)
        if tail and (tail < TAIL_BYTES or self._is_padding(end)):
            return max(0, self.data_len - known - tail)
        return max(0, self.data_len - known)

    def _is_padding(self, start: int) -> bool:
        # space set aside for the log and never written
        first = self.data_map[start:start + 1]
        for ofs in range(start, self.data_len, 1 << 20):
            block = self.data_map[ofs:min(ofs + (1 << 20), self.data_len)]
            if block.count(first) != len(block):
                return False
        return True


class TextReader(_Counting, DFReader.DFReader_text):

    def __init__(self, *args, **kw):
        self._line = None
        self._bad_lines: set[int] = set()
        super().__init__(*args, **kw)

    def _parse_next(self):
        # DFReader_text calls this again from inside when a line has too few columns,
        # an unknown type or a value that isn't a number
        if self._line is not None:
            self._bad_lines.add(self._line)
        outer, self._line = self._line, self.offset
        try:
            return super()._parse_next()
        finally:
            self._line = outer

    def losses(self, wanted) -> list[str]:
        """Same as BinaryReader.losses."""
        out = _messages(self.incomplete)
        junk = {ofs for t, offsets in self.offsets.items() if t not in self.formats for ofs in offsets}
        n = len(self._bad_lines | junk)
        if n:
            out.append(f"{n} line{'s' if n > 1 else ''} of this log {'are' if n > 1 else 'is'} damaged and could "
                       f"not be read, so measurements may be missing from this report.")
        return out


def _messages(lost: Counter) -> list[str]:
    if not lost:
        return []
    n = sum(lost.values())
    kinds = ", ".join(f"{c} {t}" for t, c in lost.most_common(4))
    if len(lost) > 4:
        kinds += " and others"
    return [f"{n} message{'s' if n > 1 else ''} in this log could not be read fully ({kinds}), so values from "
            f"{'them' if n > 1 else 'it'} may be missing from this report."]


def _size(n: int) -> str:
    if n < 1000:
        return f"{n} bytes"
    return f"{n / 1e3:.0f} KB" if n < 1e6 else f"{n / 1e6:.1f} MB"


def _percent(share: float) -> str:
    return "under 0.1%" if share < 0.001 else f"{share:.1%}"
