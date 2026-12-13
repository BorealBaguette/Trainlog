"""Load the old text logs into app_logs so /admin/logs has history.

    python -m scripts.import_old_logs <logs folder> <day of bmc.log's last line, YYYY-MM-DD>

Only records older than the oldest one already in app_logs are inserted, so running
it again adds nothing. bmc.log was written with times only: its days are counted
back from the given last day, one per midnight rollover, so a silent stretch of more
than a day shifts everything before it later than it really was, up to the next
cancellation flagged as its paid period ended: that line carries its own date.
"""

import glob
import os
import re
import sys
from datetime import date, datetime, time, timedelta

from sqlalchemy import text

from src.pg import pg_session

OPERATOR_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) - From: (.*?) - (.*)$")
TRANSLATION_LINE = re.compile(r'^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] User: ([^,]*), Key: ([^,]*), (.*)$')
OLD_NEW = re.compile(r"^Old: (.*), New: (.*)$")
PAID_THROUGH = re.compile(r"paid through (\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)")
# Discord lookups and webhook posts: routine, not history (src/discord_bot.py logs them apart now).
NOT_HISTORY = re.compile(r"^(Discord (member|user) lookup|Discord webhook message|Discord API error while (looking up|posting|deleting)|No trips webhook)")
BMC_LINE = re.compile(r"^(\d\d:\d\d:\d\d) (\w+) \[([^\]]+)\] \[[^\]]+\] - (.*)$")


def record(ts, level, logger, message, username=None, exc=None):
    return {"ts": ts, "level": level, "logger": logger, "message": message, "username": username, "exc": exc}


def operator_records(path, level):
    records = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            m = OPERATOR_LINE.match(line)
            if m:
                ts, user, message = m.groups()
                records.append(record(datetime.fromisoformat(ts), level, "operators", message, user))
            elif records:
                records[-1]["message"] += "\n" + line
    return records


def translation_records(folder):
    records = []
    for path in sorted(glob.glob(os.path.join(folder, "translations", "*.log"))):
        langid = os.path.basename(path)[:-4]
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = TRANSLATION_LINE.match(line.rstrip("\n"))
                if not m:
                    continue
                ts, user, key, change = m.groups()
                old_new = OLD_NEW.match(change)
                if old_new:
                    change = '"{}" -> "{}"'.format(*old_new.groups())
                records.append(record(datetime.fromisoformat(ts), "INFO", "translations", f"{langid} {key}: {change}", user))
    return records


def bmc_records(path, last_day):
    entries = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            m = BMC_LINE.match(line)
            if m:
                clock, level, logger, message = m.groups()
                entries.append([time.fromisoformat(clock), level, logger, message, []])
            elif entries:
                entries[-1][4].append(line)

    records, day, later = [], last_day, None
    for clock, level, logger, message, extra in reversed(entries):
        if later is not None and clock > later:
            day -= timedelta(days=1)
        later = clock
        paid = PAID_THROUGH.search(message)
        if paid and abs(_seconds(time.fromisoformat(paid.group(2))) - _seconds(clock)) < 300:
            day = date.fromisoformat(paid.group(1))
        if not NOT_HISTORY.match(message):
            records.append(record(datetime.combine(day, clock), level, logger, message, exc="\n".join(extra) or None))
    return records


def _seconds(t):
    return t.hour * 3600 + t.minute * 60 + t.second


def main(folder, last_day):
    records = (
        operator_records(os.path.join(folder, "operator_logo_log.txt"), "INFO")
        + operator_records(os.path.join(folder, "operator_logo_save_errors.txt"), "WARNING")
        + translation_records(folder)
        + bmc_records(os.path.join(folder, "bmc.log"), date.fromisoformat(last_day))
    )
    with pg_session() as pg:
        oldest = pg.execute(text("SELECT min(ts) AT TIME ZONE 'UTC' FROM app_logs")).scalar()
        records = [r for r in records if oldest is None or r["ts"] < oldest]
        records.sort(key=lambda r: r["ts"])
        if records:
            pg.execute(
                text(
                    "INSERT INTO app_logs (ts, level, logger, message, username, exc) "
                    "VALUES (CAST(:ts AS timestamp) AT TIME ZONE 'UTC', :level, :logger, :message, :username, :exc)"
                ),
                records,
            )
    print(f"{len(records)} records imported")


if __name__ == "__main__":
    main(*sys.argv[1:])
