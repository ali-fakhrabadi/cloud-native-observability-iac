#!/usr/bin/env python3
"""Notes API: the sample service the migration drill moves between servers.

It keeps data in both places a typical small application does: rows in PostgreSQL and
one file per note on disk. Standard library plus psycopg2 (python3-psycopg2), so the
same file runs on Debian 12 and Ubuntu 24.04 without a virtualenv.

  GET  /healthz     200 {"status": "ok", "host": ..., "notes": <count>} or 503
  POST /notes       {"title": ..., "body": ...} -> 201 {"id": ...}
  GET  /notes/<id>  200 {"id", "title", "file": <the note's file exists>} or 404
"""

import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg2

DSN = os.environ.get("NOTES_DSN", "dbname=notes")
FILES_DIR = os.environ.get("NOTES_FILES_DIR", "/var/lib/notes/files")
PORT = int(os.environ.get("NOTES_PORT", "8080"))
HOSTNAME = socket.gethostname()
MAX_BODY = 64 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id bigserial PRIMARY KEY,
    title text NOT NULL,
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
)
"""


def connect():
    return psycopg2.connect(DSN, connect_timeout=5)


def note_path(note_id):
    return os.path.join(FILES_DIR, f"note-{note_id}.txt")


class Handler(BaseHTTPRequestHandler):
    server_version = "notes-api"

    def log_message(self, fmt, *args):  # journald gets one line per request
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            if self.path == "/healthz":
                with connect() as conn, conn.cursor() as cur:
                    cur.execute("SELECT count(*) FROM notes")
                    count = cur.fetchone()[0]
                conn.close()
                self.reply(200, {"status": "ok", "host": HOSTNAME, "notes": count})
            elif self.path.startswith("/notes/") and self.path[7:].isdigit():
                note_id = int(self.path[7:])
                with connect() as conn, conn.cursor() as cur:
                    cur.execute("SELECT id, title FROM notes WHERE id = %s", (note_id,))
                    row = cur.fetchone()
                conn.close()
                if row is None:
                    self.reply(404, {"error": "not found"})
                else:
                    self.reply(
                        200,
                        {"id": row[0], "title": row[1], "file": os.path.exists(note_path(row[0]))},
                    )
            else:
                self.reply(404, {"error": "not found"})
        except psycopg2.Error as exc:
            self.reply(503, {"status": "error", "host": HOSTNAME, "error": type(exc).__name__})

    def do_POST(self):
        if self.path != "/notes":
            self.reply(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            self.reply(400, {"error": "body required, at most 64 KiB"})
            return
        try:
            data = json.loads(self.rfile.read(length))
            title, text = str(data["title"]), str(data["body"])
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "expected JSON with title and body"})
            return
        try:
            conn = connect()
            try:
                with conn, conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO notes (title, body) VALUES (%s, %s) RETURNING id",
                        (title, text),
                    )
                    note_id = cur.fetchone()[0]
                    # The file is written inside the transaction: a note is acknowledged
                    # only once both its row and its file are durable.
                    with open(note_path(note_id), "w", encoding="utf-8") as fh:
                        fh.write(text)
                        fh.flush()
                        os.fsync(fh.fileno())
            finally:
                conn.close()
        except (psycopg2.Error, OSError) as exc:
            self.reply(503, {"status": "error", "host": HOSTNAME, "error": type(exc).__name__})
            return
        self.reply(201, {"id": note_id, "host": HOSTNAME})


def main():
    for attempt in range(30):
        try:
            with connect() as conn, conn.cursor() as cur:
                cur.execute(SCHEMA)
            conn.close()
            break
        except psycopg2.OperationalError:
            if attempt == 29:
                raise
            time.sleep(1)
    os.makedirs(FILES_DIR, exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
