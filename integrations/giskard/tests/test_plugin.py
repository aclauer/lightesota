"""Offline boundary tests: no Hermes profile, network, or lighting hardware."""
import concurrent.futures
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import sqlite3
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1] / "hermes-plugin"
spec = importlib.util.spec_from_file_location("lightesota_plugin", ROOT / "__init__.py")
assert spec is not None and spec.loader is not None
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)

TEAM = "T01234567"
CHANNEL = "C01234567"
USER = "U01234567"
CONFIG = {
    "LIGHTESOTA_GISKARD_ENABLED": "1",
    "LIGHTESOTA_GISKARD_BASE_URL": "https://lighting.example.test",
    "LIGHTESOTA_GISKARD_TOKEN": "test-only-" + "x" * 40,
    "LIGHTESOTA_GISKARD_TEAM_ID": TEAM,
    "LIGHTESOTA_GISKARD_CHANNEL_ID": CHANNEL,
    "LIGHTESOTA_GISKARD_USER_IDS": USER + ",U07654321",
}
COMMAND = {"kind": "set_lights", "fixtureIds": ["w1"], "brightness": 30}
SESSION = {
    "HERMES_SESSION_PLATFORM": "slack",
    "HERMES_SESSION_CHAT_ID": CHANNEL,
    "HERMES_SESSION_CHAT_TYPE": "group",
    "HERMES_SESSION_USER_ID": USER,
    "HERMES_SESSION_SCOPE_ID": TEAM,
    "HERMES_SESSION_ID": "session-one",
    "HERMES_SESSION_MESSAGE_ID": "1234567890.000001",
    "HERMES_SESSION_PROFILE": "default",
}


class FakeClient:
    def __init__(self):
        self.calls = []
        self.fail_lease = False
    def post(self, path, body):
        self.calls.append((path, body))
        if path == "lease":
            if self.fail_lease:
                raise OSError("secret test-only-token must not escape")
            return {"leaseId": "opaque-lease", "generation": 1}
        return {"ok": True, "physicalOutputVerified": False, "state": {"master": 0}}


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.session = dict(SESSION)
        self.client = FakeClient()
        self.now = 100.0
        self.wall_now = 1234567890.0
        self.claims = []
        self.bridge = plugin.LightingBridge(
            CONFIG, session_env=lambda k, default="": self.session.get(k, default),
            client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now, claim_event=lambda key: self.claims.append(key) or True,
        )
    def begin(self, turn="turn-one"):
        self.bridge.before_llm(turn_id=turn, session_id="session-one", request={})
    def invoke(self, name, args=None, turn="turn-one"):
        return json.loads(self.bridge.around_tool(
            tool_name=name, args=args or {}, turn_id=turn, session_id="session-one",
            next_call=lambda actual: self.bridge.handle(name, actual),
        ))
    def test_direct_handler_fails_closed_without_middleware(self):
        self.begin()
        self.assertFalse(json.loads(self.bridge.handle("lighting_stop", {}))["ok"])
        self.assertEqual([p for p, _ in self.client.calls], ["lease"])
    def test_natural_request_uses_one_attempt_and_state_remains_read_only(self):
        self.begin()
        prompt = "Make the lights shift from left to right"
        self.assertTrue(self.invoke("lighting_request", {"prompt": prompt})["ok"])
        self.assertEqual(self.client.calls[-1][0], "apply")
        self.assertEqual(self.client.calls[-1][1]["command"], {"kind": "agent_request", "prompt": prompt})
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND})["ok"])
        self.assertFalse(self.invoke("lighting_request", {"prompt": prompt})["ok"])
        self.assertTrue(self.invoke("lighting_state", {"requestId": "r" * 24})["ok"])
        self.assertEqual(self.client.calls[-1][1]["requestId"], "r" * 24)
        self.assertTrue(self.invoke("lighting_stop")["ok"])
    def test_natural_request_invalid_unknown_and_storage_failure_never_resubmit(self):
        self.begin()
        for args in [{}, {"prompt": " "}, {"prompt": 7}, {"prompt": "é" * 2049}, {"prompt": "ok", "leaseId": "forged"}]:
            self.assertFalse(self.invoke("lighting_request", args)["ok"])
        original = self.client.post
        def lose_reply(path, body):
            result = original(path, body)
            if path == "apply":
                raise OSError("private upstream sentinel")
            return result
        self.client.post = lose_reply
        failed = self.invoke("lighting_request", {"prompt": "Make a gentle wave"})
        self.assertFalse(failed["ok"])
        self.assertNotIn("sentinel", json.dumps(failed))
        self.assertFalse(self.invoke("lighting_request", {"prompt": "Make a gentle wave"})["ok"])
        self.assertEqual([p for p, _ in self.client.calls].count("apply"), 1)
        self.assertTrue(self.invoke("lighting_state")["ok"])
        self.assertTrue(self.invoke("lighting_stop")["ok"])
        # A fresh message still has state/Stop even if the durable claim cannot be saved.
        self.session["HERMES_SESSION_MESSAGE_ID"] = "1234567891.000001"
        self.bridge.claim_event = lambda _: (_ for _ in ()).throw(OSError("disk failed"))
        self.begin("disk-failed")
        self.assertFalse(self.invoke("lighting_request", {"prompt": "Gentle wave"}, "disk-failed")["ok"])
        self.assertTrue(self.invoke("lighting_state", turn="disk-failed")["ok"])
        self.assertTrue(self.invoke("lighting_stop", turn="disk-failed")["ok"])
    def test_wholly_unseen_old_message_is_refused_before_receipt_or_network(self):
        self.wall_now += 121
        self.begin()
        self.assertEqual(self.claims, [], "an unseen old message must not claim authority")
        self.assertEqual(self.client.calls, [])
        for name in plugin.TOOLS:
            self.assertFalse(self.invoke(name, {"command": COMMAND} if name == "lighting_apply" else {})["ok"])
        self.assertEqual(self.client.calls, [])
    def test_trusted_timestamp_format_wall_clock_and_exact_age_boundaries(self):
        cases = [
            ("now", "1234567890.000001", 1234567890, True),
            ("old-boundary", "1234567770.000000", 1234567890, True),
            ("old-plus-microsecond", "1234567769.999999", 1234567890, False),
            ("future-boundary", "1234567920.000000", 1234567890, True),
            ("future-plus-microsecond", "1234567920.000001", 1234567890, False),
            ("fractional-old-boundary", "1234567770.500000", 1234567890.5, True),
            ("fractional-old-plus-microsecond", "1234567770.499999", 1234567890.5, False),
            ("fractional-future-boundary", "1234567920.500000", 1234567890.5, True),
            ("fractional-future-plus-microsecond", "1234567920.500001", 1234567890.5, False),
        ]
        malformed = [None, True, 1234567890, 1234567890.000001, [], {}, "", "1234567890",
                     "123456789.000001", "12345678900.000001", "1234567890.00000", "1234567890.0000001",
                     "+1234567890.000001", "-1234567890.000001", " 1234567890.000001", "1234567890.000001 ",
                     "1234567890.000001\n", "1.234567890000001e9", "NaN", "Infinity",
                     "１２３４５６７８９０.０００００１", "1234567890.٠٠٠٠٠١", "1" * 1000]
        cases.extend((f"malformed-{n}", message, 1234567890, False) for n, message in enumerate(malformed))
        invalid_clocks = [float("nan"), float("inf"), -float("inf"), None, True, "1234567890", 1e308]
        cases.extend((f"invalid-clock-{n}", SESSION["HERMES_SESSION_MESSAGE_ID"], wall, False)
                     for n, wall in enumerate(invalid_clocks))
        for label, message, wall, allowed in cases:
            with self.subTest(case=label):
                context = {**SESSION, "HERMES_SESSION_MESSAGE_ID": message}
                client, claims = FakeClient(), []
                bridge = plugin.LightingBridge(CONFIG, session_env=lambda k, d="": context.get(k, d),
                                               client=client, clock=lambda: self.now, wall_clock=lambda: wall,
                                               claim_event=lambda key: claims.append(key) or True)
                bridge.before_llm(session_id="session-one", turn_id="turn-one")
                self.assertEqual(len(claims), 1 if allowed else 0)
                self.assertEqual([p for p, _ in client.calls], ["lease"] if allowed else [])
                for name in plugin.TOOLS:
                    args = {"command": COMMAND} if name == "lighting_apply" else {}
                    result = bridge.around_tool(tool_name=name, args=args, session_id="session-one", turn_id="turn-one",
                                                next_call=lambda a: bridge.handle(name, a))
                    self.assertEqual(json.loads(result)["ok"], allowed and name != "lighting_request")
                self.assertEqual([p for p, _ in client.calls], ["lease", "state", "apply", "stop"] if allowed else [])
    def test_elapsed_message_cannot_refresh_via_continuation_new_runtime_or_restart(self):
        self.begin()
        self.wall_now += 121  # Keep the monotonic lease clock fixed: message freshness is independent.
        for name in plugin.TOOLS:
            result = self.invoke(name, {"command": COMMAND} if name == "lighting_apply" else {})
            self.assertFalse(result["ok"])
            self.assertIn("new Slack message", result["error"])
        self.begin("new-runtime-turn")
        self.session["HERMES_SESSION_ID"] = "new-runtime-session"
        for bridge in [self.bridge, plugin.LightingBridge(
                CONFIG, session_env=lambda k, d="": self.session.get(k, d), client=self.client,
                clock=lambda: self.now, wall_clock=lambda: self.wall_now,
                claim_event=lambda key: self.claims.append(key) or True)]:
            bridge.before_llm(session_id="new-runtime-session", turn_id="new-runtime-turn")
            for name in plugin.TOOLS:
                result = bridge.around_tool(tool_name=name, args={"command": COMMAND} if name == "lighting_apply" else {},
                                            session_id="new-runtime-session", turn_id="new-runtime-turn",
                                            next_call=lambda a: bridge.handle(name, a))
                self.assertFalse(json.loads(result)["ok"])
        self.assertEqual(len(self.claims), 1)
        self.assertEqual([p for p, _ in self.client.calls], ["lease"])
        # Only a new Slack message timestamp can become fresh authority.
        self.session["HERMES_SESSION_ID"] = "session-one"
        self.session["HERMES_SESSION_MESSAGE_ID"] = "1234568011.000001"
        self.begin("new-human-message")
        self.assertTrue(self.invoke("lighting_apply", {"command": COMMAND}, "new-human-message")["ok"])
    def test_lease_captured_once_before_inference_and_never_exposed(self):
        self.begin(); self.begin()
        result = self.invoke("lighting_state")
        self.assertTrue(result["ok"])
        self.assertNotIn("opaque-lease", json.dumps(result))
        self.assertEqual([p for p, _ in self.client.calls], ["lease", "state"])
        self.assertEqual(self.client.calls[0][1]["identity"]["turnId"],
                         "96670485eaf8348536200f322b86f7fdd2e84c38f2d0042f116f0440ca00cfa9",
                         "freshness must not normalize the existing timestamp identity token")
        command = {"kind": "set_lights", "fixtureIds": ["w1"], "brightness": 30}
        self.assertTrue(self.invoke("lighting_apply", {"command": command})["ok"])
        self.assertFalse(self.invoke("lighting_apply", {"command": command})["ok"])
        self.begin()
        self.assertEqual([p for p, _ in self.client.calls].count("lease"), 1)
        sent = self.client.calls[-1][1]
        self.assertEqual(sent["identity"]["userId"], USER)
        self.assertEqual(sent["leaseId"], "opaque-lease")
    def test_replayed_slack_message_keeps_event_id_across_runtime_turns_and_sessions(self):
        self.begin()
        first = self.client.calls[0][1]["identity"]["turnId"]
        self.assertTrue(self.invoke("lighting_apply", {"command": COMMAND})["ok"])
        self.begin("retry-turn")
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND}, "retry-turn")["ok"])
        self.assertEqual([p for p, _ in self.client.calls].count("lease"), 1)
        # Reconstructing the gateway process must still present the SAME Slack event
        # to the server's replay ledger, even with a different Hermes session/turn.
        self.session["HERMES_SESSION_ID"] = "new-session"
        restarted = plugin.LightingBridge(CONFIG, session_env=lambda k, default="": self.session.get(k, default), client=self.client, wall_clock=lambda: self.wall_now, claim_event=lambda _: True)
        restarted.before_llm(turn_id="new-runtime-turn", session_id="new-session")
        self.assertEqual(self.client.calls[-1][1]["identity"]["turnId"], first)
    def test_stop_does_not_need_lease_and_consumes_local_authority(self):
        self.client.fail_lease = True
        self.begin()
        self.assertTrue(self.invoke("lighting_state")["ok"])
        self.assertTrue(self.invoke("lighting_stop")["ok"])
        self.assertNotIn("secret", json.dumps(self.invoke("lighting_apply", {"command": COMMAND})))
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND})["ok"])
    def test_failed_lease_expiry_and_wrong_turn_cannot_refresh(self):
        self.client.fail_lease = True
        self.begin(); self.client.fail_lease = False; self.begin()
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND})["ok"])
        self.assertEqual(len(self.client.calls), 1)
        self.session["HERMES_SESSION_MESSAGE_ID"] = "1234567890.000002"
        self.begin("turn-two")
        self.assertEqual(len(self.client.calls), 2)
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND}, "unknown-turn")["ok"])
        self.now += 121
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND}, "turn-two")["ok"])
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND}, "unknown-turn")["ok"])
    def test_foreign_identity_dm_cron_missing_metadata_and_disabled_deny(self):
        for field, value in [("HERMES_SESSION_PLATFORM", "api_server"),
                             ("HERMES_SESSION_SCOPE_ID", "T99999999"),
                             ("HERMES_SESSION_CHAT_ID", "C99999999"),
                             ("HERMES_SESSION_USER_ID", "U99999999"),
                             ("HERMES_SESSION_CHAT_TYPE", "dm"),
                             ("HERMES_CRON_SESSION", "1"),
                             ("HERMES_SESSION_MESSAGE_ID", "")]:
            with self.subTest(field=field):
                self.session = {**SESSION, field: value}
                self.begin()
                self.assertFalse(self.invoke("lighting_stop")["ok"])
        self.assertEqual(self.client.calls, [])
        disabled = plugin.LightingBridge({}, session_env=lambda k, default="": SESSION.get(k, default), client=self.client, wall_clock=lambda: self.wall_now)
        self.assertFalse(json.loads(disabled.handle("lighting_stop", {}))["ok"])
    def test_durable_receipt_blocks_replay_after_gateway_and_backend_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "receipts.db"
            receipts = plugin.EventReceipts(lambda: sqlite3.connect(db))
            first = plugin.LightingBridge(CONFIG, session_env=lambda k, d="": self.session.get(k, d),
                                          client=self.client, wall_clock=lambda: self.wall_now, claim_event=receipts.claim)
            first.before_llm(session_id="session-one", turn_id="first-runtime")
            self.assertEqual([p for p, _ in self.client.calls], ["lease"])
            # A fresh gateway and fresh backend client retain no in-memory state.
            restarted_client = FakeClient()
            restarted_store = plugin.EventReceipts(lambda: sqlite3.connect(db))
            restarted = plugin.LightingBridge(CONFIG, session_env=lambda k, d="": self.session.get(k, d),
                                              client=restarted_client, wall_clock=lambda: self.wall_now, claim_event=restarted_store.claim)
            restarted.before_llm(session_id="session-one", turn_id="retry-runtime")
            self.assertEqual(restarted_client.calls, [])
            result = restarted.around_tool(tool_name="lighting_apply", args={"command": COMMAND},
                                           session_id="session-one", turn_id="retry-runtime",
                                           next_call=lambda a: restarted.handle("lighting_apply", a))
            self.assertFalse(json.loads(result)["ok"])
            self.session["HERMES_SESSION_MESSAGE_ID"] = "1234567890.000002"
            restarted.before_llm(session_id="session-one", turn_id="fresh-human-message")
            self.assertEqual([p for p, _ in restarted_client.calls], ["lease"])
    def test_receipt_storage_failure_blocks_apply_but_not_stop(self):
        def broken(_): raise OSError("private filesystem detail")
        self.bridge = plugin.LightingBridge(CONFIG, session_env=lambda k, d="": self.session.get(k, d),
                                            client=self.client, wall_clock=lambda: self.wall_now, claim_event=broken)
        self.begin()
        self.assertEqual(self.client.calls, [])
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND})["ok"])
        self.assertTrue(self.invoke("lighting_state")["ok"])
        self.assertTrue(self.invoke("lighting_stop")["ok"])
    def test_argument_identity_or_arbitrary_commands_are_not_forwarded(self):
        self.begin()
        self.assertFalse(self.invoke("lighting_state", {"identity": {"userId": "admin"}})["ok"])
        self.assertFalse(self.invoke("lighting_apply", {"command": {"kind": "arm_lasers"}})["ok"])
        self.assertEqual([p for p, _ in self.client.calls], ["lease"])
    def test_context_does_not_leak_after_call_or_into_other_thread(self):
        self.begin()
        def nested(args):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                other = pool.submit(self.bridge.handle, "lighting_stop", {}).result()
            self.assertFalse(json.loads(other)["ok"])
            return self.bridge.handle("lighting_state", args)
        result = self.bridge.around_tool(tool_name="lighting_state", args={}, turn_id="turn-one", session_id="session-one", next_call=nested)
        self.assertTrue(json.loads(result)["ok"])
        self.assertFalse(json.loads(self.bridge.handle("lighting_stop", {}))["ok"])
    def test_wrong_actor_cannot_reuse_turn_and_nonlighting_tools_unchanged(self):
        self.begin()
        self.session["HERMES_SESSION_USER_ID"] = "U07654321"
        self.assertFalse(self.invoke("lighting_apply", {"command": COMMAND})["ok"])
        self.assertEqual(self.bridge.around_tool(tool_name="clarify", args={"x": 1}, next_call=lambda args: args), {"x": 1})
    def test_transport_rejects_unsafe_endpoints_and_redirects(self):
        for url in ["http://10.10.229.6:8787", "https://u:p@example.test", "https://example.test/path", "https://example.test?x=1", "https://example.test:bad"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                plugin.Client(url, CONFIG["LIGHTESOTA_GISKARD_TOKEN"])
        self.assertIsNone(plugin.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.test"))
    def test_register_exposes_only_four_narrow_tools_and_two_middlewares(self):
        class Context:
            def __init__(self): self.tools=[]; self.middleware=[]
            def register_tool(self, **kwargs): self.tools.append(kwargs)
            def register_middleware(self, kind, fn): self.middleware.append(kind)
        ctx = Context()
        plugin.register(ctx)
        self.assertEqual({t["name"] for t in ctx.tools}, {"lighting_state", "lighting_apply", "lighting_stop", "lighting_request"})
        manifest_tools = {line.strip()[2:] for line in (ROOT / "plugin.yaml").read_text().splitlines() if line.strip().startswith("- lighting_")}
        self.assertEqual(manifest_tools, {t["name"] for t in ctx.tools})
        self.assertEqual(ctx.middleware, ["llm_request", "tool_execution"])
        for t in ctx.tools:
            self.assertNotIn("identity", json.dumps(t["schema"]))
            self.assertNotIn("leaseId", json.dumps(t["schema"]))

    def test_channel_config_validation_fails_closed_on_empty_or_malformed(self):
        too_many = ",".join(f"C{i:04d}" for i in range(101))
        bad_values = [
            None, "", "   ", "C1", "C" + "A" * 32, "D01234567", "G01234567",
            "c01234567", "C01234567,", ",C01234567", "C01234567,*", "*,*", too_many,
        ]
        for bad in bad_values:
            with self.subTest(channel=bad):
                cfg = dict(CONFIG)
                if bad is None:
                    cfg.pop("LIGHTESOTA_GISKARD_CHANNEL_ID", None)
                else:
                    cfg["LIGHTESOTA_GISKARD_CHANNEL_ID"] = bad
                lookups = []
                bridge = plugin.LightingBridge(
                    cfg, session_env=lambda k, d="": self.session.get(k, d),
                    client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now,
                    claim_event=lambda _: True, channel_info_lookup=lambda c: lookups.append(c),
                )
                self.assertFalse(bridge.enabled)
                bridge.before_llm(turn_id="turn-one", session_id="session-one")
                result = json.loads(bridge.around_tool(
                    tool_name="lighting_state", args={}, turn_id="turn-one", session_id="session-one",
                    next_call=lambda a: bridge.handle("lighting_state", a),
                ))
                self.assertFalse(result["ok"])
                self.assertEqual(lookups, [])
        self.assertEqual(self.client.calls, [])

    def test_comma_separated_channels_use_live_chat_id_without_slack_lookup(self):
        second = "C09876543"
        cfg = {**CONFIG, "LIGHTESOTA_GISKARD_CHANNEL_ID": f"{CHANNEL}, {second}"}
        lookups = []
        bridge = plugin.LightingBridge(
            cfg, session_env=lambda k, d="": self.session.get(k, d),
            client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now,
            claim_event=lambda key: self.claims.append(key) or True,
            channel_info_lookup=lambda cid: lookups.append(cid) or {"ok": True},
        )
        self.assertTrue(bridge.enabled)
        self.assertFalse(bridge.channel_wildcard)
        self.session["HERMES_SESSION_CHAT_ID"] = second
        bridge.before_llm(turn_id="turn-one", session_id="session-one")
        res = json.loads(bridge.around_tool(
            tool_name="lighting_state", args={}, turn_id="turn-one", session_id="session-one",
            next_call=lambda a: bridge.handle("lighting_state", a),
        ))
        self.assertTrue(res["ok"])
        self.assertEqual(lookups, [], "explicit allowlist must not call conversations.info")
        expected_digest = hashlib.sha256(
            json.dumps([TEAM, second, USER, self.session["HERMES_SESSION_MESSAGE_ID"]]).encode()
        ).hexdigest()
        sent_identity = self.client.calls[-1][1]["identity"]
        self.assertEqual(sent_identity["channelId"], second)
        self.assertEqual(sent_identity["turnId"], expected_digest)
        # Unlisted and non-C channels remain denied.
        for denied_chat in ("C05555555", "D01234567", "G01234567", "*"):
            self.session["HERMES_SESSION_CHAT_ID"] = denied_chat
            denied_res = json.loads(bridge.around_tool(
                tool_name="lighting_state", args={}, turn_id="turn-one", session_id="session-one",
                next_call=lambda a: bridge.handle("lighting_state", a),
            ))
            self.assertFalse(denied_res["ok"], denied_chat)
        self.assertEqual(lookups, [])

    def test_wildcard_allows_internal_channels_rejects_external_and_caches_with_ttl(self):
        cfg = {**CONFIG, "LIGHTESOTA_GISKARD_CHANNEL_ID": "*"}
        channel_info = {
            "C0PUB1234": {"ok": True, "channel": {"id": "C0PUB1234", "is_channel": True, "is_group": False, "is_ext_shared": False, "is_shared": False, "is_im": False, "is_mpim": False}},
            "C0PRV1234": {"ok": True, "channel": {"id": "C0PRV1234", "is_channel": False, "is_group": True, "is_private": True, "is_ext_shared": False, "is_shared": False, "is_im": False, "is_mpim": False}},
            "C0EXT1234": {"ok": True, "channel": {"id": "C0EXT1234", "is_channel": True, "is_ext_shared": True, "is_shared": True, "is_im": False, "is_mpim": False}},
            "C0SHR1234": {"ok": True, "channel": {"id": "C0SHR1234", "is_channel": True, "is_ext_shared": False, "is_shared": True, "is_im": False, "is_mpim": False}},
            "C0PND1234": {"ok": True, "channel": {"id": "C0PND1234", "is_channel": True, "is_pending_ext_shared": True, "is_ext_shared": False, "is_shared": False, "is_im": False, "is_mpim": False}},
            "C0IM12345": {"ok": True, "channel": {"id": "C0IM12345", "is_channel": True, "is_im": True, "is_mpim": False}},
            "C0MPM1234": {"ok": True, "channel": {"id": "C0MPM1234", "is_group": True, "is_im": False, "is_mpim": True}},
            "C0BAD1234": {"ok": True, "channel": {"id": "C0BAD1234", "is_channel": False, "is_group": False}},
            "C0MIS1234": {"ok": True, "channel": {"id": "C0OTHER99", "is_channel": True, "is_ext_shared": False, "is_shared": False}},
            "C0FLG1234": {"ok": True, "channel": {"id": "C0FLG1234", "is_channel": True, "is_ext_shared": None}},
            "C0ERR1234": {"ok": False, "error": "channel_not_found"},
        }
        lookups = []
        def lookup(cid):
            lookups.append(cid)
            if cid == "C0EXC1234":
                raise OSError("slack unreachable")
            return channel_info[cid]

        bridge = plugin.LightingBridge(
            cfg, session_env=lambda k, d="": self.session.get(k, d),
            client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now,
            claim_event=lambda key: self.claims.append(key) or True,
            channel_info_lookup=lookup,
        )
        self.assertTrue(bridge.enabled)
        self.assertTrue(bridge.channel_wildcard)

        # Public and private internal channels succeed with live chat_id and cache across before_llm + tool calls.
        for idx, cid in enumerate(("C0PUB1234", "C0PRV1234")):
            self.session["HERMES_SESSION_CHAT_ID"] = cid
            self.session["HERMES_SESSION_MESSAGE_ID"] = f"1234567890.00000{idx + 1}"
            bridge.before_llm(turn_id=f"turn-{idx}", session_id="session-one")
            res = json.loads(bridge.around_tool(
                tool_name="lighting_apply", args={"command": COMMAND}, turn_id=f"turn-{idx}", session_id="session-one",
                next_call=lambda a: bridge.handle("lighting_apply", a),
            ))
            self.assertTrue(res["ok"], cid)
            expected_digest = hashlib.sha256(
                json.dumps([TEAM, cid, USER, self.session["HERMES_SESSION_MESSAGE_ID"]]).encode()
            ).hexdigest()
            self.assertEqual(self.client.calls[-1][1]["identity"]["channelId"], cid)
            self.assertEqual(self.client.calls[-1][1]["identity"]["turnId"], expected_digest)
        self.assertEqual(lookups, ["C0PUB1234", "C0PRV1234"])

        # External/shared/IM/MPIM/malformed/error channels fail closed.
        for cid in ("C0EXT1234", "C0SHR1234", "C0PND1234", "C0IM12345", "C0MPM1234",
                    "C0BAD1234", "C0MIS1234", "C0FLG1234", "C0ERR1234", "C0EXC1234"):
            with self.subTest(denied_channel=cid):
                self.session["HERMES_SESSION_CHAT_ID"] = cid
                before_calls = len(self.client.calls)
                bridge.before_llm(turn_id="turn-denied", session_id="session-one")
                res = json.loads(bridge.around_tool(
                    tool_name="lighting_state", args={}, turn_id="turn-denied", session_id="session-one",
                    next_call=lambda a: bridge.handle("lighting_state", a),
                ))
                self.assertFalse(res["ok"])
                self.assertEqual(len(self.client.calls), before_calls)

        # Definitive deny (C0EXT1234) is cached within TTL; transient error (C0ERR1234) is not cached.
        self.assertEqual(lookups.count("C0EXT1234"), 1)
        self.assertEqual(lookups.count("C0ERR1234"), 2)
        channel_info["C0ERR1234"] = {"ok": True, "channel": {"id": "C0ERR1234", "is_channel": True, "is_ext_shared": False, "is_shared": False, "is_im": False, "is_mpim": False}}
        self.session["HERMES_SESSION_CHAT_ID"] = "C0ERR1234"
        self.assertTrue(json.loads(bridge.around_tool(
            tool_name="lighting_state", args={}, turn_id="turn-recover", session_id="session-one",
            next_call=lambda a: bridge.handle("lighting_state", a),
        ))["ok"])

        # Stale messages, non-C IDs, and foreign actors never trigger conversations.info.
        before_lookups = len(lookups)
        for field, value in [("HERMES_SESSION_CHAT_ID", "D01234567"), ("HERMES_SESSION_CHAT_ID", "*"),
                             ("HERMES_SESSION_SCOPE_ID", "T99999999"), ("HERMES_SESSION_USER_ID", "U99999999"),
                             ("HERMES_SESSION_CHAT_TYPE", "dm"), ("HERMES_CRON_SESSION", "1"),
                             ("HERMES_SESSION_MESSAGE_ID", "1234567000.000001")]:
            self.session = {**SESSION, "HERMES_SESSION_CHAT_ID": "C0NEVER99", field: value}
            bridge.before_llm(turn_id="turn-blocked", session_id="session-one")
        self.assertEqual(len(lookups), before_lookups)

        # After TTL (600s) expires, cached allow is re-queried and reflects updated external status.
        self.session = {**SESSION, "HERMES_SESSION_CHAT_ID": "C0PUB1234"}
        channel_info["C0PUB1234"] = {"ok": True, "channel": {"id": "C0PUB1234", "is_channel": True, "is_ext_shared": True, "is_shared": True}}
        self.now += plugin.CHANNEL_INFO_TTL
        res_after_ttl = json.loads(bridge.around_tool(
            tool_name="lighting_state", args={}, turn_id="turn-after-ttl", session_id="session-one",
            next_call=lambda a: bridge.handle("lighting_state", a),
        ))
        self.assertFalse(res_after_ttl["ok"])
        self.assertEqual(lookups.count("C0PUB1234"), 2)

    def test_slack_conversations_info_http_opener_and_secret_scope_resolution(self):
        requests_seen = []
        payload = json.dumps({"ok": True, "channel": {"id": "C0HTTP123", "is_channel": True, "is_ext_shared": False, "is_shared": False, "is_im": False, "is_mpim": False}}).encode()
        class FakeOpener:
            def open(self, req, timeout=None):
                requests_seen.append((req.full_url, req.get_method(), req.get_header("Authorization"), timeout))
                return io.BytesIO(payload)
        cfg = {**CONFIG, "LIGHTESOTA_GISKARD_CHANNEL_ID": "*"}
        self.session["HERMES_SESSION_CHAT_ID"] = "C0HTTP123"
        bridge = plugin.LightingBridge(
            cfg, session_env=lambda k, d="": self.session.get(k, d),
            client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now,
            claim_event=lambda _: True, slack_opener=FakeOpener(),
            slack_token_provider=lambda: "xoxb-test-token",
        )
        res = json.loads(bridge.around_tool(
            tool_name="lighting_state", args={}, turn_id="turn-http", session_id="session-one",
            next_call=lambda a: bridge.handle("lighting_state", a),
        ))
        self.assertTrue(res["ok"])
        self.assertEqual(requests_seen, [("https://slack.com/api/conversations.info?channel=C0HTTP123", "GET", "Bearer xoxb-test-token", 5)])

        # Missing/whitespace token or oversized response fails closed without allowing access.
        self.assertIsNone(plugin.fetch_slack_channel_info("C0HTTP123", token_provider=lambda: "", opener=FakeOpener()))
        self.assertIsNone(plugin.fetch_slack_channel_info("C0HTTP123", token_provider=lambda: "xoxb bad", opener=FakeOpener()))
        class OversizedOpener:
            def open(self, req, timeout=None):
                return io.BytesIO(b"x" * (plugin.MAX_BODY + 1))
        self.assertIsNone(plugin.fetch_slack_channel_info("C0HTTP123", token_provider=lambda: "xoxb-ok", opener=OversizedOpener()))

        # slack_bot_token() uses agent.secret_scope when available, fails closed on scope error, and falls back to os.environ when absent.
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-from-env"}, clear=False):
            with mock.patch.dict(sys.modules, {"agent": None, "agent.secret_scope": None}):
                self.assertEqual(plugin.slack_bot_token(), "xoxb-from-env")
            fake_agent = types.ModuleType("agent")
            fake_scope = types.ModuleType("agent.secret_scope")
            fake_scope.get_secret = lambda name, default="": "xoxb-from-scope" if name == "SLACK_BOT_TOKEN" else default
            fake_agent.secret_scope = fake_scope
            with mock.patch.dict(sys.modules, {"agent": fake_agent, "agent.secret_scope": fake_scope}):
                self.assertEqual(plugin.slack_bot_token(), "xoxb-from-scope")
            fake_scope.get_secret = lambda name, default="": (_ for _ in ()).throw(RuntimeError("unscoped"))
            with mock.patch.dict(sys.modules, {"agent": fake_agent, "agent.secret_scope": fake_scope}):
                self.assertEqual(plugin.slack_bot_token(), "")

    def test_optional_relay_channel_override_enforces_live_channel_and_forwards_relay_id(self):
        # Malformed LIGHTESOTA_GISKARD_RELAY_CHANNEL_ID fails closed.
        for bad in ("*", "D01234567", "C1", "C0123,C0456"):
            bad_bridge = plugin.LightingBridge(
                {**CONFIG, "LIGHTESOTA_GISKARD_CHANNEL_ID": "*", "LIGHTESOTA_GISKARD_RELAY_CHANNEL_ID": bad},
                session_env=lambda k, d="": self.session.get(k, d),
                client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now,
                claim_event=lambda key: True,
            )
            self.assertFalse(bad_bridge.enabled, bad)

        # Valid LIGHTESOTA_GISKARD_RELAY_CHANNEL_ID validates live chat_id (including internal-only gate),
        # hashes live chat_id into turnId, and forwards relay channelId outbound.
        cfg = {
            **CONFIG,
            "LIGHTESOTA_GISKARD_CHANNEL_ID": "*",
            "LIGHTESOTA_GISKARD_RELAY_CHANNEL_ID": CHANNEL,
        }
        lookups = []
        def lookup(cid):
            lookups.append(cid)
            if cid == "C0ENG9999":
                return {"ok": True, "channel": {"id": cid, "is_channel": True, "is_ext_shared": False, "is_shared": False, "is_im": False, "is_mpim": False}}
            return {"ok": True, "channel": {"id": cid, "is_channel": True, "is_ext_shared": True, "is_shared": True, "is_im": False, "is_mpim": False}}

        bridge = plugin.LightingBridge(
            cfg, session_env=lambda k, d="": self.session.get(k, d),
            client=self.client, clock=lambda: self.now, wall_clock=lambda: self.wall_now,
            claim_event=lambda key: self.claims.append(key) or True,
            channel_info_lookup=lookup,
        )
        self.assertTrue(bridge.enabled)
        self.session["HERMES_SESSION_CHAT_ID"] = "C0ENG9999"
        bridge.before_llm(turn_id="turn-relay", session_id="session-one")
        res = json.loads(bridge.around_tool(
            tool_name="lighting_apply", args={"command": COMMAND}, turn_id="turn-relay", session_id="session-one",
            next_call=lambda a: bridge.handle("lighting_apply", a),
        ))
        self.assertTrue(res["ok"])
        expected_digest = hashlib.sha256(
            json.dumps([TEAM, "C0ENG9999", USER, self.session["HERMES_SESSION_MESSAGE_ID"]]).encode()
        ).hexdigest()
        sent = self.client.calls[-1][1]["identity"]
        self.assertEqual(sent["channelId"], CHANNEL)
        self.assertEqual(sent["turnId"], expected_digest)
        self.assertEqual(lookups, ["C0ENG9999"])

        # External Slack Connect channel is still rejected fail-closed even with relay override set.
        self.session["HERMES_SESSION_CHAT_ID"] = "C0EXT9999"
        denied = json.loads(bridge.around_tool(
            tool_name="lighting_state", args={}, turn_id="turn-ext", session_id="session-one",
            next_call=lambda a: bridge.handle("lighting_state", a),
        ))
        self.assertFalse(denied["ok"])


if __name__ == "__main__":
    unittest.main()
