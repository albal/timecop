import json
import os
import plistlib
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import timecop as tc

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.now(UTC)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def make_bundle(base, share, name, days_ago=None, mtime_days=None):
    """Create a fake Time Machine bundle. days_ago writes a snapshot history."""
    path = Path(base, share, name)
    (path / "bands").mkdir(parents=True, exist_ok=True)
    if days_ago is not None:
        snaps = [
            {"com.apple.backupd.SnapshotCompletionDate": (NOW - timedelta(days=d)).replace(tzinfo=None),
             "com.apple.backupd.SnapshotName": f"snap-{d}"}
            for d in (days_ago + 5, days_ago)
        ]
        with open(path / tc.SNAPSHOT_HISTORY, "wb") as f:
            plistlib.dump({"Snapshots": snaps}, f)
    if mtime_days is not None:
        t = time.time() - mtime_days * 86400
        os.utime(path / "bands", (t, t))
    return path


def write_config(tmp_path, servers_yaml, extra=""):
    p = tmp_path / "config.yaml"
    p.write_text(
        f"slack: {{webhook_url: http://example.invalid}}\n"
        f"state_file: {tmp_path}/state.json\n"
        f"timezone: Europe/London\n{extra}\n"
        f"servers:\n{servers_yaml}\n"
    )
    return tc.load_config(str(p))


@pytest.fixture
def share_dir(tmp_path):
    base = tmp_path / "nas"
    base.mkdir()
    return base


@pytest.fixture
def slack(monkeypatch):
    sent = []
    monkeypatch.setattr(tc, "post_slack", lambda cfg, text: sent.append(text))
    return sent


def local(base):
    return lambda server: tc.LocalFS(str(base))


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def test_example_config_loads():
    cfg = tc.load_config(str(ROOT / "config.example.yaml"))
    assert len(cfg["servers"]) == 2
    tm_laptops = cfg["servers"][0]["shares"][1]
    assert tm_laptops["max_age_days"] == 3
    assert "old-macbook" in tm_laptops["ignore"]


def test_settings_inherit_share_then_server_then_global(tmp_path):
    cfg = write_config(tmp_path, """
  - host: h
    username: u
    password: p
    max_age_days: 5
    shares: [A, {name: B, max_age_days: 2}]
""", extra="max_age_days: 9\nignore_after_days: 40")
    a, b = cfg["servers"][0]["shares"]
    assert (a["max_age_days"], b["max_age_days"]) == (5, 2)
    assert a["ignore_after_days"] == 40
    assert cfg["servers"][0]["name"] == "h"  # name defaults to host


@pytest.mark.parametrize("body, message", [
    ("servers: []", "webhook_url"),
    ("slack: {webhook_url: x}\nservers: []", "at least one"),
    ("slack: {webhook_url: x}\nservers: [{host: h, username: u, shares: [A]}]", "password"),
    ("slack: {webhook_url: x}\nservers: [{host: h, username: u, password: p}]", "no shares"),
    ("slack: {webhook_url: x}\ntimezone: Mars/Olympus\nservers: [{host: h, username: u, password: p, shares: [A]}]",
     "timezone"),
])
def test_invalid_config(tmp_path, body, message):
    p = tmp_path / "c.yaml"
    p.write_text(body)
    with pytest.raises(tc.ConfigError, match=message):
        tc.load_config(str(p))


def test_missing_config_file(tmp_path):
    with pytest.raises(tc.ConfigError, match="not found"):
        tc.load_config(str(tmp_path / "nope.yaml"))


# --------------------------------------------------------------------------- #
# Finding bundles and reading backup times
# --------------------------------------------------------------------------- #

def test_find_bundles(share_dir):
    make_bundle(share_dir, "TM", "Mac-A.sparsebundle", 1)
    make_bundle(share_dir, "TM", "Mac-B.backupbundle", 1)
    make_bundle(share_dir, "TM/alice", "Mac-C.sparsebundle", 1)        # per-user folder
    make_bundle(share_dir, "TM/#recycle", "Deleted.sparsebundle", 1)   # Synology recycle bin
    make_bundle(share_dir, "TM/a/b", "TooDeep.sparsebundle", 1)
    (share_dir / "TM" / "notes.txt").write_text("x")

    fs = tc.LocalFS(str(share_dir))
    names = sorted(n for n, _ in tc.find_bundles(fs, fs.share_root("TM"), depth=2))
    assert names == ["Mac-A", "Mac-B", "Mac-C"]


def test_last_backup_from_snapshot_history(share_dir):
    path = make_bundle(share_dir, "TM", "Mac.sparsebundle", days_ago=3)
    last, source, count = tc.last_backup(tc.LocalFS(str(share_dir)), str(path))
    assert source == "snapshot history"
    assert count == 2
    assert abs(last - (NOW - timedelta(days=3))) < timedelta(seconds=2)


def test_last_backup_falls_back_to_mtime(share_dir):
    path = make_bundle(share_dir, "TM", "Old.sparsebundle", mtime_days=12)
    last, source, _ = tc.last_backup(tc.LocalFS(str(share_dir)), str(path))
    assert source.startswith("file modification time")
    assert abs(last - (NOW - timedelta(days=12))) < timedelta(minutes=1)


def test_last_backup_unknown(share_dir):
    path = share_dir / "TM" / "Empty.sparsebundle"
    path.mkdir(parents=True)
    assert tc.last_backup(tc.LocalFS(str(share_dir)), str(path)) == (None, "unknown", None)


def test_check_all_statuses(tmp_path, share_dir):
    make_bundle(share_dir, "TM", "Fresh.sparsebundle", 1)
    make_bundle(share_dir, "TM", "Overdue.sparsebundle", 9)
    make_bundle(share_dir, "TM", "Retired.sparsebundle", 45)
    make_bundle(share_dir, "TM", "Skipped.sparsebundle", 9)
    cfg = write_config(tmp_path, """
  - {name: NAS, host: h, username: u, password: p, shares: [TM], ignore: [skipped]}
""")
    devices, errors = tc.check_all(cfg, fs_factory=local(share_dir), now=NOW)
    status = {d["device"]: ("ignored" if d["ignored"] else "overdue" if d["overdue"] else "ok") for d in devices}
    assert status == {"Fresh": "ok", "Overdue": "overdue", "Retired": "ignored"}
    assert errors == []


def test_check_all_reports_connection_and_share_errors(tmp_path, share_dir):
    (share_dir / "TM").mkdir()
    cfg = write_config(tmp_path, """
  - {name: Down, host: h1, username: u, password: p, shares: [TM]}
  - {name: Up, host: h2, username: u, password: p, shares: [TM, Missing]}
""")

    def factory(server):
        if server["name"] == "Down":
            raise ConnectionError("no route to host")
        return tc.LocalFS(str(share_dir))

    _, errors = tc.check_all(cfg, fs_factory=factory, now=NOW)
    assert [e["key"] for e in errors] == ["error:Down", "error:Up/Missing"]


# --------------------------------------------------------------------------- #
# Alerting
# --------------------------------------------------------------------------- #

def age_state(tmp_path, hours):
    """Pretend every alert in the state file was sent `hours` earlier."""
    p = tmp_path / "state.json"
    state = json.loads(p.read_text())
    for v in state.values():
        v["last_alert"] = (datetime.fromisoformat(v["last_alert"]) - timedelta(hours=hours)).isoformat()
    p.write_text(json.dumps(state))


@pytest.fixture
def one_mac(tmp_path, share_dir):
    cfg = write_config(tmp_path, "  - {name: NAS, host: h, username: u, password: p, shares: [TM]}")
    return cfg, share_dir


def test_overdue_alerts_once_then_reminds_daily(tmp_path, one_mac, slack):
    cfg, base = one_mac
    make_bundle(base, "TM", "Mac.sparsebundle", 9)

    tc.run_once(cfg, fs_factory=local(base))
    assert len(slack) == 1 and "overdue" in slack[0] and "*Mac*" in slack[0]

    tc.run_once(cfg, fs_factory=local(base))       # an hour later: quiet
    assert len(slack) == 1

    age_state(tmp_path, 25)                         # a day later: reminder
    tc.run_once(cfg, fs_factory=local(base))
    assert len(slack) == 2


def test_reminder_hours_zero_alerts_every_check(tmp_path, share_dir, slack):
    cfg = write_config(tmp_path, "  - {host: h, username: u, password: p, shares: [TM]}", extra="reminder_hours: 0")
    make_bundle(share_dir, "TM", "Mac.sparsebundle", 9)
    tc.run_once(cfg, fs_factory=local(share_dir))
    tc.run_once(cfg, fs_factory=local(share_dir))
    assert len(slack) == 2


def test_recovery_message(one_mac, slack):
    cfg, base = one_mac
    make_bundle(base, "TM", "Mac.sparsebundle", 9)
    tc.run_once(cfg, fs_factory=local(base))
    make_bundle(base, "TM", "Mac.sparsebundle", 0)
    tc.run_once(cfg, fs_factory=local(base))
    assert len(slack) == 2 and "Back to normal" in slack[1]


def test_device_past_ignore_limit_goes_quiet(one_mac, slack):
    cfg, base = one_mac
    make_bundle(base, "TM", "Mac.sparsebundle", 25)
    tc.run_once(cfg, fs_factory=local(base))
    assert len(slack) == 1

    make_bundle(base, "TM", "Mac.sparsebundle", 31)   # now treated as retired
    tc.run_once(cfg, fs_factory=local(base))
    make_bundle(base, "TM", "Mac.sparsebundle", 0)    # comes back: no false "back to normal"
    tc.run_once(cfg, fs_factory=local(base))
    assert len(slack) == 1

    make_bundle(base, "TM", "Mac.sparsebundle", 10)   # overdue again: alerts again
    tc.run_once(cfg, fs_factory=local(base))
    assert len(slack) == 2


def test_outage_keeps_device_state(tmp_path, one_mac, slack):
    cfg, base = one_mac
    make_bundle(base, "TM", "Mac.sparsebundle", 9)
    tc.run_once(cfg, fs_factory=local(base))

    def down(server):
        raise ConnectionError("timed out")

    tc.run_once(cfg, fs_factory=down)
    assert "check failed" in slack[1]
    state = json.loads((tmp_path / "state.json").read_text())
    assert "device:NAS/TM/Mac" in state             # not forgotten during the outage

    tc.run_once(cfg, fs_factory=local(base))        # back up, Mac still overdue
    assert len(slack) == 3
    assert "reachable again" in slack[2] and "overdue" not in slack[2]


def test_failed_slack_post_is_retried(tmp_path, one_mac, monkeypatch):
    cfg, base = one_mac
    make_bundle(base, "TM", "Mac.sparsebundle", 9)

    def broken(cfg, text):
        raise RuntimeError("slack down")

    monkeypatch.setattr(tc, "post_slack", broken)
    tc.run_once(cfg, fs_factory=local(base))
    assert not (tmp_path / "state.json").exists()

    sent = []
    monkeypatch.setattr(tc, "post_slack", lambda cfg, text: sent.append(text))
    tc.run_once(cfg, fs_factory=local(base))
    assert len(sent) == 1


def test_dry_run_sends_nothing(tmp_path, one_mac, slack, capsys):
    cfg, base = one_mac
    make_bundle(base, "TM", "Mac.sparsebundle", 9)
    tc.run_once(cfg, dry_run=True, fs_factory=local(base))
    assert slack == []
    assert not (tmp_path / "state.json").exists()
    assert "OVERDUE" in capsys.readouterr().out


@pytest.mark.parametrize("delta, text", [
    (timedelta(minutes=5), "5 min"),
    (timedelta(hours=3, minutes=7), "3 hr 7 min"),
    (timedelta(days=1, hours=2), "1 day 2 hr"),
    (timedelta(days=9), "9 days 0 hr"),
])
def test_fmt_age(delta, text):
    assert tc.fmt_age(delta) == text
