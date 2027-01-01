"""
ArduPilot text dataflash logs (.log): the "FMT, 128, 89, FMT, ..." comma-separated form
Mission Planner and mavlogdump write. pymavlink's DFReader_text reads it into the same
messages DFReader_binary gives, with values already scaled, so everything after opening
the reader is ArduPilotBinParser's mapping.
"""

from flightmd_core.services.ardupilot_parser import INDEX_SHARE, ArduPilotBinParser


class ArduPilotTextParser(ArduPilotBinParser):
    """Same interface as ULogParser: .parse(path) -> (topics, params, metadata).

    @relation(LLR-PRS-049, scope=class)"""

    def _open_reader(self, path):
        from flightmd_core.services import dataflash_reader

        report = self._progress
        if report is None:
            return dataflash_reader.TextReader(path)
        return dataflash_reader.TextReader(path, progress_callback=lambda pct: report(INDEX_SHARE * pct / 100))
