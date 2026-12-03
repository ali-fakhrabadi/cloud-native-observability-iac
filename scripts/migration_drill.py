#!/usr/bin/env python3
"""Run the server migration runbook end to end in a disposable lab and measure it.

The lab (lab/migration/compose.yml, its own Compose project) has an old Debian 12 server
running a sample service with seeded data, an empty Ubuntu 24.04 server, a load balancer
and an Ansible controller. While a probe sends reads and writes through the load balancer,
the drill runs every stage of docs/server-migration-runbook.md with the same
ansible-playbook commands an operator types, then rolls back (copying the new server's
writes back) and migrates again. It records:

* the time of each stage and of the whole runbook,
* the rollback time,
* client-visible downtime (from the probe),
* data integrity: per-table checksums and a file manifest on both sides, and whether every
  write the service acknowledged is still there at the end,
* whether re-running the build changes anything.

Exits non-zero if any of the data checks fails, a write is lost or the second build run
changes something.

Needs Docker with Compose v2 and the tooling image (`make tools`). Usage:
  python3 scripts/migration_drill.py [--output FILE] [--rows N] [--files N] [--keep]
"""

import argparse
import datetime as dt
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LAB = REPO / ".cache" / "migration-lab"
COMPOSE = ["docker", "compose", "--file", str(REPO / "lab/migration/compose.yml")]
INVENTORY = "inventories/migration-lab"
RECAP = re.compile(
    r"^(?P<host>\S+)\s*:\s*ok=(?P<ok>\d+)\s+changed=(?P<changed>\d+)\s+unreachable=(?P<unreachable>\d+)"
    r"\s+failed=(?P<failed>\d+)"
)


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def compose(*args, check=True, capture=False):
    return subprocess.run(
        [*COMPOSE, *args], check=check, text=True,
        stdout=subprocess.PIPE if capture else None, stderr=subprocess.STDOUT if capture else None,
    )


def controller(*args, check=True, capture=False):
    return compose("exec", "-T", "controller", *args, check=check, capture=capture)


class Drill:
    def __init__(self):
        self.stages = []
        (LAB / "logs").mkdir(parents=True, exist_ok=True)

    def playbook(self, name, playbook, *extra, part):
        """Run one ansible-playbook command in the controller and time it."""
        command = ["ansible-playbook", "-i", INVENTORY, playbook, *extra]
        log(f"{name}: {' '.join(command)}")
        started = time.time()
        result = controller(*command, check=False, capture=True)
        ended = time.time()
        (LAB / "logs" / f"{len(self.stages):02d}-{name}.log").write_text(result.stdout, encoding="utf-8")
        recap = {
            m["host"]: {k: int(m[k]) for k in ("ok", "changed", "unreachable", "failed")}
            for m in map(RECAP.match, result.stdout.splitlines()) if m
        }
        stage = {
            "stage": name, "part": part, "command": " ".join(command),
            "started": started, "ended": ended, "seconds": round(ended - started, 1), "recap": recap,
        }
        self.stages.append(stage)
        if result.returncode != 0:
            print(result.stdout[-6000:])
            raise SystemExit(f"{name} failed (exit {result.returncode}); log in {LAB / 'logs'}")
        log(f"{name}: {stage['seconds']} s")
        return stage


def wait_for_ssh():
    for _ in range(60):
        if controller("ansible", "-i", INVENTORY, "all", "-m", "ansible.builtin.ping", check=False, capture=True).returncode == 0:
            return
        time.sleep(2)
    raise SystemExit("the lab servers did not accept SSH")


def outages(records, stages):
    """Contiguous runs of failed requests, each from the first failure to the next success."""
    windows, start, failed = [], None, 0
    for record in records:
        ok = record["status"] in (200, 201)
        if not ok:
            if start is None:
                start, failed = record["t"], 0
            failed += 1
        elif start is not None:
            during = [s["stage"] for s in stages if s["started"] <= record["t"] and s["ended"] >= start]
            windows.append({"from": start, "to": record["t"], "seconds": round(record["t"] - start, 1),
                            "failed_requests": failed, "during": during})
            start = None
    return windows


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", default=str(LAB / "results.json"))
    parser.add_argument("--rows", type=int, default=200_000)
    parser.add_argument("--files", type=int, default=400)
    parser.add_argument("--label", default="", help="where the drill ran, for the results file")
    parser.add_argument("--keep", action="store_true", help="leave the lab running afterwards")
    parser.add_argument("--remove-images", action="store_true", help="also remove the lab images")
    args = parser.parse_args()

    env_uid = {"OPERATOR_UID": str(os.getuid()), "OPERATOR_GID": str(os.getgid())}
    os.environ.update(env_uid)

    log("removing any previous lab")
    compose("down", "--volumes", "--remove-orphans", check=False, capture=True)
    shutil.rmtree(LAB, ignore_errors=True)
    LAB.mkdir(parents=True)

    log("building the lab images")
    compose("build", "--quiet")
    compose("run", "--rm", "--no-deps", "--entrypoint", "ssh-keygen", "controller",
            "-q", "-t", "ed25519", "-N", "", "-C", "migration-drill", "-f", "/lab/id_ed25519")
    compose("up", "--detach", "--no-build")
    wait_for_ssh()

    drill = Drill()
    drill.playbook("lab-setup", "/work/lab/migration/legacy.yml",
                   "-e", f"lab_rows={args.rows}", "-e", f"lab_files={args.files}", part="lab")

    log("starting client traffic through the load balancer")
    compose("exec", "-T", "--detach", "controller", "python3", "/work/lab/migration/probe.py", "run",
            "--url", "http://edge", "--out", "/lab/probe.jsonl", "--stop-file", "/lab/probe.stop")
    time.sleep(5)

    pb = "playbooks/migration/"
    drill.playbook("1-capture", pb + "01-capture.yml", part="runbook")
    drill.playbook("2-build", pb + "02-build.yml", part="runbook")
    drill.playbook("3-presync", pb + "03-sync.yml", part="runbook")
    drill.playbook("4-final-sync", pb + "03-sync.yml", "-e", "migration_phase=final", part="runbook")
    drill.playbook("5-cutover", pb + "04-cutover.yml", part="runbook")
    drill.playbook("6-verify", pb + "05-verify.yml", part="runbook")
    final_compare = read_json(LAB / "artifacts/compare-final.json")

    drill.playbook("build-again", pb + "02-build.yml", part="idempotence")

    log("letting clients write to the new server before rolling back")
    time.sleep(15)
    drill.playbook("rollback", pb + "rollback.yml", "-e", "migration_rollback_sync_back=true", part="rollback")
    rollback_compare = read_json(LAB / "artifacts/compare-rollback.json")
    time.sleep(10)

    drill.playbook("again-final-sync", pb + "03-sync.yml", "-e", "migration_phase=final", part="re-migration")
    drill.playbook("again-cutover", pb + "04-cutover.yml", part="re-migration")
    drill.playbook("again-verify", pb + "05-verify.yml", part="re-migration")
    time.sleep(5)

    log("stopping client traffic and reading back every acknowledged write")
    (LAB / "probe.stop").touch()
    time.sleep(3)
    check = json.loads(controller("python3", "/work/lab/migration/probe.py", "check", "--url", "http://edge",
                                  "--log", "/lab/probe.jsonl", check=False, capture=True).stdout.strip().splitlines()[-1])
    records = [json.loads(line) for line in (LAB / "probe.jsonl").read_text(encoding="utf-8").splitlines()]

    runbook = [s for s in drill.stages if s["part"] == "runbook"]
    t0 = runbook[0]["started"]
    windows = outages(records, drill.stages)
    for window in windows:
        window["from_s"], window["to_s"] = round(window.pop("from") - t0, 1), round(window.pop("to") - t0, 1)
    capture = read_json(LAB / "artifacts/capture-old-server.json")
    verify = read_json(LAB / "artifacts/verify-new-server.json")
    fingerprint = final_compare["to_fingerprint"]
    results = {
        "generated_by": "scripts/migration_drill.py",
        "date_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "where": args.label or f"Docker on {platform.system()}, {os.cpu_count()} CPUs",
        "dataset": {
            "rows": sum(t["rows"] for db in fingerprint["databases"].values() for t in db["tables"].values()),
            "files": sum(p["files"] for p in fingerprint["paths"].values()),
            "file_bytes": sum(p["bytes"] for p in fingerprint["paths"].values()),
            "database_bytes": capture["databases"],
        },
        "old_server": {"os": capture["os"], "ssh": capture["ssh"], "firewall": capture["firewall"]},
        "new_server": {"os": verify.get("os"), "ssh": verify["ssh"], "firewall": verify["firewall"][:3]},
        "runbook_seconds": round(runbook[-1]["ended"] - runbook[0]["started"], 1),
        # Offsets in seconds from the start of stage 1.
        "stages": [{**{k: s[k] for k in ("stage", "part", "command", "seconds", "recap")},
                    "start_s": round(s["started"] - t0, 1)} for s in drill.stages],
        "integrity": {
            "final_sync_match": final_compare["match"],
            "rollback_sync_back_match": rollback_compare["match"],
            "final_fingerprint": fingerprint,
            "acknowledged_writes": check["acknowledged_writes"],
            "acknowledged_writes_missing": check["missing"],
        },
        "build_rerun_changed": {h: r["changed"] for h, r in drill.stages[[s["stage"] for s in drill.stages].index("build-again")]["recap"].items()},
        "client_requests": {
            "total": len(records),
            "failed": sum(1 for r in records if r["status"] not in (200, 201)),
            "outages": windows,
        },
    }
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    log(f"results: {args.output}")
    print(json.dumps({k: results[k] for k in ("runbook_seconds", "integrity", "build_rerun_changed", "client_requests")}, indent=2)[:4000])

    if not args.keep:
        log("removing the lab")
        compose("down", "--volumes", "--remove-orphans", *(["--rmi", "all"] if args.remove_images else []), check=False)
    problems = [name for name, failed in (
        ("final sync data differs", not final_compare["match"]),
        ("rollback copy-back data differs", not rollback_compare["match"]),
        (f"{check['missing']} acknowledged writes missing", check["missing"] != 0),
        ("the second build run changed something", sum(results["build_rerun_changed"].values()) != 0),
    ) if failed]
    for problem in problems:
        log(f"FAILED: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
