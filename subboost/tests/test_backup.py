#!/usr/bin/env python3
"""
Offline tests for SubBoost subscription backups.

Run: python3 -B -m unittest discover -s <skill_dir>/tests -v

Talks to an in-memory fake of the SubBoost API, so nothing here touches the network or ~/.subboost.
"""

from __future__ import annotations

import contextlib
import copy
import email.message
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True  # keep __pycache__ out of the skill directory
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import subboost  # noqa: E402

BASE_URL = "http://sub.test:3001"
UPSTREAM_URL = "https://upstream.test/secret-token/abc123"
NODE_LINK = "vless://11111111-2222-3333-4444-555555555555@hk1.example.com:443?security=tls#HK"

SUBSCRIPTION = {
    "id": "sub-1",
    "name": "Primary",
    "isPrimary": True,
    "token": "tok-secret-123456",
    "urls": [UPSTREAM_URL],
    "autoUpdateInterval": 3600,
    "smartNodeMatchingEnabled": True,
    "lastUpdatedAt": "2026-11-30T00:00:00.000Z",
    "nodes": [
        {"name": "HK-01", "type": "vless", "server": "1.2.3.4", "port": 443, "uuid": "node-secret-1"},
        {"name": "过期-01", "type": "ss", "server": "1.2.3.5", "port": 8388, "password": "node-secret-2"},
    ],
    "config": {
        "template": "standard",
        "mixedPort": 7890,
        "customRules": [],
        "customRuleSets": [],
        "ruleOrder": [],
        "sources": [{"id": "src-1", "type": "url", "content": UPSTREAM_URL}],
        "enabledProxyGroups": ["ad", "private", "cn", "select", "auto", "final"],
        "nodeNameFilter": {"enabled": False, "excludeRegexes": []},
    },
}


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status = status
        self.headers = {}
        self._text = payload if isinstance(payload, str) else json.dumps(payload)

    def read(self):
        return self._text.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeServer:
    """Just enough of the SubBoost API: every write is recorded and applied in memory."""

    def __init__(self, subscription):
        self.subscriptions = {subscription["id"]: copy.deepcopy(subscription)}
        self.writes = []
        self.settings = {"allowUnsafeSubscriptionSources": False}

    def __call__(self, req, timeout=None):
        method = req.get_method()
        path = urllib.parse.urlsplit(req.full_url).path
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        result, status = self.handle(method, path, body)
        if status >= 400:
            raise urllib.error.HTTPError(
                req.full_url, status, "error", email.message.Message(), io.BytesIO(json.dumps(result).encode("utf-8"))
            )
        return FakeResponse(result, status)

    def handle(self, method, path, body):
        if method == "POST" and path == "/api/auth/login":
            return {"success": True}, 200
        if path == "/api/health/ready":
            return {"ok": True}, 200
        if path == "/api/auth/me":
            return {"authenticated": True}, 200
        if path in ("/", "/dashboard"):
            return "<html></html>", 200
        if path == "/api/settings/source-import" and method == "PATCH":
            self.settings.update(body)
            return dict(self.settings), 200
        parts = [p for p in path.split("/") if p]
        if parts[:2] == ["api", "subscriptions"]:
            return self.subscription_api(method, parts[2:], body)
        return {"error": f"no route for {method} {path}"}, 404

    def subscription_api(self, method, rest, body):
        if not rest:
            if method == "GET":
                summaries = []
                for sub in self.subscriptions.values():
                    summary = {k: v for k, v in sub.items() if k not in ("nodes", "config")}
                    summary["nodeCount"] = len(sub.get("nodes") or [])
                    summaries.append(summary)
                return {"subscriptions": summaries}, 200
            if method == "POST":
                created = {**copy.deepcopy(body), "id": "sub-new", "isPrimary": False, "token": "tok-new"}
                self.subscriptions["sub-new"] = created
                self.writes.append(("POST", "sub-new", copy.deepcopy(created)))
                return {"subscription": copy.deepcopy(created)}, 200
        sub_id, action = rest[0], (rest[1] if len(rest) > 1 else None)
        if sub_id not in self.subscriptions:
            return {"error": "subscription not found"}, 404
        sub = self.subscriptions[sub_id]
        if action is None and method == "GET":
            return {"subscription": copy.deepcopy(sub)}, 200
        if action is None and method == "PUT":
            self.writes.append(("PUT", sub_id, copy.deepcopy(body)))
            sub.update(copy.deepcopy(body))
            return {"subscription": copy.deepcopy(sub)}, 200
        if action is None and method == "DELETE":
            self.writes.append(("DELETE", sub_id, None))
            del self.subscriptions[sub_id]
            return {"success": True}, 200
        if method == "POST":
            self.writes.append((f"POST {action}", sub_id, None))
            if action == "reset-link":
                sub["token"] = "tok-rotated"
            return {"nodeCount": len(sub.get("nodes") or []), "subscription": copy.deepcopy(sub)}, 200
        return {"error": f"no route for {method} /api/subscriptions/{'/'.join(rest)}"}, 404


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = {
            "SUBBOOST_HOME": str(self.home),
            "SUBBOOST_URL": BASE_URL,
            "SUBBOOST_USERNAME": "admin",
            "SUBBOOST_PASSWORD": "pw-secret",
        }
        patch_env = mock.patch.dict(os.environ, env)
        patch_env.start()
        self.addCleanup(patch_env.stop)
        os.environ.pop("SUBBOOST_BACKUP_KEEP", None)
        self.server = FakeServer(SUBSCRIPTION)
        patch_net = mock.patch("urllib.request.urlopen", self.server)
        patch_net.start()
        self.addCleanup(patch_net.stop)
        self.instance_dir = self.home / "backups" / "sub.test_3001"
        self.sub_dir = self.instance_dir / "sub-1"

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        argv_list = ["subboost.py", *argv]
        with mock.patch.object(sys, "argv", argv_list), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = subboost.main()
        return code, out.getvalue(), err.getvalue()

    def add_rule(self, value):
        return self.run_cli("rule", "add", "@primary", "--type", "DOMAIN-SUFFIX", "--value", value, "--target", "DIRECT")

    @property
    def current(self):
        return self.server.subscriptions["sub-1"]

    def backups(self):
        return subboost.list_backups(self.sub_dir)

    def commands(self):
        return [subboost.read_backup(path)["command"] for _, path in self.backups()]

    def test_write_snapshots_the_state_before_the_change(self):
        before = copy.deepcopy(self.current)
        code, _, err = self.add_rule("example.com")
        self.assertEqual(code, 0, err)
        [(seq, path)] = self.backups()
        self.assertEqual(seq, 1)
        self.assertIn(f"backup: {path}", err)
        doc = subboost.read_backup(path)
        self.assertEqual(doc["subscription"], before)
        self.assertEqual(doc["command"], "rule add")
        self.assertEqual(len(self.current["config"]["customRules"]), 1)

    def test_only_the_latest_ten_snapshots_are_kept(self):
        for i in range(12):
            code, _, err = self.add_rule(f"v{i}.com")
            self.assertEqual(code, 0, err)
        entries = self.backups()
        self.assertEqual([seq for seq, _ in entries], list(range(3, 13)))
        # Version N was taken before the Nth change, so it shows N-1 rules.
        self.assertEqual(len(subboost.read_backup(entries[0][1])["subscription"]["config"]["customRules"]), 2)
        self.assertEqual(len(subboost.read_backup(entries[-1][1])["subscription"]["config"]["customRules"]), 11)

    def test_keep_count_is_configurable(self):
        os.environ["SUBBOOST_BACKUP_KEEP"] = "2"
        for i in range(3):
            self.assertEqual(self.add_rule(f"v{i}.com")[0], 0)
        self.assertEqual([seq for seq, _ in self.backups()], [2, 3])

    def test_invalid_keep_count_blocks_writes(self):
        os.environ["SUBBOOST_BACKUP_KEEP"] = "0"
        code, _, err = self.add_rule("example.com")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["code"], "CONFIG_ERROR")
        self.assertEqual(self.server.writes, [])

    def test_unchanged_state_does_not_use_a_slot(self):
        def same_patch():
            return self.run_cli("patch", "@primary", "--json", '{"config": {"mixedPort": 7897}}')

        for _ in range(3):
            code, _, err = same_patch()
            self.assertEqual(code, 0, err)
        self.assertEqual(len(self.backups()), 2)
        self.assertEqual(len(self.server.writes), 3)  # the server still received every write

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_failed_snapshot_blocks_the_write(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)
        os.chmod(self.sub_dir, 0o500)
        self.addCleanup(os.chmod, self.sub_dir, 0o700)
        code, _, err = self.add_rule("blocked.com")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(err)["code"], "BACKUP_FAILED")
        self.assertEqual(len(self.server.writes), 1)  # only the first rule reached the server
        self.assertEqual(len(self.current["config"]["customRules"]), 1)

    def test_snapshot_files_are_private(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)
        _, path = self.backups()[0]
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for folder in (self.home / "backups", self.instance_dir, self.sub_dir):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)

    def test_refresh_reset_link_and_delete_snapshot_first(self):
        for argv in (("refresh", "@primary"), ("reset-link", "@primary")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 0, err)
            self.assertIn("backup:", err)
        self.assertEqual(self.add_rule("example.com")[0], 0)
        code, _, err = self.run_cli("delete", "@primary")
        self.assertEqual(code, 0, err)
        self.assertIn("backup:", err)
        # refresh and reset-link change nothing restorable, so their writes were covered by the same
        # snapshot; the rule add changed config, so delete needed a fresh one.
        self.assertEqual(self.commands(), ["refresh", "delete"])
        deleted = subboost.read_backup(self.backups()[-1][1])["subscription"]
        self.assertEqual(len(deleted["nodes"]), 2)
        self.assertEqual(len(deleted["config"]["customRules"]), 1)

    def test_create_snapshots_before_its_first_refresh(self):
        code, _, err = self.run_cli("create", "--name", "New", "--url", UPSTREAM_URL)
        self.assertEqual(code, 0, err)
        self.assertIn("backup:", err)
        self.assertEqual([w[0] for w in self.server.writes], ["POST", "POST refresh"])
        self.assertEqual(len(subboost.list_backups(self.instance_dir / "sub-new")), 1)

    def test_read_only_commands_never_snapshot(self):
        for argv in (("list",), ("show", "@primary"), ("rule", "list", "@primary"), ("nodes", "@primary")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 0, err)
        self.assertFalse((self.home / "backups").exists())
        self.assertEqual(self.server.writes, [])

    def test_subscription_writes_require_a_snapshot(self):
        client = subboost.SubBoostClient(BASE_URL, "admin", "pw-secret")
        for method, path in (
            ("PUT", "/api/subscriptions/sub-1"),
            ("DELETE", "/api/subscriptions/sub-1"),
            ("POST", "/api/subscriptions/sub-1/refresh"),
        ):
            with self.assertRaises(subboost.SubBoostError) as raised:
                client.request_json(method, path, body={"name": "x"} if method == "PUT" else None)
            self.assertEqual(raised.exception.code, "BACKUP_REQUIRED")
        self.assertEqual(self.server.writes, [])

        snapshot = client.request_json("GET", "/api/subscriptions/sub-1")["subscription"]  # reads are never blocked
        with contextlib.redirect_stderr(io.StringIO()):
            subboost.backup_subscription(client, snapshot, subboost.build_parser().parse_args(["refresh", "sub-1"]))
        client.request_json("PUT", "/api/subscriptions/sub-1", body={"name": "renamed"})
        self.assertEqual(self.current["name"], "renamed")

    def test_restore_without_yes_is_a_dry_run(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)
        code, out, err = self.run_cli("backup", "restore", "@primary")
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run: nothing was changed", out)
        self.assertIn("customRules", out)
        self.assertEqual(len(self.server.writes), 1)
        self.assertEqual(len(self.backups()), 1)

    def test_restore_returns_to_the_snapshot(self):
        self.assertEqual(self.add_rule("a.com")[0], 0)
        self.assertEqual(self.add_rule("b.com")[0], 0)
        code, out, err = self.run_cli("backup", "restore", "@primary", "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.current["config"]["customRules"]), 1)
        self.assertIn("Restored state matches", out)
        self.assertEqual(len(self.backups()), 3)  # the overwritten state was snapshotted too

        code, out, err = self.run_cli("backup", "restore", "@primary", "1", "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(subboost.restorable_state(self.current), subboost.restorable_state(SUBSCRIPTION))

    def test_restore_of_the_current_state_is_a_no_op(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)  # version 1 = original state
        code, _, err = self.run_cli("reset-link", "@primary")  # version 2 = state with the rule; the token is not restorable
        self.assertEqual(code, 0, err)
        writes_before = len(self.server.writes)
        code, out, err = self.run_cli("backup", "restore", "@primary", "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("No differences.", out)
        self.assertIn("nothing to restore", out)
        self.assertEqual(len(self.server.writes), writes_before)
        self.assertEqual(len(self.current["config"]["customRules"]), 1)

    def test_restore_recreates_a_deleted_subscription(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)
        code, _, err = self.run_cli("delete", "sub-1")
        self.assertEqual(code, 0, err)
        self.assertNotIn("sub-1", self.server.subscriptions)
        self.assertEqual([seq for seq, _ in self.backups()], [1, 2])

        code, out, err = self.run_cli("backup", "restore", "sub-1", "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("Recreated as", out)
        self.assertIn("Restored state matches", out)
        recreated = self.server.subscriptions["sub-new"]
        self.assertEqual(recreated["name"], "Primary")
        self.assertEqual(recreated["urls"], [UPSTREAM_URL])
        self.assertEqual(len(recreated["nodes"]), 2)
        self.assertEqual(len(recreated["config"]["customRules"]), 1)
        self.assertEqual(recreated["autoUpdateInterval"], 3600)

    def test_diff_lists_the_changes(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)
        code, out, err = self.run_cli("backup", "diff", "@primary")
        self.assertEqual(code, 0, err)
        self.assertIn("Config / fields (1 change(s))", out)
        self.assertIn("+ config.customRules[id=custom-rule-domain-suffix-example-com]", out)

        code, _, err = self.run_cli("node", "remove", "@primary", "--pattern", "过期")
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli("backup", "diff", "@primary", "1")
        self.assertEqual(code, 0, err)
        self.assertIn("Nodes: 2 -> 1", out)
        self.assertIn('removed 1: "过期-01"', out)

    def test_show_and_diff_mask_secrets_by_default(self):
        self.assertEqual(self.add_rule("example.com")[0], 0)
        code, out, err = self.run_cli("source", "add", "@primary", "--type", "nodes", "--content", NODE_LINK, "--no-refresh")
        self.assertEqual(code, 0, err)

        code, out, err = self.run_cli("backup", "show", "@primary", "1")
        self.assertEqual(code, 0, err)
        for secret in ("secret-token", "tok-secret-123456", "node-secret"):
            self.assertNotIn(secret, out)
        code, out, err = self.run_cli("backup", "show", "@primary", "1", "--json")
        self.assertNotEqual(json.loads(out)["subscription"]["config"]["sources"][0]["content"], UPSTREAM_URL)

        code, out, err = self.run_cli("backup", "diff", "@primary", "1")
        self.assertEqual(code, 0, err)
        self.assertNotIn("11111111-2222", out)
        self.assertNotIn("secret-token", out)
        self.assertIn("config.sources[id=", out)

        code, out, err = self.run_cli("backup", "diff", "@primary", "1", "--show-secrets")
        self.assertEqual(code, 0, err)
        self.assertIn(NODE_LINK, out)

    def test_every_write_command_runs_and_reports_a_snapshot(self):
        rule = "custom-rule-domain-suffix-a-com"
        steps = (
            ("rule", "add", "@primary", "--type", "DOMAIN-SUFFIX", "--value", "a.com", "--target", "DIRECT", "--position", "top"),
            ("rule", "move", "@primary", "--key", f"custom-rule:{rule}", "--to", "bottom"),
            ("rule-set", "add", "@primary", "--name", "Extra", "--behavior", "domain", "--format", "mrs", "--path", "geosite/example.mrs", "--target", "DIRECT"),
            ("group", "toggle", "@primary", "--disable", "adult"),
            ("filter", "set", "@primary", "--exclude", "过期", "剩余流量"),
            ("node", "rename", "@primary", "--old-name", "HK-01", "--new-name", "HK-1"),
            ("patch", "@primary", "--json", '{"config": {"mixedPort": 7897}}'),
            ("source", "add", "@primary", "--type", "nodes", "--content", NODE_LINK, "--no-refresh"),
            ("source", "remove", "@primary", "--id", "src-1"),
            ("node", "remove", "@primary", "--pattern", "过期"),
            ("rule", "remove", "@primary", "--id", rule),
            ("rule-set", "remove", "@primary", "--id", "Extra"),
            ("refresh", "@primary"),
            ("reset-link", "@primary"),
            ("delete", "sub-1"),
        )
        for argv in steps:
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 0, f"{argv} failed: {err}")
            self.assertIn("backup:", err, f"{argv} did not report a snapshot")
        self.assertEqual(len(self.backups()), subboost.DEFAULT_BACKUP_KEEP)
        self.assertGreaterEqual(len(self.server.writes), len(steps))

        # `settings` is instance-wide, not a subscription write, so it is neither blocked nor snapshotted.
        code, _, err = self.run_cli("settings", "--allow-unsafe", "true")
        self.assertEqual(code, 0, err)
        self.assertNotIn("backup:", err)
        self.assertTrue(self.server.settings["allowUnsafeSubscriptionSources"])

    def test_doctor_reports_the_home_directory(self):
        code, out, err = self.run_cli("doctor", "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["home"], str(self.home))
        self.assertEqual(report["backupDir"], str(self.home / "backups"))
        self.assertEqual(report["configPath"], str(self.home / "config.json"))


if __name__ == "__main__":
    unittest.main()
