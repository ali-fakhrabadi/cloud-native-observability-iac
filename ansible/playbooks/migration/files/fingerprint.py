#!/usr/bin/env python3
"""Data fingerprint of a server, printed as JSON, to prove a migration copied everything.

For every PostgreSQL database: each table's row count and an MD5 of all its rows (sorted
byte-wise, in UTC, so the result does not depend on collation, time zone or physical row
order) and every sequence's last value. For every directory: file count, total bytes and
a SHA-256 over a manifest of each file's relative path, SHA-256, size, mode and owner.

Run as root (Ansible's script module with become). Standard library only.

  fingerprint.py --database notes --path /var/lib/notes/files
"""

import argparse
import grp
import hashlib
import json
import os
import pwd
import stat
import subprocess


def psql(database, query):
    result = subprocess.run(
        [
            "runuser", "-u", "postgres", "--",
            "psql", "-X", "-q", "-A", "-t", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-d", database,
            "-c", "SET TIME ZONE 'UTC'", "-c", "SET DateStyle = 'ISO, YMD'",
            "-c", "SET extra_float_digits = 3", "-c", query,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return [line.split("\t") for line in result.stdout.splitlines() if line]


def database_fingerprint(database):
    tables = {}
    for (table,) in psql(
        database,
        "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
        "WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1",
    ):
        rows, digest = psql(
            database,
            f"SELECT count(*), coalesce(md5(string_agg(t::text, E'\\n' "
            f'ORDER BY t::text COLLATE "C")), \'\') FROM {table} t',
        )[0]
        tables[table] = {"rows": int(rows), "md5": digest}
    sequences = {
        name: (int(value) if value else None)
        for name, value in psql(
            database,
            "SELECT format('%I.%I', schemaname, sequencename), last_value "
            "FROM pg_sequences ORDER BY 1",
        )
    }
    return {"tables": tables, "sequences": sequences}


def owner(uid, gid):
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = str(uid)
    try:
        group = grp.getgrgid(gid).gr_name
    except KeyError:
        group = str(gid)
    return f"{user}:{group}"


def path_fingerprint(root):
    manifest = hashlib.sha256()
    count = size = 0
    for directory, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(directory, name)
            info = os.lstat(full)
            if not stat.S_ISREG(info.st_mode):
                continue
            digest = hashlib.sha256()
            with open(full, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
            line = "\t".join(
                [
                    os.path.relpath(full, root),
                    digest.hexdigest(),
                    str(info.st_size),
                    oct(stat.S_IMODE(info.st_mode)),
                    owner(info.st_uid, info.st_gid),
                ]
            )
            manifest.update(line.encode() + b"\n")
            count += 1
            size += info.st_size
    return {"files": count, "bytes": size, "sha256": manifest.hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", action="append", default=[])
    parser.add_argument("--path", action="append", default=[])
    args = parser.parse_args()
    print(
        json.dumps(
            {
                "databases": {db: database_fingerprint(db) for db in args.database},
                "paths": {path: path_fingerprint(path) for path in args.path},
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
