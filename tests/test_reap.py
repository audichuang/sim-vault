"""reap --report: the in-use rules (pure functions) and a read-only end-to-end run."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import socket
import threading
import time
import unittest

from test_sim_vault import SCRIPT, SimVaultCase

_loader = importlib.machinery.SourceFileLoader("sim_vault_reap_under_test", SCRIPT)
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
sv = importlib.util.module_from_spec(_spec)
_loader.exec_module(sv)

UDID = "DACF6274-E794-4A7F-9BE9-FD3A06819573"
OTHER = "11111111-2222-3333-4444-555555555555"
NOW = 1_800_000_000.0


def ctx(**over):
    base = {"now": NOW, "recent": sv.REAP_RECENT, "byUdid": {}, "byName": {},
            "historyError": None, "prefixes": {"MC", "DD"},
            "archived": {"MC iPad mini"}, "vaultReadable": True, "heavyText": "",
            "heavyState": "ok", "hostProcesses": [], "psError": None,
            "names": {"MC iPad mini", "MC iPad mini 2"}}
    base.update(over)
    return base


def device(name="MC iPad mini", udid=UDID, state="Shutdown", **extra):
    return dict({"name": name, "udid": udid, "state": state, "isAvailable": True,
                 "runtime": "iOS-27-2"}, **extra)


def classify(dev=None, leases=(), lease_error=None, **over):
    return sv.classify(dev or device(), list(leases), lease_error, ctx(**over))


class HostProcessFilter(unittest.TestCase):
    PS = "\n".join([
        f"  101 /Library/Developer/CoreSimulator/Volumes/iOS/launchd_sim "
        f"/Users/u/Library/Developer/CoreSimulator/Devices/{UDID}/data/var/run/launchd_bootstrap.plist",
        f"  102 /Users/u/Library/Developer/CoreSimulator/Devices/{UDID}/data/Containers/Bundle/"
        f"Application/X/App.app/App",
        f"  103 /Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test "
        f"-destination id={UDID}",
        f"  104 /usr/bin/python3 /Users/u/.local/bin/sim-vault run MC iPad mini --lease x -- t",
        f"  105 xcrun simctl spawn {UDID} log stream",
        f"  106 grep {UDID}",
        f"  107 /usr/bin/xcrun simctl list devices",
        f"  108 sim-vault reap --report",
    ])

    def test_only_host_tools_count(self):
        pids = [pid for pid, _ in sv.host_tool_processes(self.PS, self_pid=108)]
        self.assertEqual(pids, [103, 104, 105, 107])

    def test_device_processes_alone_do_not_mark_in_use(self):
        ps = "\n".join(self.PS.splitlines()[:2])
        row = classify(state="Booted", hostProcesses=sv.host_tool_processes(ps))
        self.assertEqual(row["signals"]["hostProcesses"], [])
        self.assertEqual(row["verdict"], "reclaimable")

    def test_xcodebuild_on_udid_marks_in_use(self):
        row = classify(hostProcesses=sv.host_tool_processes(self.PS, self_pid=108))
        self.assertEqual(row["verdict"], "in-use")
        self.assertEqual([h["pid"] for h in row["signals"]["hostProcesses"]], [103, 104, 105])

    def test_exact_name_only(self):
        self.assertTrue(sv.mentions("-destination platform=iOS Simulator,name=MC iPad mini,OS=27",
                                    "MC iPad mini", None))
        self.assertTrue(sv.mentions("sim-vault park MC iPad mini --shutdown", "MC iPad mini", None))
        both = {"MC iPad mini", "MC iPad mini 2"}
        self.assertFalse(sv.mentions("sim-vault park MC iPad mini 2 --shutdown",
                                     "MC iPad mini", None, both))
        # Without a local "MC iPad mini 2" the hit counts: missing a user is the unsafe side.
        self.assertTrue(sv.mentions("sim-vault park MC iPad mini 2 --shutdown",
                                    "MC iPad mini", None, {"MC iPad mini"}))
        for text in ("xcodebuild -destination platform=iOS Simulator,name=MC iPad mini test",
                     "xcrun simctl launch MC iPad mini com.x.app",
                     "uses MC iPad mini 2 and MC iPad mini"):
            self.assertTrue(sv.mentions(text, "MC iPad mini", None, both), text)
        self.assertTrue(sv.mentions(f"id={UDID.lower()}", "x", UDID))


class Verdicts(unittest.TestCase):
    def test_lease_is_in_use(self):
        row = classify(leases=[{"owner": "mc:ci", "kind": "held", "ageSeconds": None}])
        self.assertEqual(row["verdict"], "in-use")
        self.assertIn("lease: mc:ci (held)", row["reasons"])

    def test_heavy_holder_or_waiter_is_in_use(self):
        text = "build（預設名額 2）\n  排隊  pid 9 起於 11-28 05:00:00：['./ui.sh', 'MC iPad mini']（/p）\n"
        self.assertEqual(classify(heavyText=text)["verdict"], "in-use")
        self.assertEqual(classify(heavyText=text.replace("mini", "mini 2"))["verdict"],
                         "reclaimable")

    def test_history_threshold(self):
        self.assertEqual(classify(byName={"MC iPad mini": NOW - 29 * 60})["verdict"], "in-use")
        row = classify(byUdid={UDID: NOW - 31 * 60})
        self.assertEqual(row["verdict"], "reclaimable")
        self.assertEqual(row["idleSeconds"], 31 * 60)
        self.assertEqual(classify(byUdid={UDID: NOW - 31 * 60}, recent=3600)["verdict"],
                         "in-use")

    def test_newest_of_udid_and_name(self):
        row = classify(byUdid={UDID: NOW - 7200}, byName={"MC iPad mini": NOW - 60})
        self.assertEqual(row["idleSeconds"], 60)

    def test_hard_limit(self):
        over = classify(device(state="Booted"), byUdid={UDID: NOW - 6 * 3600 - 1})
        self.assertTrue(over["overHardLimit"])
        self.assertEqual(over["verdict"], "reclaimable")
        self.assertTrue(classify(device(state="Booted"))["overHardLimit"])   # never in history
        self.assertFalse(classify(device(state="Booted"),
                                  byUdid={UDID: NOW - 5 * 3600})["overHardLimit"])
        self.assertFalse(classify(device(state="Shutdown"))["overHardLimit"])
        leased = classify(device(state="Booted"),
                          leases=[{"owner": "o", "kind": "session", "ageSeconds": 1}])
        self.assertFalse(leased["overHardLimit"])

    def test_hard_limit_kept_next_to_in_use(self):
        ps = f"  7 xcodebuild test -destination id={UDID}"
        row = classify(device(state="Booted"), hostProcesses=sv.host_tool_processes(ps))
        self.assertEqual(row["verdict"], "in-use")
        self.assertTrue(row["overHardLimit"])

    def test_unknown_prefix_is_skipped_even_when_idle(self):
        row = classify(device(name="ZZ Phone", state="Booted"))
        self.assertEqual(row["verdict"], "skip")
        self.assertFalse(row["prefixKnown"])
        self.assertIsNone(row["role"])

    def test_unreadable_signal_is_undetermined_not_reclaimable(self):
        self.assertEqual(classify(psError="ps unreadable")["verdict"], "undetermined")
        self.assertEqual(classify(heavyState="heavy status exited 1")["verdict"], "undetermined")
        self.assertEqual(classify(lease_error="unreadable lease file(s): x")["verdict"],
                         "undetermined")
        self.assertEqual(classify(historyError="cannot read history")["verdict"],
                         "undetermined")
        self.assertEqual(classify(heavyState="absent")["verdict"], "reclaimable")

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
                          s["reclaimableNoHistory"], s["bootedNoLease"], s["skipped"]),
                         (2, 15, 7200, 1, 1, 1))


class HistoryParsing(unittest.TestCase):
    def test_newest_line_per_device(self):
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"svh-{os.getpid()}.jsonl")
        with open(path, "w") as h:
            h.write(json.dumps({"ts": "2026-11-28T05:49:20+0800", "name": "A", "udid": "U"}) + "\n")
            h.write("not json\n")
            h.write(json.dumps({"ts": "2026-11-28T06:05:39+0800", "name": "A", "udid": None}) + "\n")
            h.write(json.dumps({"ts": "2026-11-27T06:05:39+0800", "name": "A", "udid": "U"}) + "\n")
        try:
            by_udid, by_name, error = sv.history_last_use(path)
        finally:
            os.remove(path)
        self.assertIsNone(error)
        self.assertEqual(by_udid["U"], sv.parse_ts("2026-11-28T05:49:20+0800"))
        self.assertEqual(by_name["A"], sv.parse_ts("2026-11-28T06:05:39+0800"))
        self.assertEqual(sv.parse_ts("2026-11-27T21:49:20Z"),
                         sv.parse_ts("2026-11-28T05:49:20+0800"))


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

    def seed(self):
        self.busy = self.create("SVTEST busy", state="Booted")
        self.idle = self.create("SVTEST idle", state="Booted")
        self.cold = self.create("SVTEST cold")
        self.alien = self.create("ZZ alien", state="Booted")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        old = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - 7 * 3600))
        os.makedirs(os.path.dirname(self.history_path()), exist_ok=True)
        with open(self.history_path(), "w") as h:
            for ts, name, udid in ((old, "SVTEST idle", self.idle), (old, "SVTEST cold", None),
                                   (stamp, "SVTEST busy", self.busy)):
                h.write(json.dumps({"ts": ts, "cmd": "run", "name": name, "udid": udid}) + "\n")
        with open(os.path.join(self.stub, "heavy"), "w") as h:
            h.write("#!/bin/sh\necho 'build'\necho '  持有  slot 0  pid 1：[\"t\", \"SVTEST cold\"]'\n")
        os.chmod(os.path.join(self.stub, "heavy"), 0o755)

    def test_report_classifies_and_changes_nothing(self):
        self.seed()
        with open(self.history_path(), "rb") as h:
            history = h.read()
        with open(os.path.join(self.fake, "log")) as h:
            before = len(h.readlines())
        r = self.sv("reap", "--report", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        rows = {row["name"]: row for row in out["devices"]}
        self.assertEqual({n: rows[n]["verdict"] for n in rows},
                         {"SVTEST busy": "in-use", "SVTEST idle": "reclaimable",
                          "SVTEST cold": "in-use", "ZZ alien": "skip"})
        self.assertTrue(rows["SVTEST idle"]["overHardLimit"])
        self.assertIsInstance(rows["SVTEST idle"]["bytes"], int)
        self.assertEqual(out["summary"]["bootedNoLease"], 3)
        self.assertEqual(out["summary"]["heavy"], "ok")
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

    def make_history_old(self, name, udid):
        old = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - 7 * 3600))
        with open(self.history_path(), "w") as h:
            h.write(json.dumps({"ts": old, "cmd": "ensure", "name": name, "udid": udid}) + "\n")

    def verdict(self, name):
        r = self.sv("reap", "--report", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return {row["name"]: row for row in json.loads(r.stdout)["devices"]}[name]

    def test_ensure_lease_is_in_use(self):
        udid = self.create("SVTEST l")
        self.assertEqual(self.sv("ensure", "SVTEST l", "--lease", "owner1").returncode, 0)
        self.make_history_old("SVTEST l", udid)   # only the lease may keep it in use
        row = self.verdict("SVTEST l")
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
        row = self.verdict("SVTEST l")
        self.assertEqual((row["verdict"], row["signals"]["leases"]), ("reclaimable", []))

    def test_finished_held_lease_does_not_count(self):
        udid = self.create("SVTEST l")
        run = self.sv("run", "SVTEST l", "--lease", "t", "--", "/usr/bin/true")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.make_history_old("SVTEST l", udid)
        row = self.verdict("SVTEST l")
        self.assertEqual((row["verdict"], row["signals"]["leases"]), ("reclaimable", []))

    def test_live_held_lease_is_in_use(self):
        udid = self.create("SVTEST l")
        marker = os.path.join(self.base, "started")
        child = self.spawn("run", "SVTEST l", "--lease", "t", "--", "/bin/sh", "-c",
                           f"touch {marker}; sleep 30")
        try:
            deadline = time.time() + 20
            while not os.path.exists(marker) and time.time() < deadline:
                time.sleep(0.05)
            self.make_history_old("SVTEST l", udid)
            row = self.verdict("SVTEST l")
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

    def test_loki_push(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=server.handle_request, daemon=True).start()
        conf = os.path.join(self.base, "loki.json")
        with open(conf, "w") as h:
            json.dump({"url": f"http://127.0.0.1:{server.server_port}", "host": "testhost"}, h)
        Capture.bodies = []
        try:
            r = self.sv("reap", "--report", "--json", SIM_VAULT_LOKI=conf)
        finally:
            server.server_close()
        self.assertEqual(r.returncode, 0, r.stderr)
        stream = Capture.bodies[0]["streams"][0]
        self.assertEqual(stream["stream"], {"job": "sim-vault-reap", "host": "testhost"})
        line = json.loads(stream["values"][0][1])
        self.assertEqual((line["devices"], line["notInUse"]), (0, []))

    def test_loki_failure_is_one_line(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        conf = os.path.join(self.base, "loki.json")
        with open(conf, "w") as h:
            json.dump({"url": f"http://127.0.0.1:{port}"}, h)
        r = self.sv("reap", "--report", "--json", SIM_VAULT_LOKI=conf)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len([line for line in r.stderr.splitlines() if "Loki" in line]), 1)
        self.assertTrue(json.loads(r.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
