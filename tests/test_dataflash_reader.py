"""
What a damaged dataflash log lost is counted and told to the user, and DFReader's own
prints stay out of stdout.
"""

import importlib.util
import struct
import threading
from pathlib import Path

import pytest

from flightmd_core.services.ardupilot_parser import ArduPilotBinParser
from flightmd_core.services.ardupilot_text_parser import ArduPilotTextParser

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "sample_logs" / "sample_clean.bin"

HEAD = b"\xA3\x95"


def fmt(type_id, name, chars, columns, body, length=None):
    length = 3 + struct.calcsize("<" + body) if length is None else length
    return HEAD + b"\x80" + struct.pack("<BB4s16s64s", type_id, length, name, chars, columns)


def small_log(gps_time=True, rows=400, imu_length=None) -> list[bytes]:
    """FMT messages, then rows of IMU and GPS as separate chunks."""
    gps = (b"QBIHLLffB", b"TimeUS,Status,GMS,GWk,Lat,Lng,Alt,HDop,NSats", "QBIHiiffB") if gps_time else \
          (b"QBLLffB", b"TimeUS,Status,Lat,Lng,Alt,HDop,NSats", "QBiiffB")
    out = [
        fmt(0x80, b"FMT", b"BBnNZ", b"Type,Length,Name,Format,Columns", "BB4s16s64s"),
        fmt(1, b"IMU", b"Qffffff", b"TimeUS,GyrX,GyrY,GyrZ,AccX,AccY,AccZ", "Qffffff", imu_length),
        fmt(3, b"GPS", *gps),
    ]
    for i in range(rows):
        t = i * 100_000
        out.append(HEAD + b"\x01" + struct.pack("<Qffffff", t, 0, 0, 0, 0, 0, -9.8))
        where = (377749000, -1224194000, 30.0, 1.1, 14)
        out.append(HEAD + b"\x03" + (struct.pack("<QBIHiiffB", t, 3, 120_000_000 + i * 100, 2426, *where)
                                     if gps_time else struct.pack("<QBiiffB", t, 3, *where)))
    return out


def parse(tmp_path, data: bytes):
    p = tmp_path / "x.bin"
    p.write_bytes(data)
    topics, _, metadata = ArduPilotBinParser().parse(str(p))
    return topics, metadata.parse_warnings


# covers: HLR-PRS-013, LLR-PRS-096
def test_a_sound_log_says_nothing(tmp_path, capfd):
    topics, warnings = parse(tmp_path, b"".join(small_log()))
    assert len(topics["sensor_accel"]) == 400
    assert warnings == []
    assert capfd.readouterr().out == ""


# covers: HLR-PRS-013, LLR-PRS-095
def test_prints_that_are_no_loss_are_only_silenced(tmp_path, capfd):
    """GPS messages without GPS time: DFReader prints "bad msg at offset" for each one while it
    looks for a clock, then reads them all. A warning about them would be a false alarm."""
    topics, warnings = parse(tmp_path, b"".join(small_log(gps_time=False)))
    assert len(topics["vehicle_gps_position"]) == 400
    assert warnings == []
    assert capfd.readouterr().out == ""


# covers: HLR-PRS-013, LLR-PRS-095, LLR-PRS-096
def test_incomplete_messages_are_counted_not_printed(tmp_path, capfd, monkeypatch):
    def broken(self, m):
        if m.get_type() == "GPS":
            raise TypeError("no")

    monkeypatch.setattr("pymavlink.DFReader.DFReaderClock_usec.message_arrived", broken)
    _, warnings = parse(tmp_path, b"".join(small_log()))
    assert warnings == ["400 messages in this log could not be read fully (400 GPS), so values from them may be "
                        "missing from this report."]
    assert capfd.readouterr().out == ""


# covers: HLR-PRS-013, LLR-PRS-096
def test_a_damaged_stretch_is_measured(tmp_path, capfd):
    chunks = small_log()
    hole = b"\x00" * 3000
    topics, warnings = parse(tmp_path, b"".join(chunks[:400]) + hole + b"".join(chunks[400:]))
    assert len(topics["sensor_accel"]) == 400
    assert warnings == ["3 KB of this log (9.6%) is damaged and could not be read, so measurements are missing "
                        "from this report."]
    assert capfd.readouterr().out == ""


# covers: LLR-PRS-096
@pytest.mark.parametrize("tail", [b"\x00" * 200, b"\x12\x34" * 100, b"\xFF" * 70_000, HEAD + b"\x01" + b"\x00" * 9],
                         ids=["zeros", "garbage", "erased flash", "cut message"])
def test_the_usual_end_of_a_log_is_not_damage(tmp_path, tail):
    _, warnings = parse(tmp_path, b"".join(small_log()) + tail)
    assert warnings == []


# covers: LLR-PRS-096, LLR-PRS-095
def test_messages_that_do_not_fit_their_own_format(tmp_path, capfd):
    """The format says 40 bytes, the fields add up to 35: nothing in them can be trusted."""
    chunks = small_log(rows=50, imu_length=40)
    padded = [c + b"\x00" * 5 if c[2] == 1 else c for c in chunks]
    _, warnings = parse(tmp_path, b"".join(padded))
    assert len(warnings) == 1 and "50 IMU" in warnings[0]
    assert capfd.readouterr().out == ""


# covers: LLR-PRS-095
def test_other_threads_keep_their_stdout(tmp_path, capfd):
    """The prints are caught at DFReader, not by swapping sys.stdout for everybody."""
    log = b"".join(small_log(gps_time=False))
    (tmp_path / "x.bin").write_bytes(log)
    done = threading.Event()

    def other():
        while not done.is_set():
            print("mine")
            done.wait(0.001)

    t = threading.Thread(target=other)
    t.start()
    workers = [threading.Thread(target=ArduPilotBinParser().parse, args=(str(tmp_path / "x.bin"),)) for _ in range(3)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    done.set()
    t.join()
    assert set(capfd.readouterr().out.split()) == {"mine"}


# covers: HLR-PRS-013, LLR-PRS-097
def test_unreadable_lines_of_a_text_log(tmp_path):
    lines = ["FMT, 128, 89, FMT, BBnNZ, Type,Length,Name,Format,Columns",
             "FMT, 129, 35, IMU, Qffffff, TimeUS,GyrX,GyrY,GyrZ,AccX,AccY,AccZ"]
    lines += [f"IMU, {i * 100000}, 0.1, 0.1, 0.1, 0.0, 0.0, -9.8" for i in range(50)]
    p = tmp_path / "x.log"

    p.write_text("\n".join(lines) + "\n")
    topics, _, metadata = ArduPilotTextParser().parse(str(p))
    assert metadata.parse_warnings == []
    rows = len(topics["sensor_accel"])

    lines[10] = "IMU, 800000, 0.1"                      # cut short
    lines[20] = "IMU, 1800000, 0.1, x#, 0.1, 0, 0, 0"   # not a number
    lines[30] = "##@@, 1, 2, 3, 4, 5, 6, 7, 8"          # no such message
    p = tmp_path / "damaged.log"
    p.write_text("\n".join(lines) + "\n")
    topics, _, metadata = ArduPilotTextParser().parse(str(p))
    assert metadata.parse_warnings == [
        "1 message in this log could not be read fully (1 IMU), so values from it may be missing from this report.",
        "2 lines of this log are damaged and could not be read, so measurements may be missing from this report.",
    ]
    assert rows - 3 <= len(topics["sensor_accel"]) <= rows


# covers: HLR-PRS-013
def test_samples_are_what_the_generator_writes(tmp_path):
    """PR-063: the .bin samples had PX4 parameters under an ArduCopter banner and no GPS time."""
    spec = importlib.util.spec_from_file_location("gen", ROOT / "scripts" / "generate_sample_logs.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    for flawed, name in [(False, "clean"), (True, "flawed")]:
        out = tmp_path / f"{name}.bin"
        gen.write_ardupilot_bin(str(out), gen.build_profile(flawed))
        assert out.read_bytes() == (SAMPLE.parent / f"sample_{name}.bin").read_bytes()


# covers: LLR-PRS-096, LLR-ANL-115
def test_bin_samples_are_sound_arducopter_logs(capfd):
    _, params, metadata = ArduPilotBinParser().parse(str(SAMPLE))
    assert metadata.parse_warnings == []
    assert metadata.log_start_utc == "2026-07-06T08:14:59Z"
    assert params["ATC_RAT_RLL_P"] == pytest.approx(0.135)
    assert not any(p.startswith(("MC_", "MPC_", "EKF2_")) for p in params)
    assert capfd.readouterr().out == ""


# covers: HLR-PRS-013, LLR-PRS-025, LLR-PRS-048
def test_messages_without_a_time_are_reported(tmp_path):
    chunks = small_log(rows=20)
    powr = fmt(5, b"POWR", b"ffH", b"Vcc,VServo,Flags", "ffH")
    rows = [HEAD + b"\x05" + struct.pack("<ffH", 5.0, 5.0, 0)] * 7
    _, warnings = parse(tmp_path, b"".join(chunks[:3] + [powr] + chunks[3:] + rows))
    assert warnings == ["7 messages in this log carried no time and were left out."]
