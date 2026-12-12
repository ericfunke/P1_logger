#!/usr/bin/env python3
"""P1 capture: full telegram CSV plus half/quarter-rate measurement CSVs.

Dependencies on Raspberry Pi OS: python3-serial, python3-sense-hat.
Run --help for options. See README.txt for installation and CSV details.
"""

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
import logging
import math
import os
from pathlib import Path
import re
import signal
import threading
import tempfile
import time


COLUMNS = ("received_at_utc", "status", "telegram")
OFF, RED, GREEN = (0, 0, 0), (80, 0, 0), (0, 80, 0)
MAX_FRAME = 65536


def crc16(data):
    """DSMR CRC-16/ARC: polynomial 0xA001, initial value zero."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def checksum_status(frame, legacy=False):
    """Keep damaged telegrams too, but label them explicitly."""
    end = frame.rfind(b"\n!")
    if not frame.startswith(b"/") or end < 0:
        return "incomplete"
    bang = end + 1
    suffix = frame[bang + 1:].rstrip(b"\r\n")
    if not suffix:
        return "not_provided" if legacy else "missing_crc"
    if not re.fullmatch(rb"[0-9A-Fa-f]{4}", suffix):
        return "malformed_crc"
    return "ok" if crc16(frame[:bang + 1]) == int(suffix, 16) else "bad_crc"


class Framer:
    """Assemble frames across arbitrary serial read boundaries."""

    def __init__(self):
        self.pending = bytearray()
        self.frame = bytearray()

    def take_partial(self):
        data = (bytes(self.frame + self.pending)
                if self.frame or self.pending.startswith(b"/") else b"")
        self.frame.clear()
        self.pending.clear()
        return data

    def feed(self, data):
        self.pending.extend(data)
        result = []
        while b"\n" in self.pending:
            split = self.pending.index(10) + 1
            line = bytes(self.pending[:split])
            del self.pending[:split]
            if line.startswith(b"/"):
                if self.frame:
                    result.append((bytes(self.frame), "incomplete"))
                self.frame = bytearray(line)
            elif self.frame:
                self.frame.extend(line)
                if line.startswith(b"!"):
                    result.append((bytes(self.frame), None))
                    self.frame.clear()
            # Ignore data before the first header (e.g. starting mid-telegram).
            if len(self.frame) > MAX_FRAME:
                result.append((bytes(self.frame), "oversize"))
                self.frame.clear()
        if len(self.frame) + len(self.pending) > MAX_FRAME:
            fragment = self.take_partial()
            if fragment:
                result.append((fragment, "oversize"))
        return result


class CsvBuffer:
    """No output-file writes until flush(); append and fsync each batch."""

    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.rows = []
        self.write_failed = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size:
            with self.path.open("r", encoding="utf-8", newline="") as handle:
                if next(csv.reader(handle), None) != list(COLUMNS):
                    raise ValueError("Existing CSV has a different header; choose a new file.")

    def add(self, frame, status, received_at=None):
        # Latin-1 maps every byte reversibly, including corrupt non-ASCII data.
        self.rows.append((received_at or datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                          status, frame.decode("latin-1")))

    def flush(self):
        if not self.rows:
            return
        try:
            with self.path.open("a", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                if handle.tell() == 0:
                    writer.writerow(COLUMNS)
                writer.writerows(self.rows)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            self.write_failed = True
            raise
        self.rows.clear()


SUMMARY_COLUMNS = ("received_at_utc", "first_received_at_utc",
                   "last_received_at_utc", "sample_count")
OBIS_LINE = re.compile(r"^(\d+-\d+:\d+\.\d+\.\d+(?:\*\d+)?)(.*)$")
NUMERIC_UNIT = re.compile(r"^([+-]?\d+(?:\.\d+)?)\*([A-Za-z0-9/%°]+)$")


def measurement_values(frame):
    """Flatten OBIS groups; average quantities with units, preserve metadata.

    No numeric guessing for unitless fields: they may be equipment IDs,
    tariff codes, version numbers, status flags or event counters.
    """
    values = {}
    occurrences = {}
    unknown = 0
    for line in frame.decode("latin-1").splitlines():
        if not line or line.startswith("!"):
            continue
        if line.startswith("/"):
            values["meter_header"] = line
            continue
        match = OBIS_LINE.fullmatch(line)
        if not match:
            unknown += 1
            values[f"unparsed_record_{unknown}"] = line
            continue
        obis, payload = match.groups()
        occurrences[obis] = occurrences.get(obis, 0) + 1
        key = obis if occurrences[obis] == 1 else f"{obis}#{occurrences[obis]}"
        groups = re.findall(r"\(([^()]*)\)", payload)
        # Event histories are records, not current measurements to average.
        if not groups or "".join(f"({group})" for group in groups) != payload or \
                obis.split(":", 1)[1].startswith("99."):
            values[f"{key}.raw"] = payload
            continue
        for index, group in enumerate(groups, 1):
            number = NUMERIC_UNIT.fullmatch(group)
            if number:
                value, unit = number.groups()
                values[f"{key}.g{index} [{unit}]"] = Decimal(value)
            else:
                values[f"{key}.g{index}"] = group
    return values


class Sample:
    def __init__(self, values, first, last=None, count=1):
        self.values = values
        self.first = first
        self.last = last or first
        self.count = count

    def paired_with(self, other):
        values = {}
        # A missing quantity is unknown, never zero or a one-sample average.
        for key in self.values.keys() & other.values.keys():
            left, right = self.values[key], other.values[key]
            if isinstance(left, Decimal) and isinstance(right, Decimal):
                values[key] = (left + right) / 2
            elif isinstance(left, str) and isinstance(right, str):
                values[key] = right
        return Sample(values, self.first, other.last, self.count + other.count)

    def row(self):
        first, last = datetime.fromisoformat(self.first), datetime.fromisoformat(self.last)
        midpoint = first + (last - first) / 2
        return dict(received_at_utc=midpoint.isoformat(timespec="milliseconds"),
                    first_received_at_utc=self.first, last_received_at_utc=self.last,
                    sample_count=self.count, **self.values)


class SummaryCsvBuffer:
    """Wide numeric CSV, with streaming header expansion only during flush."""

    def __init__(self, path):
        self.path = Path(path)
        self.rows = []
        self.write_failed = False
        self.columns = list(SUMMARY_COLUMNS)
        self.disk_columns = []
        if self.path.exists() and self.path.stat().st_size:
            with self.path.open("r", encoding="utf-8", newline="") as handle:
                self.disk_columns = next(csv.reader(handle), [])
            if self.disk_columns[:len(SUMMARY_COLUMNS)] != list(SUMMARY_COLUMNS) or \
                    len(set(self.disk_columns)) != len(self.disk_columns):
                raise ValueError(f"Incompatible summary CSV header: {self.path}")
            self.columns = list(self.disk_columns)

    def observe(self, values):
        # Register even fields missing from the other half of a pair.
        for key in values:
            if key not in self.columns:
                self.columns.append(key)

    def add(self, sample):
        self.rows.append(sample.row())

    def flush(self):
        if not self.rows:
            return
        temp_path = None
        try:
            if self.disk_columns and self.disk_columns != self.columns:
                # A newly appearing OBIS field needs a new header. Stream the
                # old rows to an adjacent temporary file (bounded RAM), then
                # replace atomically. Historical cells for new fields are blank.
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                                 dir=self.path.parent, delete=False) as out:
                    temp_path = Path(out.name)
                    writer = csv.DictWriter(out, fieldnames=self.columns)
                    writer.writeheader()
                    with self.path.open("r", encoding="utf-8", newline="") as old:
                        writer.writerows(csv.DictReader(old))
                    writer.writerows(self.rows)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temp_path, self.path)
                temp_path = None
            else:
                with self.path.open("a", encoding="utf-8", newline="") as out:
                    writer = csv.DictWriter(out, fieldnames=self.columns)
                    if out.tell() == 0:
                        writer.writeheader()
                    writer.writerows(self.rows)
                    out.flush()
                    os.fsync(out.fileno())
            self.disk_columns = list(self.columns)
            self.rows.clear()
        except Exception:
            self.write_failed = True
            raise
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


class CaptureOutputs:
    """Full raw stream plus exact non-overlapping 2- and 4-sample means."""

    def __init__(self, path):
        self.raw = CsvBuffer(path)
        self.path = self.raw.path
        self.half = SummaryCsvBuffer(self.path.with_name(self.path.stem + "_half.csv"))
        self.quarter = SummaryCsvBuffer(self.path.with_name(self.path.stem + "_quarter.csv"))
        self.buffers = (self.raw, self.half, self.quarter)
        self.pending_half = None
        self.pending_quarter = None

    @property
    def write_failed(self):
        return any(buffer.write_failed for buffer in self.buffers)

    @property
    def rows(self):
        return [row for buffer in self.buffers for row in buffer.rows]

    def reset_pairs(self):
        if self.pending_half is not None or self.pending_quarter is not None:
            logging.info("Unfinished averaging group retained only in the full-rate CSV.")
        self.pending_half = self.pending_quarter = None

    def add(self, frame, status):
        received_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self.raw.add(frame, status, received_at)
        if status not in ("ok", "not_provided"):
            self.reset_pairs()
            return
        sample = Sample(measurement_values(frame), received_at)
        for buffer in (self.half, self.quarter):
            buffer.observe(sample.values)
        if self.pending_half is None:
            self.pending_half = sample
            return
        half = self.pending_half.paired_with(sample)
        self.pending_half = None
        self.half.add(half)
        if self.pending_quarter is None:
            self.pending_quarter = half
            return
        self.quarter.add(self.pending_quarter.paired_with(half))
        self.pending_quarter = None

    def flush(self):
        error = None
        for buffer in self.buffers:
            if not buffer.write_failed:
                try:
                    buffer.flush()
                except Exception as exc:
                    error = error or exc
        if error is not None:
            raise error


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default="/dev/ttyUSB0", help="P1 USB serial device")
    parser.add_argument("--output", default="p1.csv",
                        help="raw CSV; also creates <stem>_half.csv and <stem>_quarter.csv")
    parser.add_argument("--flush-seconds", type=positive_seconds, default=30)
    parser.add_argument("--no-data-seconds", type=positive_seconds, default=20,
                        help="red LED after this long without a healthy telegram")
    parser.add_argument("--legacy", action="store_true",
                        help="older DSMR: 9600 baud, 7E1, checksum optional")
    parser.add_argument("--rotation", type=int, choices=(0, 90, 180, 270), default=0,
                        help="Sense HAT orientation; status pixel is logical (0,0)")
    return parser.parse_args()


def main():
    args = arguments()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    try:
        import serial
        from sense_hat import SenseHat
    except ImportError as exc:
        logging.error("%s. Install: sudo apt install python3-serial python3-sense-hat", exc)
        return 1

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda signum, stack: stop.set())

    sense = None
    port = None
    buffer = None
    framer = Framer()
    fatal = False
    colour = None

    def led(new_colour):
        nonlocal colour
        if sense is not None and new_colour != colour:
            sense.set_pixel(0, 0, new_colour)
            colour = new_colour

    def pressed_middle():
        return any(event.direction == "middle" and event.action == "pressed"
                   for event in sense.stick.get_events())

    def preserve_partial():
        partial = framer.take_partial()
        if partial:
            buffer.add(partial, "incomplete")

    try:
        sense = SenseHat()
        sense.set_rotation(args.rotation)
        led(OFF)
        sense.stick.get_events()  # Discard button events from before launch.
        buffer = CaptureOutputs(args.output)
        last_flush = time.monotonic()
        last_healthy = last_flush
        next_connect = 0.0
        stale = False
        logging.info("Logging to %s; press the centre joystick button to save and exit.",
                     buffer.path.resolve())
        logging.info("Averaged files: %s and %s (same %s-second write cycle).",
                     buffer.half.path, buffer.quarter.path, args.flush_seconds)

        while not stop.is_set():
            if pressed_middle():
                stop.set()
                break
            now = time.monotonic()
            if now - last_flush >= args.flush_seconds:
                buffer.flush()
                last_flush = time.monotonic()

            if port is None:
                if now < next_connect:
                    stop.wait(0.1)
                    continue
                try:
                    port = serial.Serial(
                        args.port, baudrate=9600 if args.legacy else 115200,
                        bytesize=serial.SEVENBITS if args.legacy else serial.EIGHTBITS,
                        parity=serial.PARITY_EVEN if args.legacy else serial.PARITY_NONE,
                        stopbits=serial.STOPBITS_ONE, timeout=0.1,
                        xonxoff=False, rtscts=False, dsrdtr=False, exclusive=True)
                    # Some P1 USB cables use RTS to assert the meter's request line.
                    port.rts = True
                    logging.info("Connected to %s; waiting for telegrams.", args.port)
                    last_healthy = time.monotonic()
                    stale = False
                except (serial.SerialException, OSError) as exc:
                    if port is not None:
                        port.close()
                    port = None
                    led(RED)
                    logging.error("Serial connection: %s; retrying in 5 seconds.", exc)
                    next_connect = time.monotonic() + 5
                    continue

            try:
                chunk = port.read(4096)
            except (serial.SerialException, OSError) as exc:
                preserve_partial()
                buffer.reset_pairs()
                port.close()
                port = None
                led(RED)
                logging.error("Serial read: %s; retrying in 5 seconds.", exc)
                next_connect = time.monotonic() + 5
                continue

            for frame, forced_status in framer.feed(chunk):
                status = forced_status or checksum_status(frame, args.legacy)
                buffer.add(frame, status)
                if status in ("ok", "not_provided"):
                    last_healthy = time.monotonic()
                    stale = False
                    led(GREEN)
                else:
                    led(RED)
                    logging.warning("Captured telegram marked %s.", status)
            if time.monotonic() - last_healthy >= args.no_data_seconds and not stale:
                buffer.reset_pairs()
                led(RED)
                logging.error("No healthy telegram for %s seconds; check cable/settings.",
                              args.no_data_seconds)
                stale = True
    except Exception:
        fatal = True
        logging.exception("Capture stopped because of an error.")
    finally:
        if port is not None:
            try:
                port.close()
            except Exception:
                fatal = True
                logging.exception("Could not close serial port.")
        if buffer is not None:
            preserve_partial()
            buffer.reset_pairs()
            # Do not retry a failed batch: a partial write may have reached disk.
            if not buffer.write_failed:
                try:
                    buffer.flush()
                except Exception:
                    fatal = True
                    logging.exception("Final CSV save failed; buffered data may be lost.")
        if buffer is not None and fatal and buffer.rows:
            logging.error("%s unsaved CSV rows remain in memory.", len(buffer.rows))
        try:
            led(RED if fatal else OFF)
        except Exception:
            fatal = True
            logging.exception("Could not update status LED.")
    if not fatal:
        logging.info("Stopped; buffered telegrams saved.")
    return 1 if fatal else 0


if __name__ == "__main__":
    raise SystemExit(main())
