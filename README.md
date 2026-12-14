# timecop

Checks Time Machine backups on Synology NAS shares and posts to Slack when a Mac
has not completed a backup in more than 7 days (configurable).

## How it works

Every hour (and right away on startup) timecop connects to each server over SMB.
It does not mount anything and needs no privileged container. In each share it
looks for `*.sparsebundle` / `*.backupbundle`. The bundle name is the device name.
It then reads `com.apple.TimeMachine.SnapshotHistory.plist` from each bundle to get
the time of the last *completed* backup. Bundles without that file (older HFS+
backups) fall back to the bundle's file modification times, which is approximate.

Alerts are sent as soon as a check finds a problem:

- **Overdue**: posted when a device first goes past its limit, then repeated every
  `reminder_hours` (default 24) until it backs up again.
- **Check failed**: posted when a server is unreachable or a share can't be read.
- **Ignored**: once a device's last backup is more than `ignore_after_days` old
  (default 30), it is treated as retired and alerts stop, with no further messages.
  It is picked up again automatically if it ever backs up.
- **Back to normal**: posted when an overdue device backs up or a server comes back.

Everything found in one check goes into a single Slack message. What has already
been alerted is kept in the `/data` volume, so restarting the container does not
send the same alerts again. If a Slack post fails, it is retried at the next check.

## Setup

1. On each NAS, create a DSM user (e.g. `timecop`) with **read-only** access to the
   Time Machine share(s). SMB2 or newer must be enabled (it is by default).
2. `cp config.example.yaml config.yaml` and fill in your Slack webhook, servers and shares.
   Keep it private: `chmod 600 config.yaml`.
3. Check that it can see the backups (prints a table, sends nothing):
   ```
   docker compose run --rm timecop --dry-run
   ```
4. Check Slack:
   ```
   docker compose run --rm timecop --test-slack
   ```
5. Start it:
   ```
   docker compose up -d
   docker compose logs -f
   ```

Set `TZ` in `docker-compose.yml` (or `timezone:` in the config) to control how times
are shown in messages. Config edits are picked up at the next check without a restart.

## Options

| Flag | |
|---|---|
| `--dry-run` | print a status table, send nothing, change no state |
| `--once` | run one check (with notifications) and exit |
| `--test-slack` | send a test message |
| `-v` | debug logging |
| `-c PATH` | config path (default `/config/config.yaml`) |

Per-share settings: `max_age_days`, `ignore_after_days`, `ignore` (device names), `path` (a subfolder),
`search_depth` (default 2: share root plus one folder level, for per-user folders).
`max_age_days`, `ignore_after_days` and `ignore` can also be set per server or globally.

## Development

```
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
pytest
```

GitHub Actions:
- **Test** (`.github/workflows/test.yml`) runs on every push and pull request: ruff,
  the unit tests on Python 3.12 and 3.14, shellcheck, a Docker build with a smoke
  test, and a build of the Synology bundle.
- **Release image** (`.github/workflows/release.yml`) runs when a GitHub release is
  published. It runs the tests, then builds the image for `linux/amd64` and
  `linux/arm64` and pushes it to `ghcr.io/albal/timecop`. A release tagged `v1.2.3`
  produces the tags `1.2.3`, `1.2` and `latest` (no `latest` for pre-releases).
