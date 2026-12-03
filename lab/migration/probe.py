#!/usr/bin/env python3
"""Client traffic for the migration drill, through the load balancer.

  probe.py run --url http://edge --out /lab/probe.jsonl --stop-file /lab/probe.stop
      Every 0.2 s a health check (which server answered), every second a write
      (POST /notes). One JSON line per request until the stop file appears.
  probe.py check --url http://edge --log /lab/probe.jsonl
      Reads every write the service acknowledged (201) back through the load balancer
      and prints how many are still there, with their file, as JSON.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

TIMEOUT = 3


def request(method, url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, {"error": type(exc).__name__}


def run(args):
    seq = 0
    next_write = 0.0
    with open(args.out, "a", encoding="utf-8") as out:
        while not os.path.exists(args.stop_file):
            started = time.time()
            if started >= next_write:
                seq += 1
                status, body = request(
                    "POST", f"{args.url}/notes", {"title": f"probe {seq}", "body": f"written at {started:.3f}"}
                )
                record = {"t": started, "kind": "write", "status": status, "id": body.get("id"), "host": body.get("host")}
                next_write = started + 1.0
            else:
                status, body = request("GET", f"{args.url}/healthz")
                record = {"t": started, "kind": "read", "status": status, "host": body.get("host")}
            record["ms"] = round((time.time() - started) * 1000, 1)
            out.write(json.dumps(record) + "\n")
            out.flush()
            time.sleep(max(0.0, 0.2 - (time.time() - started)))


def check(args):
    acked = []
    with open(args.log, encoding="utf-8") as log:
        for line in log:
            record = json.loads(line)
            if record["kind"] == "write" and record["status"] == 201:
                acked.append(record["id"])
    missing = [note_id for note_id in acked if not present(args.url, note_id)]
    print(json.dumps({"acknowledged_writes": len(acked), "missing": len(missing), "missing_ids": missing[:20]}))
    return 1 if missing else 0


def present(url, note_id):
    status, body = request("GET", f"{url}/notes/{note_id}")
    return status == 200 and body.get("file") is True


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--url", required=True)
    p_run.add_argument("--out", required=True)
    p_run.add_argument("--stop-file", required=True)
    p_check = sub.add_parser("check")
    p_check.add_argument("--url", required=True)
    p_check.add_argument("--log", required=True)
    args = parser.parse_args()
    if args.command == "run":
        run(args)
        return 0
    return check(args)


if __name__ == "__main__":
    sys.exit(main())
