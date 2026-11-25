#!/usr/bin/env python3
"""Import terminal receipts from the retired mock Control DB while both services are stopped.

Keep its original SQLite archive for its sessions and ignored events. The new
Control can answer historical task queries and reject webhook redeliveries.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


COLUMNS = (
    "note_id project_id project_path noteable_type noteable_iid discussion_id author_id "
    "author_username note_type body state attempts mode session_key workspace_key reply_body "
    "reply_note_id last_error delivery_uuid created_at updated_at started_at finished_at"
).split()
PROVENANCE = '{"history_source":"retired-mock"}'


def import_history(source, destination, *, apply=False):
    source, destination = Path(source).resolve(strict=True), Path(destination).resolve(strict=True)
    if source.samefile(destination):
        raise ValueError("distinct existing source and destination databases required")
    columns = ", ".join(COLUMNS)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as old:
        old.row_factory = sqlite3.Row
        old.execute("BEGIN")
        if old.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
            raise ValueError("historical database integrity check failed")
        if {row["name"] for row in old.execute("PRAGMA table_info(tasks)")} != set(COLUMNS):
            raise ValueError("unexpected historical task schema")
        rows = old.execute(f"SELECT {columns} FROM tasks ORDER BY note_id").fetchall()
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(destination.as_uri() + "?mode=" + mode, uri=True)) as new:
        new.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        count = present = 0
        for row in rows:
            if (row["mode"], row["state"]) not in (("live", "replied"), ("dry_run", "simulated")):
                raise ValueError("unresolved historical task; no records imported")
            if (type(row["note_id"]) is not int or row["note_id"] <= 0
                    or (row["state"] == "replied" and
                        (type(row["reply_note_id"]) is not int or row["reply_note_id"] <= 0))
                    or (row["state"] == "simulated" and row["reply_note_id"] is not None)):
                raise ValueError("historical delivery receipt is inconsistent")
            read = f"SELECT {columns}, result_json FROM tasks WHERE note_id=?"
            values = (*row, PROVENANCE)
            existing = new.execute(read, (row["note_id"],)).fetchone()
            if existing is not None:
                if existing != values:
                    raise ValueError(f"conflicting note {row['note_id']}; no records imported")
                present += 1
                continue
            if apply:
                placeholders = ",".join("?" for _ in values)
                new.execute(f"INSERT INTO tasks ({columns}, result_json) VALUES ({placeholders})", values)
                if new.execute(read, (row["note_id"],)).fetchone() != values:
                    raise ValueError("imported task readback failed")
            count += 1
        if apply:
            new.commit()
    return {"historical": len(rows), "already_imported": present,
            "imported" if apply else "would_import": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(import_history(args.source, args.destination, apply=args.apply), sort_keys=True))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Import refused: {exc}\n")


if __name__ == "__main__":
    main()
