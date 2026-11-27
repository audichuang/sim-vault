"""reap --report: the in-use rules (pure functions) and a read-only end-to-end run."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from test_sim_vault import SCRIPT, SimVaultCase

_loader = importlib.machinery.SourceFileLoader("sim_vault_reap_under_test", SCRIPT)
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
sv = importlib.util.module_from_spec(_spec)
_loader.exec_module(sv)

UDID = "FAKEUDID-0000-0000-0000-000000000001"
OTHER = "FAKEUDID-0000-0000-0000-000000000002"
NOW = 1_800_000_000.0


def ctx(**over):
    base = {"now": NOW, "recent": sv.REAP_RECENT, "byUdid": {}, "byName": {},
            "historyError": None, "prefixes": {"MC", "DD"},
            "archived": {"MC iPad mini"}, "processes": [], "psError": None,
            "names": {"MC iPad mini", "MC iPad mini 2"}}
    base.update(over)
    return base


def device(name="MC iPad mini", udid=UDID, state="Shutdown", **extra):
    return dict({"name": name, "udid": udid, "state": state, "isAvailable": True,
                 "runtime": "iOS-27-2"}, **extra)


def classify(dev=None, leases=(), lease_error=None, **over):
    return sv.classify(dev or device(), list(leases), lease_error, ctx(**over))


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def procs(*lines):
    return sv.host_processes("\n".join(f"  {100 + i} {line}" for i, line in enumerate(lines)))


class HostProcesses(unittest.TestCase):
    def in_use(self, *lines, name="MC iPad mini"):
        row = classify(device(name=name), processes=procs(*lines))
        return row["verdict"] == "in-use"

    def test_device_side_processes_do_not_count(self):
        self.assertFalse(self.in_use(
            f"/Library/Developer/CoreSimulator/Volumes/iOS/launchd_sim "
            f"/Users/u/Library/Developer/CoreSimulator/Devices/{UDID}/data/launchd.plist",
            f"/Users/u/Library/Developer/CoreSimulator/Devices/{UDID}/data/Containers/Bundle/"
            f"Application/X/My App.app/My App -name MC iPad mini"))

    def test_udid_on_any_host_command_line_counts(self):
        for line in (f"/usr/local/bin/idb_companion --udid {UDID}",
                     f"/bin/sh ./ui.sh {UDID.lower()}",
                     f"/Applications/Xcode 27.app/Contents/Developer/usr/bin/xcodebuild test "
                     f"-destination id={UDID}"):
            self.assertTrue(self.in_use(line), line)

    def test_name_counts_only_next_to_a_tool(self):
        for line in ("/Applications/Xcode 27.app/Contents/Developer/usr/bin/xcodebuild test "
                     "-destination platform=iOS Simulator,name=MC iPad mini test",
                     "/usr/bin/python3 -m sim_vault run MC iPad mini --lease x -- t",
                     "/usr/bin/python3 /Users/u/.local/bin/sim-vault park MC iPad mini",
                     "xcrun simctl launch MC iPad mini com.x.app"):
            self.assertTrue(self.in_use(line), line)
        self.assertFalse(self.in_use("/bin/sh ./ui.sh MC iPad mini"))
        # ps drops the quotes of `heavy -- ./ui.sh "MC iPad mini"`.
        self.assertTrue(self.in_use("/usr/bin/python3 /Users/u/.local/bin/heavy -- ./ui.sh "
                                    "MC iPad mini"))
        self.assertFalse(self.in_use("xcrun simctl boot MC iPad mini 2"))
        self.assertTrue(self.in_use("xcrun simctl boot MC iPad mini 2", name="MC iPad mini 2"))

    def test_own_pid_is_left_out(self):
        rows = sv.host_processes(f"  7 sim-vault reap {UDID}\n  8 x {UDID}", self_pid=7)
        self.assertEqual([p["pid"] for p in rows], [8])

    def test_name_boundary(self):
        both = {"MC iPad mini", "MC iPad mini 2"}
        self.assertFalse(sv.mentions_name("park MC iPad mini 2 --shutdown", "MC iPad mini", both))
        # Without a local "MC iPad mini 2" the hit counts: missing a user is the unsafe side.
        self.assertTrue(sv.mentions_name("park MC iPad mini 2", "MC iPad mini", {"MC iPad mini"}))
        self.assertTrue(sv.mentions_name("uses MC iPad mini 2 and MC iPad mini",
                                         "MC iPad mini", both))


class Verdicts(unittest.TestCase):
    def test_lease_is_in_use(self):
        row = classify(leases=[{"owner": "mc:ci", "kind": "held", "ageSeconds": None}])
        self.assertEqual(row["verdict"], "in-use")
        self.assertIn("lease: mc:ci (held)", row["reasons"])

    def test_history_threshold(self):
        self.assertEqual(classify(byName={"MC iPad mini": NOW - 29 * 60})["verdict"], "in-use")
        row = classify(byUdid={UDID: NOW - 31 * 60})
        self.assertEqual((row["verdict"], row["idleSeconds"]), ("reclaimable", 31 * 60))
        self.assertEqual(classify(byUdid={UDID: NOW - 31 * 60}, recent=3600)["verdict"],
                         "in-use")

    def test_newest_of_udid_and_name(self):
        row = classify(byUdid={UDID: NOW - 7200}, byName={"MC iPad mini": NOW - 60})
        self.assertEqual(row["idleSeconds"], 60)

    def test_boot_time_counts_while_booted(self):
        booted = device(state="Booted", lastBootedAt=iso(NOW - 600))
        row = classify(booted, byUdid={UDID: NOW - 7 * 3600})
        self.assertEqual((row["verdict"], row["idleSeconds"]), ("in-use", 600))
        self.assertFalse(row["overHardLimit"])
        # A shut-down device's last boot says nothing about use now.
        cold = device(state="Shutdown", lastBootedAt=iso(NOW - 600))
        self.assertEqual(classify(cold)["idleSeconds"], None)

    def test_hard_limit(self):
        quiet = NOW - 6 * 3600 - 1
        over = classify(device(state="Booted", lastBootedAt=iso(quiet)), byUdid={UDID: quiet})
        self.assertTrue(over["overHardLimit"])
        self.assertEqual(over["verdict"], "reclaimable")
        self.assertTrue(classify(device(state="Booted", lastBootedAt=iso(quiet)))["overHardLimit"])
        # No known use time at all: not marked.
        self.assertFalse(classify(device(state="Booted"))["overHardLimit"])
        self.assertFalse(classify(device(state="Booted"),
                                  byUdid={UDID: NOW - 5 * 3600})["overHardLimit"])
        self.assertFalse(classify(device(state="Shutdown"), byUdid={UDID: quiet})["overHardLimit"])
        leased = classify(device(state="Booted"), byUdid={UDID: quiet},
                          leases=[{"owner": "o", "kind": "session", "ageSeconds": 1}])
        self.assertFalse(leased["overHardLimit"])

    def test_hard_limit_kept_next_to_in_use(self):
        row = classify(device(state="Booted"), byUdid={UDID: NOW - 7 * 3600},
                       processes=procs(f"xcodebuild test -destination id={UDID}"))
        self.assertEqual(row["verdict"], "in-use")
        self.assertTrue(row["overHardLimit"])

    def test_unknown_prefix_is_skipped_even_when_idle(self):
        row = classify(device(name="ZZ Phone", state="Booted"))
        self.assertEqual(row["verdict"], "skip")
        self.assertFalse(row["prefixKnown"])
        self.assertIsNone(row["role"])

    def test_unreadable_signal_is_undetermined_not_reclaimable(self):
        self.assertEqual(classify(psError="ps unreadable")["verdict"], "undetermined")
        self.assertEqual(classify(lease_error="unreadable lease file(s): x")["verdict"],
                         "undetermined")
        self.assertEqual(classify(historyError="cannot read history")["verdict"],
                         "undetermined")

    def test_in_use_wins_over_unreadable_signal(self):
        row = classify(psError="ps unreadable",
                       leases=[{"owner": "o", "kind": "legacy", "ageSeconds": 1}])
        self.assertEqual(row["verdict"], "in-use")

    def test_roles(self):
        archived = {"MC iPad mini"}
        self.assertEqual(sv.reap_role("MC iPad mini", archived), "resident")
        self.assertEqual(sv.reap_role("MC iPad mini 2", archived), "extra")
        self.assertEqual(sv.reap_role("DSA tmp ipad-redesign", archived), "temp")

    def test_summary_longest_idle_ignores_unknown(self):
        rows = [dict(classify(device(state="Booted")), bytes=10),
                dict(classify(device(udid=OTHER), byUdid={OTHER: NOW - 7200}), bytes=5),
                dict(classify(device(name="ZZ x")), bytes=99)]
        s = sv.reap_summary(rows, ctx())
        self.assertEqual((s["reclaimable"], s["reclaimableBytes"], s["longestIdleSeconds"],
                          s["reclaimableNoUseTime"], s["bootedNoLease"], s["skipped"]),
                         (2, 15, 7200, 1, 1, 1))


class Helpers(unittest.TestCase):
    def test_history_newest_line_and_successful_names(self):
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"svh-{os.getpid()}.jsonl")
        with open(path, "w") as h:
            for record in ({"ts": "2026-11-28T05:49:20+0800", "name": "A x", "udid": "U", "rc": 0},
                           {"ts": "2026-11-28T06:05:39+0800", "name": "A x", "udid": None, "rc": 8},
                           {"ts": "2026-11-27T06:05:39+0800", "name": "A x", "udid": "U", "rc": 0},
                           {"ts": "2026-11-27T06:05:39+0800", "name": "B typo", "rc": 2}):
                h.write(json.dumps(record) + "\n")
            h.write('{"ts": "2026-11-28T07:00:00+0800", "name": "A')   # cut short
        try:
            by_udid, by_name, ok_names, error = sv.history_last_use(path)
        finally:
            os.remove(path)
        self.assertIsNone(error)
        self.assertEqual(by_udid["U"], sv.parse_ts("2026-11-28T05:49:20+0800"))
        self.assertEqual(by_name["A x"], sv.parse_ts("2026-11-28T06:05:39+0800"))
        self.assertEqual(ok_names, {"A x"})
        self.assertEqual(sv.parse_ts("2026-11-27T21:49:20Z"),
                         sv.parse_ts("2026-11-28T05:49:20+0800"))

    def test_du_total_used_despite_nonzero_exit(self):
        done = subprocess.CompletedProcess([], 1, stdout="12\t/x\n", stderr="du: denied\n")
        with mock.patch.object(sv.subprocess, "run", return_value=done):
            self.assertEqual(sv.dir_bytes("/x"), 12 * 1024)

    def test_whole_report_is_bounded(self):
        def slow(*_a, **_k):
            time.sleep(5)
        with mock.patch.object(sv, "REAP_TIMEOUT", 1), \
                mock.patch.object(sv, "history_last_use", slow):
            started = time.monotonic()
            with self.assertRaises(sv.Fail) as caught:
                sv.reap_run()
        self.assertEqual(caught.exception.kind, "timeout")
        self.assertLess(time.monotonic() - started, 4)

    def test_loki_config_that_blocks_is_inside_the_time_limit(self):
        fifo = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"svf-{os.getpid()}")
        os.mkfifo(fifo)   # no writer: open() blocks
        result = {"mode": "report", "devices": [], "summary": {"devices": 0}}
        lines = []
        try:
            with mock.patch.object(sv, "REAP_TIMEOUT", 1), \
                    mock.patch.object(sv, "LOKI_TIMEOUT", 0.5), \
                    mock.patch.object(sv, "LOKI_CONF", fifo), \
                    mock.patch.object(sv, "log", lines.append):
                started = time.monotonic()
                with mock.patch.object(sv, "reap_report", return_value=result):
                    self.assertIs(sv.reap_run(push=True), result)   # push lost, result kept
                with mock.patch.object(sv, "reap_report", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        sv.reap_run(push=True)   # the error line blocks too, also bounded
                elapsed = time.monotonic() - started
        finally:
            os.remove(fifo)
        self.assertLess(elapsed, 5)
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(all("Loki not pushed" in line for line in lines), lines)

    def test_loki_push_is_bounded_when_the_server_never_answers(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)   # accepts the connection, never answers
        conf = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"svl-{os.getpid()}.json")
        with open(conf, "w") as h:
            json.dump({"url": f"http://127.0.0.1:{server.getsockname()[1]}"}, h)
        lines = []
        try:
            with mock.patch.object(sv, "LOKI_CONF", conf), \
                    mock.patch.object(sv, "LOKI_TIMEOUT", 0.5), \
                    mock.patch.object(sv, "log", lines.append):
                started = time.monotonic()
                sv.push_loki([{"type": "summary"}])
                elapsed = time.monotonic() - started
        finally:
            server.close()
            os.remove(conf)
        self.assertLess(elapsed, 2)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("Loki", lines[0])


class Capture(http.server.BaseHTTPRequestHandler):
    bodies = []

    def do_POST(self):
        Capture.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class ReapEndToEnd(SimVaultCase):
    def history_path(self):
        return os.path.join(self.home, "Library/Developer/CoreSimulator/sim-vault/history.jsonl")

    def write_history(self, *records):
        os.makedirs(os.path.dirname(self.history_path()), exist_ok=True)
        with open(self.history_path(), "w") as h:
            for ts, name, udid in records:
                h.write(json.dumps({"ts": ts, "cmd": "run", "name": name, "udid": udid,
                                    "rc": 0}) + "\n")

    def old(self, hours=7):
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - hours * 3600))

    def seed(self):
        self.busy = self.create("SVTEST busy", state="Booted")
        self.idle = self.create("SVTEST idle", state="Booted")
        self.cold = self.create("SVTEST cold")
        self.alien = self.create("ZZ alien", state="Booted")
        self.write_history((self.old(), "SVTEST idle", self.idle),
                           (self.old(), "SVTEST cold", None),
                           (time.strftime("%Y-%m-%dT%H:%M:%S%z"), "SVTEST busy", self.busy))

    def reap(self, *flags, **env):
        r = self.sv("reap", "--report", "--json", *flags, **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r, {row["name"]: row for row in json.loads(r.stdout)["devices"]}

    def test_report_classifies_and_changes_nothing(self):
        self.seed()
        # A host process carrying the UDID, e.g. a project script.
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)",
                                   self.cold])
        try:
            with open(self.history_path(), "rb") as h:
                history = h.read()
            with open(os.path.join(self.fake, "log")) as h:
                before = len(h.readlines())
            r, rows = self.reap()
        finally:
            holder.kill()
            holder.wait()
        self.assertEqual({n: rows[n]["verdict"] for n in rows},
                         {"SVTEST busy": "in-use", "SVTEST idle": "reclaimable",
                          "SVTEST cold": "in-use", "ZZ alien": "skip"})
        self.assertEqual([p["pid"] for p in rows["SVTEST cold"]["signals"]["hostProcesses"]],
                         [holder.pid])
        self.assertTrue(rows["SVTEST idle"]["overHardLimit"])
        self.assertIsInstance(rows["SVTEST idle"]["bytes"], int)
        self.assertIsNone(rows["SVTEST busy"]["bytes"])   # only candidates are measured
        self.assertEqual(json.loads(r.stdout)["summary"]["bootedNoLease"], 3)
        # Read-only: only `simctl list`, no lease or lock files, history untouched.
        with open(os.path.join(self.fake, "log")) as h:
            calls = [json.loads(line) for line in h][before:]
        self.assertTrue(calls and all(c[:2] == ["simctl", "list"] for c in calls), calls)
        state_root = os.path.dirname(self.history_path())
        self.assertEqual(sorted(os.listdir(state_root)), ["history.jsonl"])
        with open(self.history_path(), "rb") as h:
            self.assertEqual(h.read(), history)
        self.assertEqual({d["name"]: d.get("fakeState") for d in self.devices()}["SVTEST idle"],
                         "Booted")

    def test_failed_history_calls_do_not_make_a_prefix_known(self):
        self.create("QQ typo")
        os.makedirs(os.path.dirname(self.history_path()), exist_ok=True)
        with open(self.history_path(), "w") as h:
            h.write(json.dumps({"ts": self.old(), "cmd": "ensure", "name": "QQ typo",
                                "rc": 3}) + "\n")
        _, rows = self.reap()
        self.assertEqual(rows["QQ typo"]["verdict"], "skip")

    def make_history_old(self, name, udid):
        self.write_history((self.old(), name, udid))

    def test_ensure_lease_is_in_use(self):
        udid = self.create("SVTEST l")
        self.assertEqual(self.sv("ensure", "SVTEST l", "--lease", "owner1").returncode, 0)
        self.make_history_old("SVTEST l", udid)   # only the lease may keep it in use
        row = self.reap()[1]["SVTEST l"]
        self.assertEqual(row["verdict"], "in-use")
        self.assertEqual([l["owner"] for l in row["signals"]["leases"]], ["owner1"])

    def test_lease_follows_a_renamed_device(self):
        udid = self.create("SVTEST old")
        self.assertEqual(self.sv("ensure", "SVTEST old", "--lease", "owner1").returncode, 0)
        self.patch_device(udid, name="SVTEST new")   # renamed after ensure
        self.make_history_old("SVTEST new", udid)
        row = self.reap()[1]["SVTEST new"]
        self.assertEqual(row["verdict"], "in-use")
        self.assertEqual([l["owner"] for l in row["signals"]["leases"]], ["owner1"])

    def test_lease_on_a_gone_udid_does_not_count(self):
        udid = self.create("SVTEST l")
        self.assertEqual(self.sv("ensure", "SVTEST l", "--lease", "owner1").returncode, 0)
        directory = os.path.join(self.home, "Library/Developer/CoreSimulator/sim-vault/leases")
        files = [os.path.join(root, f) for root, _, names in os.walk(directory)
                 for f in names if f.endswith(".json")]
        self.assertEqual(len(files), 1, files)
        with open(files[0]) as h:
            lease = json.load(h)
        lease["udid"] = "00000000-0000-0000-0000-000000000000"
        with open(files[0], "w") as h:
            json.dump(lease, h)
        self.make_history_old("SVTEST l", udid)
        row = self.reap()[1]["SVTEST l"]
        self.assertEqual((row["verdict"], row["signals"]["leases"]), ("reclaimable", []))

    def test_finished_held_lease_does_not_count(self):
        udid = self.create("SVTEST l")
        run = self.sv("run", "SVTEST l", "--lease", "t", "--", "/usr/bin/true")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.make_history_old("SVTEST l", udid)
        row = self.reap()[1]["SVTEST l"]
        self.assertEqual((row["verdict"], row["signals"]["leases"]), ("reclaimable", []))

    def test_live_held_lease_is_in_use(self):
        udid = self.create("SVTEST l")
        marker = os.path.join(self.base, "started")
        child = self.spawn("run", "SVTEST l", "--lease", "t", "--", "/bin/sh", "-c",
                           f"touch {marker}; exec sleep 30")
        try:
            deadline = time.time() + 20
            while not os.path.exists(marker) and time.time() < deadline:
                time.sleep(0.05)
            self.make_history_old("SVTEST l", udid)
            row = self.reap()[1]["SVTEST l"]
        finally:
            child.terminate()
            child.communicate(timeout=30)
        self.assertEqual(row["verdict"], "in-use")
        self.assertEqual([l["kind"] for l in row["signals"]["leases"]], ["held"])

    def test_text_output_and_empty_run(self):
        r = self.sv("reap", "--report")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("summary: 0 devices", r.stdout)
        r = self.sv("reap", "--report", "--json")
        self.assertEqual(json.loads(r.stdout)["summary"]["longestIdleSeconds"], None)

    def test_report_flag_required(self):
        r = self.sv("reap", "--json")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout)["kind"], "usage")

    def capture_push(self, *flags, **env):
        server = http.server.HTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=server.handle_request, daemon=True).start()
        conf = os.path.join(self.base, "loki.json")
        with open(conf, "w") as h:
            json.dump({"url": f"http://127.0.0.1:{server.server_port}", "host": "testhost"}, h)
        Capture.bodies = []
        try:
            r = self.sv("reap", "--report", "--json", *flags, SIM_VAULT_LOKI=conf, **env)
        finally:
            server.server_close()
        return r

    def test_loki_push_summary_and_one_line_per_device(self):
        self.seed()
        r = self.capture_push("--push")
        self.assertEqual(r.returncode, 0, r.stderr)
        stream = Capture.bodies[0]["streams"][0]
        self.assertEqual(stream["stream"], {"job": "sim-vault-reap", "host": "testhost"})
        lines = [json.loads(v[1]) for v in stream["values"]]
        self.assertEqual(len({v[0] for v in stream["values"]}), len(lines))
        self.assertEqual((lines[0]["type"], lines[0]["devices"]), ("summary", 4))
        by_name = {l["name"]: l for l in lines[1:]}
        self.assertEqual(set(by_name), {"SVTEST busy", "SVTEST idle", "SVTEST cold", "ZZ alien"})
        idle = by_name["SVTEST idle"]
        self.assertEqual((idle["type"], idle["verdict"], idle["role"], idle["booted"]),
                         ("device", "reclaimable", "extra", True))
        self.assertIsInstance(idle["bytes"], int)
        self.assertTrue(idle["reasons"] and idle["overHardLimit"])
        self.assertEqual(by_name["SVTEST busy"]["verdict"], "in-use")

    def test_no_push_without_the_flag(self):
        r = self.capture_push()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Capture.bodies, [])

    def test_failed_run_still_pushes_an_error_line(self):
        r = self.capture_push("--push", SV_TEST_RAISE_IN="all_devices")
        self.assertEqual(r.returncode, 1)
        lines = [json.loads(v[1]) for v in Capture.bodies[0]["streams"][0]["values"]]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["type"], "summary")
        self.assertIn("injected", lines[0]["error"])

    def test_loki_failure_is_one_line(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        conf = os.path.join(self.base, "loki.json")
        with open(conf, "w") as h:
            json.dump({"url": f"http://127.0.0.1:{port}"}, h)
        r = self.sv("reap", "--report", "--json", "--push", SIM_VAULT_LOKI=conf)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len([line for line in r.stderr.splitlines() if "Loki" in line]), 1)
        self.assertTrue(json.loads(r.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
