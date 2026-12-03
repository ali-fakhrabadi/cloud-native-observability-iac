# Server build and migration runbook

How to replace a Linux server with a freshly built, hardened one and move a running
service and its data across, with a check before every irreversible step and a way back at
every stage. Every step is an Ansible playbook in
[`ansible/playbooks/migration`](../ansible/playbooks/migration); the new server is built
with the tested [`linux_hardening`](../ansible/roles/linux_hardening) role.

The whole runbook is rehearsed end to end by [`scripts/migration_drill.py`](../scripts/migration_drill.py)
in a disposable lab and in CI, while a client keeps reading and writing through the load
balancer. [Measured results](#measured-in-the-lab) are at the end.

- [When to use it](#when-to-use-it)
- [What you need](#what-you-need)
- [The stages at a glance](#the-stages-at-a-glance)
- [Stage 1: inventory of the old server](#stage-1-inventory-of-the-old-server)
- [Stage 2: build the new server](#stage-2-build-the-new-server)
- [Stage 3: rehearse the data copy](#stage-3-rehearse-the-data-copy)
- [Stage 4: final sync (downtime starts)](#stage-4-final-sync-downtime-starts)
- [Stage 5: cut-over (downtime ends)](#stage-5-cut-over-downtime-ends)
- [Stage 6: verify](#stage-6-verify)
- [Rollback](#rollback)
- [After the migration](#after-the-migration)
- [Measured in the lab](#measured-in-the-lab)
- [Limits](#limits)

## When to use it

* The old server runs an end-of-life OS, was set up by hand, or nobody knows exactly how
  it was configured.
* You move to another provider, region or instance size.
* You want a server you can rebuild from code, hardened, instead of patching the old one
  in place.

The runbook covers services that keep their data in PostgreSQL databases and in
directories, behind a load balancer or reverse proxy (or a DNS name, see
[cut-over](#stage-5-cut-over-downtime-ends)). The lab moves a small API with PostgreSQL,
nginx and a files directory from Debian 12 (PostgreSQL 15) to Ubuntu 24.04
(PostgreSQL 16).

## What you need

* SSH access with a key to both servers as a user with sudo, and a second way in to the
  new server (provider console) while it is being hardened.
* The new server on the same private network as the old one, or at least reachable from
  the controller (the machine running Ansible).
* Disk space for one database dump on each server and for a copy of the data on the
  controller.
* An agreed maintenance window: clients get errors between stage 4 and stage 5.
* Ansible with the collections this repository uses (`pip install -r tools/requirements.txt`
  or `make tools`), and rsync on the controller.

An inventory with one host in each group and a description of the service:

```bash
cd ansible
cp -r inventories/migration-lab inventories/move-app01
```

```yaml
# inventories/move-app01/hosts.yml
all:
  vars:
    ansible_user: deploy
  children:
    migration_source: {hosts: {app01-old: {ansible_host: 10.0.1.10}}}
    migration_target: {hosts: {app01-new: {ansible_host: 10.0.1.20}}}
    migration_edge:   {hosts: {lb01: {ansible_host: 10.0.1.5}}}
```

```yaml
# inventories/move-app01/group_vars/all/migration.yml
migration_services: [notes-api]          # stopped for the final sync, in this order
migration_verify_services: [nginx, ssh]  # must run on the new server afterwards
migration_databases:
  - {name: notes, owner: notes}
migration_paths:
  - {path: /var/lib/notes/files, owner: notes, group: notes}
migration_health_url: http://127.0.0.1/healthz   # on the server itself
migration_build_roles: [notes_app]               # roles that install the service
migration_staging_dir: /srv/migration/staging    # on the controller
migration_artifacts_dir: /srv/migration/reports  # on the controller
```

Remove `StrictHostKeyChecking=accept-new` from the copied inventory: check each server's
host key fingerprint against the provider's console the first time you connect.

Every command below runs from `ansible/` with `-i inventories/move-app01`, shortened here to
`-i inv`.

## The stages at a glance

| Stage | Command | Changes | Clients | Way back |
|---|---|---|---|---|
| 1. Inventory | `01-capture.yml` | Nothing | Served by the old server | Nothing to undo |
| 2. Build | `02-build.yml` | The new server only | Old server | Rebuild or delete the new server |
| 3. Rehearsal copy | `03-sync.yml` | The new server only | Old server | Run it again, or rebuild |
| 4. Final sync | `03-sync.yml -e migration_phase=final` | Stops the services on the old server | **Errors (downtime)** | `rollback.yml` |
| 5. Cut-over | `04-cutover.yml` | The load balancer | New server | `rollback.yml -e migration_rollback_sync_back=true` |
| 6. Verify | `05-verify.yml` | Nothing | New server | As stage 5 |

Each playbook writes a JSON report to `migration_artifacts_dir` on the controller
(inventory, data fingerprints, comparisons, verification). Keep them with the change ticket.

## Stage 1: inventory of the old server

```bash
ansible-playbook -i inv playbooks/migration/01-capture.yml
```

Read-only. Records into `capture-<host>.json`: OS and kernel, CPUs, memory and mounts,
packages installed on purpose (`apt-mark showmanual`), enabled and running services,
listening sockets with their processes, cron jobs and timers, login accounts, the
effective SSH settings (`sshd -T`), whether a firewall is active, every database with its
size and the PostgreSQL version, and the size of each data directory. It also takes the
first **data fingerprint**: row count and checksum of every table, every sequence's
value, and a SHA-256 manifest (path, content hash, size, mode, owner) of every file in the
data directories.

**Decide before stage 2:** everything in the report that the new server must provide
(a service, a cron job, a port, an account) needs a role in `migration_build_roles` or a
deliberate decision to drop it. Anything not in code is lost on the next rebuild.

**Rollback:** nothing changed.

## Stage 2: build the new server

```bash
ansible-playbook -i inv playbooks/migration/02-build.yml
```

Applies `linux_hardening`, then each role in `migration_build_roles`, and checks the
service answers its health check (with an empty database). The hardening role:

* keys only, no root login, modern algorithms; refuses to run if the admin user has no
  authorized key, so it cannot lock you out;
* UFW denies everything incoming except SSH (rate limited, allowed before the firewall is
  switched on) and the listed ports; in the lab inventory HTTP is allowed **from the load
  balancer's address only**, read from the inventory;
* fail2ban, kernel network and memory protections, unattended security updates.

Run it a second time: it must report `changed=0` (the drill checks this). Make sure you can
still open a new SSH session before you close the current one.

**Rollback:** the new server receives no traffic. Fix the inventory or role and run again,
or delete the server and create it again. The old server is untouched.

## Stage 3: rehearse the data copy

```bash
ansible-playbook -i inv playbooks/migration/03-sync.yml
```

While the old server keeps serving:

1. `pg_dump --format=custom` of each database on the old server (a consistent snapshot,
   no locks that block writers).
2. rsync of the dumps and the data directories from the old server to the controller, then
   to the new server (`--delete`: the copy mirrors the source).
3. On the new server: stop the services, drop and recreate each database, `pg_restore`,
   give the data directories their owners, start the services, wait for the health check.

This proves the restore works on the new OS and database version before anyone depends on
it, measures how long it takes, and leaves most files in place, so the final sync only
copies what changed. Run it as often as you like; open the new server's service directly
(SSH tunnel to its port 80) and test it with real data.

**Rollback:** the old server was only read. Run it again, or rebuild the new server.

## Stage 4: final sync (downtime starts)

```bash
ansible-playbook -i inv playbooks/migration/03-sync.yml -e migration_phase=final
```

1. Prepares everything that does not need frozen data (rsync present, PostgreSQL versions,
   dump format, empty dump and staging directories).
2. Stops `migration_services` on the old server. **Clients get errors from here until
   stage 5.** Announce the window before you start.
3. Dumps and copies as in stage 3; rsync now only moves the changes since the rehearsal.
4. Restores on the new server and starts its services.
5. Fingerprints both sides and **fails unless every table, sequence and file matches**.
   The comparison is in `compare-final.json`.

If it fails, do not cut over: run `rollback.yml` and investigate with the two fingerprint
files.

**Rollback:**

```bash
ansible-playbook -i inv playbooks/migration/rollback.yml
```

Starts the services on the old server again; the load balancer still points at it.
Nothing was written anywhere in between, so no data needs to go back.

## Stage 5: cut-over (downtime ends)

```bash
ansible-playbook -i inv playbooks/migration/04-cutover.yml
```

1. Checks the new server's health; refuses to switch to an unhealthy server.
2. Rewrites the load balancer's upstream (`migration_edge_upstream_file`), keeping a backup,
   and tests the full nginx configuration; if the test fails the backup goes back and
   nothing changes.
3. Reloads nginx gracefully (requests in flight finish).
4. Checks that a request through the load balancer is answered by the new server.

**Without a load balancer:** lower the DNS record's TTL a day before, then point the record
(or the floating/elastic IP) at the new server in this step instead. Keep the old server's
services stopped until the old TTL has expired everywhere, otherwise some clients write to
the old server.

**Rollback (data written since the cut-over goes back too):**

```bash
ansible-playbook -i inv playbooks/migration/rollback.yml -e migration_rollback_sync_back=true
```

1. Stops the services on the new server (one writer at a time; clients get errors).
2. Dumps and copies the new server's data back to the old server, restores it there, and
   fails unless it matches the new server's fingerprint.
3. Starts the services on the old server and points the load balancer back at it.

Without `migration_rollback_sync_back=true` the same playbook skips step 2: faster, but
everything clients wrote since the cut-over stays only on the new server.

`pg_restore` cannot read a custom-format dump made by a newer PostgreSQL major version,
which is the normal case for a rollback (here 16 back to 15). The dump step compares both
servers' versions and then writes plain SQL instead, loaded with `psql` in a single
transaction: slower for large databases, so rehearse the rollback too.

## Stage 6: verify

```bash
ansible-playbook -i inv playbooks/migration/05-verify.yml
```

Read-only. Fails unless:

* every service in `migration_services` and `migration_verify_services` is running and
  enabled at boot on the new server, and the health check passes;
* the new server is hardened: `sshd -T` reports no passwords, no keyboard-interactive and
  no root login, UFW is active and denies incoming traffic by default, fail2ban runs;
* a request through the load balancer is answered by the new server;
* the services are stopped on the old server (two writers would split the data).

`verify-<host>.json` holds the new server's effective SSH settings and firewall rules next
to the old ones from stage 1.

## After the migration

* Keep the old server stopped, not deleted, for an agreed period (a week is common), and
  take a final snapshot or backup of it before it goes.
* Point backups and monitoring at the new server. In this repository that is a scrape
  target and a `node_exporter` port in the inventory of the
  [observability stack](../README.md#ansible-hardening-and-deployment).
* Delete the dumps in `migration_dump_dir` on both servers and the staging copy on the
  controller: they contain the full data set.
* Remove the old server from the inventory, DNS and firewall rules once it is gone.

## Measured in the lab

![Migration drill: stage timeline with the client-visible outage, integrity checks and the SSH and firewall settings before and after](images/server-migration-drill.png)

`make migration-drill` runs [`scripts/migration_drill.py`](../scripts/migration_drill.py): it
starts the lab in [`lab/migration`](../lab/migration) (its own Compose project), seeds the old
server, and runs every stage with exactly the commands above while a probe sends a health
check every 0.2 s and a write every second through the load balancer. After stage 6 it runs
the build again, rolls back with the data copied back, then migrates a second time, and
reads back every write the service acknowledged. The lab is removed afterwards.

Reference run on 2026-12-03 ([results](migration/results-20261203-1153.json)), lab VM with
10 vCPU. Old server Debian 12 with PostgreSQL 15, new server Ubuntu 24.04 with
PostgreSQL 16; 200,235 rows (a 52 MB database) and 636 files (52 MB).

| Stage | Time |
|---|---|
| 1. Inventory | 23.7 s |
| 2. Hardened build (`linux_hardening`, then PostgreSQL 16, nginx and the service) | 145.9 s |
| 3. Rehearsal copy | 46.0 s |
| 4. Final sync, including the fingerprint comparison | 42.8 s |
| 5. Cut-over | 11.3 s |
| 6. Verify | 21.6 s |
| **Whole runbook**, start of stage 1 to the end of stage 6 | **291.3 s (4 min 51 s)** |

| Measure | Result |
|---|---|
| Downtime clients saw (first failed request to the next success) | **38.8 s** (194 failed requests), stages 4 and 5 |
| Rollback after the cut-over, new data copied back (PostgreSQL 16 to 15) | **50.0 s** for the playbook; clients saw errors for 32.2 s |
| Second migration after the rollback | final sync 43.1 s, cut-over 11.1 s, verify 21.3 s; 38.0 s downtime |
| Data after the final sync and after the rollback copy-back | Identical: every table's row count and checksum, every sequence, every file's content, size, mode and owner |
| Writes the service acknowledged (HTTP 201) | **400, all present** at the end, after cut-over, rollback and a second migration |
| Client requests | 2,536, of which 545 failed, all inside the three planned windows |
| Build run a second time on the live new server | `changed=0` (42 tasks) |

**Where the downtime goes.** In the final sync the service stops 11 s into the playbook,
after everything that does not need frozen data. The data work after the stop takes about
9 s (dump 1.5 s, four rsync copies 6.4 s, restore 1.5 s), fingerprinting both sides about
5 s; the rest is Ansible's per-task round trips. The cut-over reloads nginx 7 s into its
playbook, after the health check. Per-task times are in the drill's logs
(`.cache/migration-lab/logs`, `profile_tasks`).

**What the drill found**, each fixed before the reference run:

1. **The integrity check stopped a cut-over.** In the first run the final comparison failed:
   one file in the data directory belonged to root, not to the service account, and would
   have changed owner on the new server. The cut-over never happened. (The file was an
   artefact of the lab's seeding; the limitation is listed [below](#limits).)
2. **A rollback that could not restore.** Copying the new server's data back failed:
   `pg_restore` 15 cannot read a custom-format dump made by PostgreSQL 16. The dump step
   now compares the two servers' major versions and writes plain SQL, loaded with `psql` in
   one transaction, when the receiving server is older.
3. **Preparation inside the downtime window.** Checking rsync, reading versions and creating
   directories ran after the service stopped. Moving them before the stop cut the downtime
   clients saw from 52.0 s to 38.8 s, and the rollback's from 45.8 s to 32.2 s
   ([run before the change](migration/results-20261203-1141-before-reorder.json)).

CI runs the same drill on every push with a smaller data set (50,000 rows, 200 files), and
fails on any checksum difference, a lost acknowledged write, or a build that changes
something on its second run.

## Limits

* **Data volume.** Everything passes through the controller (rsync to it, then from it),
  which keeps the servers from needing SSH access to each other. For hundreds of GB, run
  rsync directly between the servers, or move the database with streaming replication
  (`pg_basebackup` and a replica promoted at cut-over) instead of a dump; the downtime is
  then the replication catch-up, not the dump and restore.
* **Owners.** Files in a data directory all get the directory's owner on the new server
  (the controller copies as an ordinary user). Directories with mixed owners need direct
  server-to-server rsync with `--numeric-ids` or `--fake-super`.
* **Databases only PostgreSQL.** MySQL or MariaDB would need `mysqldump`/`mysql` tasks in
  `tasks/dump.yml` and `tasks/restore.yml`; the fingerprint script would need a MySQL
  query. Global objects (roles, passwords) are not in `pg_dump`: the build roles create
  them, or add `pg_dumpall --globals-only`.
* **The lab is containers, not VMs.** The servers are privileged systemd containers with
  real SSH, UFW, PostgreSQL and nginx; kernel parameters are written but not applied there
  (they are not namespaced). The servers share one host, so disk and network speeds of a
  real migration will differ; the times above are for a data set of the stated size.
