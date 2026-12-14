#!/usr/bin/env python3
"""timecop - watch Time Machine backups on Synology (SMB) shares and alert Slack.

Connects to each configured server over SMB (no mount, no privileged container),
finds the Time Machine bundles in each share, works out when each Mac last
completed a backup, and posts to a Slack webhook when one is overdue.
"""

import argparse
import json
import logging
import os
import plistlib
import signal
import sys
import threading
import urllib.request
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import smbclient
import yaml

log = logging.getLogger("timecop")

BUNDLE_SUFFIXES = (".sparsebundle", ".backupbundle")
SNAPSHOT_HISTORY = "com.apple.TimeMachine.SnapshotHistory.plist"
# Used only when there is no snapshot history (older HFS+ style backups).
FALLBACK_FILES = (
    "com.apple.TimeMachine.Results.plist",
    "com.apple.TimeMachine.MachineID.plist",
    "bands",
)
# Synology system folders (#recycle, @eaDir) and hidden folders.
SKIP_PREFIXES = ("#", "@", ".")

DEFAULTS = {
    "check_interval_minutes": 60,
    "max_age_days": 7,
    "ignore_after_days": 30,
    "reminder_hours": 24,
    "notify_recovery": True,
    "notify_errors": True,
    "search_depth": 2,
    "state_file": "/data/state.json",
    "timezone": None,
}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

class ConfigError(Exception):
    pass


def load_config(path):
    try:
        with open(path) as f:
            raw = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}") from e

    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k not in ("slack", "servers")}}

    slack = raw.get("slack") or {}
    if not slack.get("webhook_url"):
        raise ConfigError("slack.webhook_url is required")
    cfg["slack"] = slack

    servers = raw.get("servers") or []
    if not servers:
        raise ConfigError("at least one entry under 'servers' is required")

    def setting(share, server, key):
        """Most specific wins: share, then server, then global."""
        return share.get(key, server.get(key, cfg[key]))

    cfg["servers"] = []
    for i, s in enumerate(servers):
        for key in ("host", "username", "password"):
            if not s.get(key):
                raise ConfigError(f"servers[{i}].{key} is required")
        shares = []
        for j, sh in enumerate(s.get("shares") or []):
            if isinstance(sh, str):
                sh = {"name": sh}
            if not sh.get("name"):
                raise ConfigError(f"servers[{i}].shares[{j}].name is required")
            shares.append({
                "name": sh["name"],
                "path": (sh.get("path") or "").strip("/\\"),
                "max_age_days": float(setting(sh, s, "max_age_days")),
                "ignore_after_days": float(setting(sh, s, "ignore_after_days")),
                "ignore": {d.lower() for src in (sh, s, cfg) for d in (src.get("ignore") or [])},
                "search_depth": int(setting(sh, s, "search_depth")),
            })
        if not shares:
            raise ConfigError(f"servers[{i}] has no shares")
        cfg["servers"].append({
            "name": s.get("name") or s["host"],
            "host": s["host"],
            "port": int(s.get("port", 445)),
            "username": s["username"],
            "password": str(s["password"]),
            "encrypt": bool(s.get("encrypt", False)),
            "shares": shares,
        })

    tz_name = cfg["timezone"] or os.environ.get("TZ") or "UTC"
    try:
        cfg["tz"] = ZoneInfo(tz_name)
    except Exception:
        raise ConfigError(f"unknown timezone: {tz_name}") from None
    return cfg


# --------------------------------------------------------------------------- #
# Filesystem access (SMB in production, local for tests)
# --------------------------------------------------------------------------- #

class SMBFS:
    def __init__(self, server):
        self.host = server["host"]
        smbclient.register_session(
            self.host,
            username=server["username"],
            password=server["password"],
            port=server["port"],
            encrypt=server["encrypt"],
            connection_timeout=30,
        )

    def share_root(self, share, sub=""):
        p = rf"\\{self.host}\{share}"
        return self.join(p, *sub.replace("/", "\\").split("\\")) if sub else p

    @staticmethod
    def join(*parts):
        return "\\".join(p.rstrip("\\") for p in parts if p)

    @staticmethod
    def scandir(path):
        return list(smbclient.scandir(path))

    @staticmethod
    def read_bytes(path):
        with smbclient.open_file(path, mode="rb") as f:
            return f.read()

    @staticmethod
    def mtime(path):
        return smbclient.stat(path).st_mtime


class LocalFS:
    """Same interface over a local directory; each 'share' is a subdirectory."""

    def __init__(self, base):
        self.base = base

    def share_root(self, share, sub=""):
        return os.path.join(self.base, share, sub) if sub else os.path.join(self.base, share)

    join = staticmethod(os.path.join)

    @staticmethod
    def scandir(path):
        return list(os.scandir(path))

    @staticmethod
    def read_bytes(path):
        with open(path, "rb") as f:
            return f.read()

    @staticmethod
    def mtime(path):
        return os.stat(path).st_mtime


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #

def find_bundles(fs, path, depth):
    """Return [(device_name, bundle_path)] for Time Machine bundles under path."""
    found = []
    for e in fs.scandir(path):
        if not e.is_dir():
            continue
        lower = e.name.lower()
        if lower.endswith(BUNDLE_SUFFIXES):
            found.append((e.name.rsplit(".", 1)[0], e.path))
        elif depth > 1 and not e.name.startswith(SKIP_PREFIXES):
            try:
                found.extend(find_bundles(fs, e.path, depth - 1))
            except Exception as ex:  # e.g. no permission on someone else's folder
                log.debug("skipping %s: %s", e.path, ex)
    return found


def _collect_dates(obj, out):
    if isinstance(obj, datetime):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_dates(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_dates(v, out)


def _utc(d):
    return d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)


def last_backup(fs, bundle_path):
    """Return (datetime_utc | None, source_description, snapshot_count | None)."""
    try:
        data = plistlib.loads(fs.read_bytes(fs.join(bundle_path, SNAPSHOT_HISTORY)))
        snaps = data.get("Snapshots", []) if isinstance(data, dict) else []
        dates = [s.get("com.apple.backupd.SnapshotCompletionDate") for s in snaps if isinstance(s, dict)]
        dates = [d for d in dates if isinstance(d, datetime)]
        if not dates:  # unexpected layout: take any date in the file
            _collect_dates(data, dates)
        if dates:
            return _utc(max(dates)), "snapshot history", len(snaps) or None
    except Exception as e:
        log.debug("no usable snapshot history in %s: %s", bundle_path, e)

    mtimes = []
    for name in FALLBACK_FILES:
        try:
            mtimes.append(fs.mtime(fs.join(bundle_path, name)))
        except Exception:
            pass
    if mtimes:
        return datetime.fromtimestamp(max(mtimes), UTC), "file modification time (approx.)", None
    return None, "unknown", None


def check_all(cfg, fs_factory=SMBFS, now=None):
    """Inspect every server/share. Returns (devices, errors).

    devices: list of dicts (key, server, share, device, last, source, snapshots, max_age_days, overdue)
    errors:  list of dicts (key, server, share|None, message)
    """
    now = now or datetime.now(UTC)
    devices, errors = [], []
    for server in cfg["servers"]:
        try:
            fs = fs_factory(server)
        except Exception as e:
            log.error("cannot connect to %s (%s): %s", server["name"], server["host"], e)
            errors.append({"key": f"error:{server['name']}", "server": server["name"], "share": None,
                           "message": f"cannot connect to {server['host']}: {e}"})
            continue
        for share in server["shares"]:
            label = share["name"] + (f"/{share['path']}" if share["path"] else "")
            try:
                bundles = find_bundles(fs, fs.share_root(share["name"], share["path"]), share["search_depth"])
            except Exception as e:
                log.error("cannot read %s on %s: %s", label, server["name"], e)
                errors.append({"key": f"error:{server['name']}/{label}", "server": server["name"], "share": label,
                               "message": f"cannot read share: {e}"})
                continue
            if not bundles:
                log.warning("no Time Machine bundles found in %s on %s", label, server["name"])
            for device, path in sorted(bundles):
                if device.lower() in share["ignore"]:
                    continue
                last, source, count = last_backup(fs, path)
                limit = timedelta(days=share["max_age_days"])
                cutoff = share["ignore_after_days"]
                # Not backed up for longer than ignore_after_days: treat as retired and stay quiet.
                ignored = bool(cutoff) and last is not None and now - last > timedelta(days=cutoff)
                devices.append({
                    "key": f"device:{server['name']}/{label}/{device}",
                    "server": server["name"],
                    "share": label,
                    "device": device,
                    "last": last,
                    "source": source,
                    "snapshots": count,
                    "max_age_days": share["max_age_days"],
                    "ignore_after_days": cutoff,
                    "ignored": ignored,
                    "overdue": not ignored and (last is None or now - last > limit),
                })
    return devices, errors


# --------------------------------------------------------------------------- #
# Formatting / Slack
# --------------------------------------------------------------------------- #

def fmt_age(delta):
    secs = max(int(delta.total_seconds()), 0)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return f"{days} day{'s' * (days != 1)} {hours} hr"
    if hours:
        return f"{hours} hr {rem // 60} min"
    return f"{rem // 60} min"


def fmt_time(d, tz):
    return d.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")


def fmt_limit(days):
    return f"{days:g} day{'s' * (days != 1)}"


def device_line(d, now, tz):
    where = f"`{d['server']} / {d['share']}`"
    if d["last"] is None:
        return f"• *{d['device']}* on {where}: last backup time could not be determined"
    return (f"• *{d['device']}* on {where}: last backup *{fmt_age(now - d['last'])} ago* "
            f"({fmt_time(d['last'], tz)}, limit {fmt_limit(d['max_age_days'])})")


def post_slack(slack_cfg, text):
    payload = {"text": text}
    for k in ("username", "icon_emoji", "channel"):
        if slack_cfg.get(k):
            payload[k] = slack_cfg[k]
    req = urllib.request.Request(
        slack_cfg["webhook_url"],
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        body = r.read().decode(errors="replace")
        if r.status != 200 or body.strip() != "ok":
            raise RuntimeError(f"Slack returned {r.status}: {body}")


# --------------------------------------------------------------------------- #
# Alert state machine
# --------------------------------------------------------------------------- #

def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("ignoring unreadable state file %s: %s", path, e)
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def plan_alerts(cfg, state, devices, errors, now):
    """Decide what to send. Returns (message_text | None, new_state)."""
    tz = cfg["tz"]
    reminder = timedelta(hours=float(cfg["reminder_hours"]))
    new_state = {}
    overdue_lines, error_lines, recovered_lines = [], [], []

    def due(key):
        prev = state.get(key)
        if prev is None:
            return True, now.isoformat()
        since = prev.get("since", now.isoformat())
        last_alert = datetime.fromisoformat(prev["last_alert"])
        return now - last_alert >= reminder, since

    def record(key, since, alerted, prev_alert=None):
        new_state[key] = {"since": since, "last_alert": now.isoformat() if alerted else prev_alert}

    for d in devices:
        key = d["key"]
        if d["ignored"]:
            continue  # dropped from state silently: no alert, no "back to normal"
        if d["overdue"]:
            send, since = due(key)
            if send:
                overdue_lines.append(device_line(d, now, tz))
            record(key, since, send, state.get(key, {}).get("last_alert"))
        elif key in state and cfg["notify_recovery"]:
            recovered_lines.append(
                f"• *{d['device']}* on `{d['server']} / {d['share']}` backed up "
                f"{fmt_age(now - d['last'])} ago ({fmt_time(d['last'], tz)})")

    for e in errors:
        key = e["key"]
        if not cfg["notify_errors"]:
            continue
        send, since = due(key)
        if send:
            where = e["server"] + (f" / {e['share']}" if e["share"] else "")
            error_lines.append(f"• `{where}`: {e['message']}")
        record(key, since, send, state.get(key, {}).get("last_alert"))

    # Keep state for devices we could not look at this time (their server/share errored),
    # so an outage does not reset reminders or produce false "recovered" messages.
    failed = [e["key"][len("error:"):] for e in errors]
    for key, val in state.items():
        if key in new_state or not key.startswith("device:"):
            continue
        rest = key[len("device:"):]
        if any(rest == f or rest.startswith(f + "/") for f in failed):
            new_state[key] = val
    # An error that cleared counts as recovered too.
    for key in state:
        if key.startswith("error:") and key not in new_state and cfg["notify_errors"]:
            recovered_lines.append(f"• `{key[len('error:'):]}` is reachable again")

    parts = []
    mention = cfg["slack"].get("mention")
    if overdue_lines:
        parts.append(":rotating_light: *Time Machine backup overdue*\n" + "\n".join(overdue_lines))
    if error_lines:
        parts.append(":warning: *Time Machine check failed*\n" + "\n".join(error_lines))
    if recovered_lines:
        parts.append(":white_check_mark: *Back to normal*\n" + "\n".join(recovered_lines))
    if not parts:
        return None, new_state
    text = "\n\n".join(parts)
    if mention and (overdue_lines or error_lines):
        text = f"{mention} {text}"
    return text, new_state


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #

def print_report(devices, errors, now, tz):
    rows = [("SERVER / SHARE", "DEVICE", "LAST BACKUP", "AGE", "STATUS", "SOURCE")]
    for d in devices:
        rows.append((
            f"{d['server']} / {d['share']}",
            d["device"],
            fmt_time(d["last"], tz) if d["last"] else "-",
            fmt_age(now - d["last"]) if d["last"] else "-",
            f"ignored (>{fmt_limit(d['ignore_after_days'])})" if d["ignored"]
            else "OVERDUE" if d["overdue"] else "ok",
            d["source"],
        ))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)))
    for e in errors:
        print(f"ERROR {e['server']}{' / ' + e['share'] if e['share'] else ''}: {e['message']}")
    if not devices and not errors:
        print("No Time Machine bundles found.")


def run_once(cfg, dry_run=False, fs_factory=SMBFS):
    now = datetime.now(UTC)
    try:
        devices, errors = check_all(cfg, fs_factory=fs_factory, now=now)
    finally:
        try:
            smbclient.reset_connection_cache()
        except Exception:
            pass

    for d in devices:
        log.info("%s / %s / %s: last backup %s (%s)%s", d["server"], d["share"], d["device"],
                 fmt_time(d["last"], cfg["tz"]) if d["last"] else "unknown", d["source"],
                 " IGNORED (too old)" if d["ignored"] else " OVERDUE" if d["overdue"] else "")

    if dry_run:
        print_report(devices, errors, now, cfg["tz"])
        return

    state = load_state(cfg["state_file"])
    text, new_state = plan_alerts(cfg, state, devices, errors, now)
    if text:
        try:
            post_slack(cfg["slack"], text)
            log.info("posted Slack notification")
        except Exception as e:
            # Keep the old state so the alert is retried on the next check.
            log.error("Slack notification failed, will retry next check: %s", e)
            return
    save_state(cfg["state_file"], new_state)


def main():
    p = argparse.ArgumentParser(description="Alert Slack when Time Machine backups on SMB shares get old.")
    p.add_argument("-c", "--config", default=os.environ.get("TIMECOP_CONFIG", "/config/config.yaml"))
    p.add_argument("--once", action="store_true", help="run one check and exit")
    p.add_argument("--dry-run", action="store_true", help="print status table, send nothing, change no state")
    p.add_argument("--test-slack", action="store_true", help="send a test message to Slack and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("smbprotocol").setLevel(logging.WARNING)
    logging.getLogger("spnego").setLevel(logging.WARNING)

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        log.error("%s", e)
        return 2

    if args.test_slack:
        post_slack(cfg["slack"], ":wave: timecop test message: Slack notifications are working.")
        log.info("test message sent")
        return 0

    if args.once or args.dry_run:
        run_once(cfg, dry_run=args.dry_run)
        return 0

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    log.info("timecop started: %d server(s), checking every %s min",
             len(cfg["servers"]), cfg["check_interval_minutes"])
    while not stop.is_set():
        # Re-read the config each cycle so edits apply without a restart.
        try:
            cfg = load_config(args.config)
        except ConfigError as e:
            log.error("config reload failed, keeping previous config: %s", e)
        try:
            run_once(cfg)
        except Exception:
            log.exception("check failed")
        stop.wait(float(cfg["check_interval_minutes"]) * 60)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
