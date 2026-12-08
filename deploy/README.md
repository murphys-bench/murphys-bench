# Deployment units

systemd units for Murphy's Bench: the gunicorn service, the two path units behind
the in-app **Back up now** and **Update** buttons, and the timers for scheduled
backups, inbound email, and SLA checks. There is no `cron`, so scheduling uses
systemd timers.

## Install them all with one command

```bash
scripts/install_units.sh
```

`scripts/install.sh` already runs this, so a normal install needs nothing here.
Run it by hand after moving the install, renaming the app user, or pulling a
release that changes a unit file. Add `--with-disk-check` to also install disk
space alerting (needs notifications configured first, or it just fails loudly).

**The files in this directory are templates, not installable units.** They carry
`__APP__`, `__RUN_USER__` and `__RUN_GROUP__` placeholders that `install_units.sh`
substitutes for this install's real values. Do not `sudo cp` them into
`/etc/systemd/system` — systemd will happily load a unit with an unsubstituted
placeholder and it will fail only when it eventually fires.

> These units used to hardcode `/opt/murphys-bench` and `User=scs-tech`, and this
> file used to tell you to copy them in as-is. On any install that wasn't the
> author's own server that produced units that could never run: the in-app Back
> up now and Update buttons queued work nothing picked up, and scheduled backups
> never fired — silently, in every case. Fixed July 2026; `scripts/verify_install.sh`
> now gates releases on these features actually working on a clean box.

The sections below explain what each unit does and how to check it is working.

## Backups — scheduler tick

Backups are configured entirely in the app (Settings → Maintenance → Backups):
an onsite NAS/network share (SMB, connected to directly over the network — no
mount, no sudo, no `/etc/fstab`, ever) and/or offsite S3, retention, and the
schedule (days + times, independent per destination). The MB VM is never a
backup destination — a run stages the archive transiently, ships it off-box, then
deletes the staged copy.

Files: `murphys-bench-backup.timer` (ticks every 5 min) and
`murphys-bench-backup.service` (runs `scripts/backup_scheduler.sh`, which fires
`scripts/mb_backup.sh` only when an in-app scheduled slot is due). This **replaced**
the old fixed nightly `backup_db.sh` timer, so the schedule is app-configurable
without editing systemd. **When upgrading an existing box, re-copy both unit files**
(the `.service` now runs the scheduler, not `backup_db.sh`).

Installed by `scripts/install_units.sh` (re-run it to upgrade). Confirm it ticks:

```bash
systemctl list-timers murphys-bench-backup.timer
```

Verify a manual run and inspect output (bypasses the schedule gate):

```bash
scripts/mb_backup.sh      # as the app user, from the install directory
tail logs/backup.log
```

## Inbound email polling (every 2 min) + SLA overdue check (every 15 min)

Files: `murphys-bench-fetch-email.{service,timer}` (runs `manage.py
fetch_inbound_email`) and `murphys-bench-sla-check.{service,timer}` (runs
`manage.py check_sla_overdue`). Both timers use `OnUnitActiveSec` so the next
run is scheduled after the previous one finishes (no overlap).

Installed by `scripts/install_units.sh`. Confirm both are scheduled:

```bash
systemctl list-timers 'murphys-bench-*'
```

Watch inbound email actually run:

```bash
journalctl -u murphys-bench-fetch-email.service -f   # live; Ctrl-C to stop
```

Note: inbound polling only does something when inbound email is enabled and
configured in Settings, and pointed at the real support mailbox (not a test one).

## Observability — failures become tickets

MB self-monitors: its own operational failures open a **System Alert ticket**
(a dedicated "System Alerts" client + the admin notification bell) via
`manage.py send_alert` / `core.system_alerts.create_system_alert`. This is used
instead of email because the box can't send system mail. App 500s also auto-open
a ticket (`core.log_handlers.SystemAlertHandler` on the `django.request` logger,
production only — wired in `settings.LOGGING`). An inbound email that still fails
after 3 attempts opens one too, with the original email attached.

Log rotation is installed for you by `scripts/install.sh` (via
`scripts/install_units.sh`), rendered for this install's real path and user.
**Do not `sudo cp` it out of `deploy/`** — that file is a template, and a copied
one silently rotates nothing, which is how every box but the author's ended up
with an unbounded gunicorn log.

The OnFailure→ticket handler is **installed for you** by `scripts/install.sh`
(via `scripts/install_units.sh`): the alert unit is rendered from its template and
the `.service.d/onfailure.conf` drop-ins are written for the backup, inbound-email
and SLA jobs. Nothing to paste. This README used to carry those commands as a
manual step, which meant that on every box but the author's, MB's self-monitoring
— the feature whose whole purpose is to make silent failures visible — was itself
silently absent.

Only the disk-space check is optional, because it needs notifications configured
first or it just fails loudly:

```bash
scripts/install_units.sh --with-disk-check
```

### Backup dead-man's-switch (healthchecks.io)

The backup's *liveness* (catching a job that never runs) is covered by an external
heartbeat. Create a free check at healthchecks.io and add its ping URL to `.env`:

```ini
HEALTHCHECKS_URL=https://hc-ping.com/<your-check-uuid>
```

`scripts/mb_backup.sh` pings it on success and `<url>/fail` on failure; a missed
ping makes healthchecks.io email you. Leave `HEALTHCHECKS_URL` unset to disable.

## Releases & updates (tagged, with auto-rollback)

Deploys go through **release tags** so you always know what version is running and
what you're moving to.

**Cut a release** (on the dev machine, after CI is green on `main`):

```bash
scripts/release.sh v0.1.0     # semver vMAJOR.MINOR.PATCH; pushes an annotated tag
```

`release.sh` refuses unless you're on a clean `main` that's in sync with
`origin/main` (so the tag points at a commit GitHub Actions actually validated).

**Deploy on a server** (from the install directory, as the app user — `update.sh`
works out where it is installed from its own location, so no path is baked in):

```bash
scripts/update.sh             # deploy the LATEST release tag (the normal path)
scripts/update.sh v0.1.0      # pin a specific tag
scripts/update.sh main        # deploy latest on a branch (staging/testing only)
```

`update.sh` backs up first, then pip-installs, migrates, runs
collectstatic, restarts, and health-checks. **If any step after the backup fails,
it AUTOMATICALLY rolls back** — code (`git checkout` the previous commit) *and*
database (`restore.sh` of the pre-update snapshot) — and re-verifies health. So a
bad release self-heals to the last good state instead of leaving the box broken.

- `scripts/update.sh --no-rollback <ref>` leaves a failed update in place (for
  debugging a bad release) and prints the exact manual recovery command.
- If the rollback itself can't complete (worst case), it stops and prints a
  "MANUAL RECOVERY NEEDED" block naming the pre-update backup tarball.

> Rolling back restores `protected/` + `media/` from the pre-update snapshot too,
> so any file written during the brief mid-deploy failure window is discarded —
> that's the intended "revert to last stable." A restore keeps no copy of what it
> replaces. If one is interrupted (power cut, killed), Murphy's Bench will not start
> until the same restore is run again; `logs/restore-in-progress` says the command.

## In-app updates (Settings → Maintenance → Software updates)

Lets an admin trigger `update.sh` from the web UI instead of SSHing in. A web
request can't restart its own gunicorn, so the page drops a trigger file that a
systemd **path unit** watches; the path unit launches a **one-shot service**
(running as the app user, outside gunicorn's cgroup) that runs `update.sh` and
records status for the page to poll. The app itself gains no privilege — it only
writes a file. The one-shot reuses the NOPASSWD rule `scripts/install.sh` writes
to `/etc/sudoers.d/murphys-bench`, which covers `restart`, **`stop`, `start`**,
`status` and `is-active` of this one service.

`stop` and `start` are not optional: when an update fails, rollback runs
`restore.sh`, which stops the service, restores the database and starts it again.
A rule covering only `restart` lets an update finish but leaves a FAILED update
unable to undo itself, stranding old code on an already-migrated database.

Files: `murphys-bench-update.path` (watches `logs/update-trigger`),
`murphys-bench-update.service` (runs `scripts/run_update.sh`).

Installed by `scripts/install_units.sh`. Confirm it is armed:

```bash
systemctl status murphys-bench-update.path   # should be active (waiting)
```

Without these units installed the "Update to latest" button writes the trigger
file but nothing acts on it (the run never starts). The button is admin-only;
SCS still updates **staging-first** — this is mainly a convenience for
single-instance adopters.

## In-app "Run backup now" (Settings → Maintenance → Backups)

The Backups card's **destination config** and **status panel** work with no extra
units — Django renders `backup-config.env` (+ `.rclone.conf` for S3/offsite and
SMB/onsite) that
`scripts/mb_backup.sh` reads, and the panel reads `logs/backup-status.json` the
script writes on each run (nightly timer included).

The **"Run backup now"** button runs out-of-band, same pattern as the update
button: the app drops `logs/backup-trigger`, a `.path` unit sees it and launches a
one-shot that runs `scripts/run_backup.sh` (marks "running", runs `mb_backup.sh`,
clears the trigger). No sudo — it only touches the app dir + the configured
destination.

Files: `murphys-bench-backup-now.path` (watches `logs/backup-trigger`),
`murphys-bench-backup-now.service` (runs `scripts/run_backup.sh`). These are
**distinct** from the nightly `murphys-bench-backup.timer`/`.service` — leave
those in place.

Installed by `scripts/install_units.sh`. Confirm it is armed:

```bash
systemctl status murphys-bench-backup-now.path   # should be active (waiting)
```

Without these units the "Run backup now" button writes the trigger file but
nothing acts on it. Destination config, the status panel, and the nightly timer
all work regardless.
