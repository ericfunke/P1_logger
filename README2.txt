P1 logger for Raspberry Pi + Sense HAT
====================================

NEW: half-rate and quarter-rate measurement files
-----------------------------------------------
Run the updated script with the SAME command as before. For --output ~/p1.csv:

    p1.csv          original full-rate, lossless telegram CSV (unchanged format)
    p1_half.csv     averages of samples (1,2), (3,4), (5,6), ...
    p1_quarter.csv  averages of the first two half-rate rows, then the next two

For samples 2, 4, 10, 20, the half-rate values are 3 and 15, and the
quarter-rate value is 9. Pairing is non-overlapping, never a moving average.
All three files are buffered in RAM and written on the SAME 30-second cycle,
plus a final write on normal exit. Pairing continues across write boundaries.
They are created when their first completed batch is written, not on startup.
No extra dependencies are required. Existing p1.csv files remain compatible.

The two new CSVs have separate Excel-friendly measurement columns. Headers
use OBIS code, group number and unit, e.g. '1-0:1.7.0.g1 [kW]'. Numeric
quantities with units (kW, kWh, V, A, m3, etc.) are averaged with decimal
arithmetic without rounding intermediate half-rate values. Thus a quarter-rate
quantity is exactly the mean of four original quantities. Cumulative readings
are averaged too; the result is a mean register reading, not interval usage.

Identifiers, version/tariff/status codes, unitless fields and meter timestamps
keep the LATEST value in their group. They are not treated as quantities just
because they contain digits. Event histories remain whole text fields. The
header is preserved as meter_header; an unrecognized record remains a text
column. Checksums are not included in summaries: averaged rows are derived
data, not actual meter telegrams. The original raw file preserves everything.

Each summary row includes:
    received_at_utc        midpoint of the first/last Pi receive times in UTC
    first_received_at_utc  first contributing receive time
    last_received_at_utc   last contributing receive time
    sample_count           always 2 in half-rate and 4 in quarter-rate files

A measurement absent in ANY contributing sample is blank, never zero and
never averaged over fewer samples. Changed units create separate columns;
units are never mixed. If a new field first appears later, the CSV header is
expanded during the next batch write using an adjacent temporary file and
atomic replacement. Old rows are streamed, not loaded into memory, and gain
blank cells for the new field. This rare header expansion rewrites that summary
file; routine writes only append. Allow space for the temporary copy and close
the summary files in Excel while the logger is running (Excel can lock files).

Only healthy telegrams enter averages. A bad/incomplete telegram, serial read
failure, or no-data timeout resets unfinished groups, so averages do not bridge
known interruptions. Pairing starts afresh after a restart. Odd leftovers at
stop/interruption remain in the original file; they do not produce incomplete
summary groups. For an uninterrupted run of N healthy samples, expect floor(N/2)
half-rate rows and floor(N/4) quarter-rate rows, excluding headers.

The full file still grows at the original rate. With both new files, total
storage INCREASES; use the smaller summaries when working in Excel. The script
does not convert old captured data or delete old files. Archive them as needed
while the logger is stopped. The three files are saved independently: disk
failure/power loss can leave them at different endpoints; timestamps show the
covered ranges. A failed write stops capture and leaves the LED red.

Install on Raspberry Pi OS:

    sudo apt update
    sudo apt install python3-serial python3-sense-hat

Copy p1_logger.py onto the Pi. Find your USB cable:

    ls -l /dev/serial/by-id/

Use the full /dev/serial/by-id/... device name if available: it is more
stable than /dev/ttyUSB0 when several USB devices are connected.

Start (replace the serial port if necessary):

    python3 p1_logger.py --port /dev/ttyUSB0 --output ~/p1.csv

If opening the serial port reports permission denied:

    sudo usermod -aG dialout "$USER"

Then log out and log back in (or reboot) before running the script again.
Run only one logger against a given serial port/output file at a time.

Operation
---------
* The script starts capture immediately. No button press is needed to start.
* Top-left LED (logical x=0, y=0):
  - Off: starting/waiting for the first telegram, or stopped normally.
  - Green: healthy telegrams are arriving.
  - Red: bad/missing checksum, serial problem, no healthy telegram for
    20 seconds, or a fatal error such as a failed CSV write.
* A subsequent healthy telegram clears a recoverable error to green.
* A disconnected cable is retried every 5 seconds. Use a stable device path
  to support reconnecting a cable whose ttyUSB number changes.
* Press the CENTRE joystick button to save buffered data, turn the LED off,
  and exit. Ctrl+C and SIGTERM also save and exit normally.
* A fatal error exits with code 1 and leaves the LED red if the HAT is working.
  Fix the reported error and restart. A disk write failure cannot guarantee
  saving the remaining data. Failed batches are not blindly retried because
  a partially written batch could otherwise be duplicated.
* Only the status pixel is changed; other LEDs are left alone.
* Default orientation is the Sense HAT's native orientation (HDMI port down).
  Add --rotation 90, 180, or 270 if the Pi is mounted differently.

All received readings are retained in RAM, then appended in a batch every
30 seconds, followed by flush + fsync. For the ORIGINAL file this is batching:
if the meter sends 30 telegrams in that interval, all 30 are saved. The file
may not appear until the first batch is saved. A normal stop also saves the
final partial batch, including an unfinished telegram marked incomplete.

Change the interval with, for example:

    python3 p1_logger.py --flush-seconds 60 --output ~/p1.csv

An unexpected power loss or forced kill can lose the current unsaved batch
(roughly the last 30 seconds by default). Batching reduces write frequency;
it does not reduce the total data volume or other Raspberry Pi OS writes.
The files grow indefinitely; move/archive them periodically while stopped.

CSV format
----------
Original full-rate file: one row per complete telegram, with three columns:

    received_at_utc,status,telegram

received_at_utc is the Pi's UTC time when the completed telegram is handled;
keep its clock synchronized. The meter's own timestamp is inside the telegram.
For an incomplete telegram, it is the time the fragment was saved to the buffer.

telegram contains the FULL P1 telegram, including header, OBIS codes, values,
units, any gas/other companion-meter readings the meter supplies, checksum,
and original line endings. It is deliberately not limited to a guessed list
of measurements. There are no separate numeric measurement columns.
CSV supports quoted multiline fields; open it with a proper CSV reader or
spreadsheet import, not a line-by-line split. The file is UTF-8, comma delimited.

status is one of:
  ok              checksum verified
  bad_crc         checksum mismatch; preserved for diagnosis
  missing_crc     checksum absent in modern-meter mode
  malformed_crc   checksum is not four hexadecimal characters
  not_provided    checksum absent, accepted in --legacy mode
  incomplete      interrupted/truncated telegram
  oversize        frame exceeded the 64 KiB defensive limit

Starting in the middle of a telegram ignores that fragment until the next
'/' header. Noise outside a telegram is ignored. Corrupt framed telegrams
are saved rather than silently dropped, but must not be treated as valid
measurements. Oversize/noise protection can discard bytes on an invalid stream.
Every captured byte in a stored telegram is mapped reversibly with Latin-1
before writing UTF-8 CSV; ordinary DSMR telegrams are ASCII.

Read back in Python (no extra libraries required):

    import csv
    with open("p1.csv", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if row["status"] in ("ok", "not_provided"):
                print(row["received_at_utc"], row["telegram"])

Meter compatibility
-------------------
Default: DSMR 4/5 style 115200 baud, 8 data bits, no parity, 1 stop bit,
with checksum verification. This is the expected setting for a modern
Dutch meter. For an older meter that uses 9600 baud / 7E1:

    python3 p1_logger.py --legacy --port /dev/ttyUSB0 --output ~/p1.csv

Use a genuine P1 USB reader cable appropriate for your meter. P1's request
signal must be asserted: many cables wire this internally; the script also
sets USB serial RTS high for cables that use it. Cable wiring/inversion is
hardware-specific. Persistent missing data warrants checking the meter/cable
instructions and serial settings. Increase --no-data-seconds if your meter's
normal interval is longer than 20 seconds.

References
----------
DSMR P1 standard:
https://www.netbeheernederland.nl/sites/default/files/2024-02/dsmr_5.0.2_p1_companion_standard.pdf
Sense HAT API:
https://sense-hat.readthedocs.io/en/latest/api/
pySerial API:
https://pyserial.readthedocs.io/en/latest/pyserial_api.html

Validation
----------
Software checks cover checksum calculation, fragmented/concatenated telegrams,
malformed and incomplete frames, lossless multiline CSV round trips, append
behavior, timed batching, shutdown, and simulated serial failure/recovery.
Additional checks cover non-overlapping pairwise means, quarter-rate means,
metadata handling, missing fields, invalid samples, pairing across flushes,
summary header expansion/restart, and summary write failures.
Physical Raspberry Pi, meter, USB cable, and Sense HAT have not been tested.
