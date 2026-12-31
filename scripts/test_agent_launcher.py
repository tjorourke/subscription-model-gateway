"""Tests for agent-launcher (formerly agent-loop): Claude profile discovery, headroom routing and failover.

Standalone and offline: a temporary HOME, stub binaries, no real configs and no
live servers (the only listener is a local http.server on 127.0.0.1).
Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone

PATH = os.environ.get("AGENT_LOOP_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent-launcher")
PERSONAL = "11111111-1111-4111-8111-111111111111"
WORK = "22222222-2222-4222-8222-222222222222"


def load():
    loader = importlib.machinery.SourceFileLoader("agent_loop_under_test", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def usage(uuid, s=None, w=None, s_state="ok", w_state="ok", s_reset=None, w_reset=None):
    def win(p, st, r):
        return None if p is None else {"percent": p, "state": st, "resetsAt": r}
    return {"accountUuid": uuid, "session": win(s, s_state, s_reset), "week": win(w, w_state, w_reset)}


class Base(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))
        for var in ("AGENT_LOOP_AGENTIC_SPEND_URL", "AGENT_LOOP_SPEND_URL", "AGENT_LOOP_GATEWAY_URL",
                    "AGENT_LOOP_GATEWAY_CONFIG", "AGENT_LOOP_OPENCODE_MODEL",
                    "AGENT_LOOP_NOTIFY_BOT", "AGENT_LOOP_NOTIFY_ACCOUNT", "AGENT_LAUNCHER_NOTIFY_BOT",
                    "AGENT_LAUNCHER_NOTIFY_ACCOUNT", "AGENT_LOOP_JOBS_DIR", "AGENT_LOOP_BROKER_URL",
                    "AGENT_LOOP_BROKER_TOKENS", "AGENT_LOOP_CALLER", "AGENT_LAUNCHER_CALLER"):
            os.environ.pop(var, None)
        os.environ["AGENT_LOOP_CONFIG"] = os.path.join(tempfile.gettempdir(), "agent-loop-no-such-config.env")
        self.mod = load()
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.mod.HOME = self.home
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("AGENT_LOOP_CLAUDE_PROFILE", None)
        self.spend = None
        self.mod.fetch_spend = lambda: self.spend

    def signin(self, dirname, uuid, org="claude_max"):
        d = os.path.join(self.home, dirname)
        os.makedirs(d, exist_ok=True)
        meta = os.path.join(self.home, ".claude.json") if dirname == ".claude" else os.path.join(d, ".claude.json")
        with open(meta, "w") as fh:
            json.dump({"oauthAccount": {"accountUuid": uuid, "emailAddress": "x@example.com",
                                        "organizationType": org}}, fh)
        return d

    def two_profiles(self):
        self.signin(".claude", PERSONAL)
        self.signin(".claude-work", WORK, "claude_team")

    def args(self, profile="personal", prefer=None, claude_profile=None):
        return argparse.Namespace(profile=profile, prefer=prefer, claude_profile=claude_profile)

    def plan(self, **kw):
        a = self.args(**kw)
        return self.mod.expand_claude_order(self.mod.provider_order(a), self.mod.claude_override(a))


class Discovery(Base):
    def test_metadata_identifies_account_not_dir_name(self):
        # the default ~/.claude holds the work account
        self.signin(".claude", WORK, "claude_team")
        ps = self.mod.discover_claude_profiles()
        self.assertEqual([p["kind"] for p in ps], ["work"])

    def test_duplicate_account_keeps_default_dir(self):
        self.signin(".claude", PERSONAL)
        self.signin(".claude-personal", PERSONAL)
        ps = self.mod.discover_claude_profiles()
        self.assertEqual([p["dir"] for p in ps], [os.path.join(self.home, ".claude")])

    def test_unsigned_dir_skipped(self):
        self.signin(".claude", PERSONAL)
        os.makedirs(os.path.join(self.home, ".claude-work"))
        with open(os.path.join(self.home, ".claude-work", ".claude.json"), "w") as fh:
            json.dump({"oauthAccount": {}}, fh)
        self.assertEqual(len(self.mod.discover_claude_profiles()), 1)

    def test_default_dir_strips_config_dir_others_set_it(self):
        self.two_profiles()
        by_kind = {p["kind"]: p for p in self.mod.discover_claude_profiles()}
        self.assertIsNone(by_kind["personal"]["env"]["CLAUDE_CONFIG_DIR"])
        self.assertIn("CLAUDE_CONFIG_DIR", by_kind["personal"]["env"])
        self.assertEqual(by_kind["work"]["env"]["CLAUDE_CONFIG_DIR"], os.path.join(self.home, ".claude-work"))

    def test_unknown_account_falls_back_to_org_type_then_dir_name(self):
        self.signin(".claude-work", PERSONAL, "mystery")
        self.assertEqual(self.mod.discover_claude_profiles()[0]["kind"], "work")
        self.signin(".claude-other", WORK, "mystery")
        kinds = {os.path.basename(p["dir"]): p["kind"] for p in self.mod.discover_claude_profiles()}
        self.assertEqual(kinds, {".claude-other": "unknown", ".claude-work": "work"})

    def test_kind_from_org_type(self):
        for org, kind in (("claude_max", "personal"), ("claude_pro", "personal"),
                          ("claude_team", "work"), ("claude_enterprise", "work")):
            self.assertEqual(self.mod.claude_account_kind(org, ".claude-x"), kind)

    def test_discovers_every_claude_dash_dir_sorted(self):
        self.signin(".claude", PERSONAL)
        self.signin(".claude-work", WORK, "claude_team")
        third = "33333333-3333-4333-8333-333333333333"
        self.signin(".claude-secondary", third)
        with open(os.path.join(self.home, ".claude-notes"), "w") as fh:  # a file, not a profile
            fh.write("x")
        ps = self.mod.discover_claude_profiles()
        self.assertEqual([os.path.basename(p["dir"]) for p in ps],
                         [".claude", ".claude-secondary", ".claude-work"])
        self.assertEqual(len({p["label"] for p in ps}), 3)
        self.assertIn("secondary", [p["label"] for p in ps])
        self.assertIn("work", [p["label"] for p in ps])

    def test_labels_unique_when_kinds_collide(self):
        self.signin(".claude", PERSONAL)
        self.signin(".claude-personal", WORK, "claude_max")
        labels = [p["label"] for p in self.mod.discover_claude_profiles()]
        self.assertEqual(len(set(labels)), 2)

    def test_default_label_when_kind_unknown(self):
        self.signin(".claude", PERSONAL, "mystery")
        self.assertEqual(self.mod.discover_claude_profiles()[0]["label"], "default")

    def test_no_hard_coded_accounts(self):
        self.assertFalse(hasattr(self.mod, "KNOWN_ACCOUNTS"))

    def test_no_profiles_behaves_as_before(self):
        plan = self.plan()
        self.assertEqual(plan["order"], ["claude", "codex", "opencode"])
        self.assertEqual(plan["profiles"], {})

    def test_user_set_config_dir_not_expanded(self):
        self.two_profiles()
        os.environ["CLAUDE_CONFIG_DIR"] = "/somewhere"
        self.assertEqual(self.plan()["order"], ["claude", "codex", "opencode"])


class Headroom(Base):
    def test_lower_utilisation_first(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 80, 10), usage(WORK, 20, 30)]}
        self.assertEqual(self.plan()["order"],
                         ["claude[work]", "claude[personal]", "codex", "opencode"])

    def test_max_of_windows_used(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 5, 90), usage(WORK, 50, 40)]}
        self.assertEqual(self.plan()["order"][0], "claude[work]")

    def test_reset_windows_count_as_zero(self):
        self.two_profiles()
        past = time.time() - 60
        self.spend = {"maxUsage": [
            usage(PERSONAL, 99, 99, s_state="reset", w_reset=past),
            usage(WORK, 10, 20),
        ]}
        u = self.mod.claude_usage(PERSONAL, self.spend)
        self.assertEqual(u["util"], 0.0)
        self.assertEqual(u["headroom"], 100.0)
        self.assertEqual(self.plan()["order"][0], "claude[personal]")

    def test_unknown_after_known(self):
        self.two_profiles()  # personal (default, first) unknown, work known
        self.spend = {"maxUsage": [usage(WORK, 70, 70)]}
        self.assertEqual(self.plan()["order"][:2], ["claude[work]", "claude[personal]"])

    def test_ties_keep_discovery_order(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 10, 10), usage(WORK, 10, 10)]}
        self.assertEqual(self.plan()["order"][:2], ["claude[personal]", "claude[work]"])

    def test_offline_keeps_discovery_order_and_does_not_crash(self):
        self.two_profiles()
        self.spend = None
        plan = self.plan()
        self.assertEqual(plan["order"], ["claude[personal]", "claude[work]", "codex", "opencode"])
        self.assertEqual(plan["ranked"][0]["usage"]["source"], "offline")

    def test_real_fetch_never_raises(self):
        mod = load()
        mod.SPEND_URL = f"http://127.0.0.1:{unused_port()}"
        self.assertIsNone(mod.fetch_spend())

    def test_spend_disabled_by_default_makes_no_network_call(self):
        mod = load()
        self.assertEqual(mod.SPEND_URL, "")

        def boom(*a, **k):
            raise AssertionError("network call with spend disabled")
        mod.urllib.request.urlopen = boom
        self.assertIsNone(mod.fetch_spend())

    def test_spend_env_names(self):
        for var, value in (("AGENT_LOOP_AGENTIC_SPEND_URL", "http://127.0.0.1:1/"),
                           ("AGENT_LOOP_SPEND_URL", "http://127.0.0.1:2")):
            os.environ.pop("AGENT_LOOP_AGENTIC_SPEND_URL", None)
            os.environ.pop("AGENT_LOOP_SPEND_URL", None)
            os.environ[var] = value
            self.assertEqual(load().SPEND_URL, value.rstrip("/"))
        os.environ["AGENT_LOOP_AGENTIC_SPEND_URL"] = ""
        self.assertEqual(load().SPEND_URL, "")

    def test_ranking_from_local_spend_server(self):
        payload = json.dumps({"maxUsage": [usage(PERSONAL, 80, 10), usage(WORK, 20, 30)]}).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = payload if self.path == "/api/usage" else b"{}"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.two_profiles()
        mod = load()
        mod.HOME = self.home
        mod.SPEND_URL = f"http://127.0.0.1:{server.server_address[1]}"
        plan = mod.expand_claude_order(["claude", "codex", "opencode"])
        self.assertEqual(plan["order"], ["claude[work]", "claude[personal]", "codex", "opencode"])
        self.assertEqual(plan["ranked"][0]["usage"]["source"], "agentic-spend")

    def test_unset_and_unreachable_spend_fall_back_to_discovery_order(self):
        self.two_profiles()
        for url in ("", f"http://127.0.0.1:{unused_port()}"):
            mod = load()
            mod.HOME = self.home
            mod.SPEND_URL = url
            plan = mod.expand_claude_order(["claude", "codex", "opencode"])
            self.assertEqual(plan["order"], ["claude[personal]", "claude[work]", "codex", "opencode"])
            self.assertIsNone(plan["spend"])
            self.assertEqual(plan["ranked"][0]["usage"]["source"], "offline")

    def test_local_cache_ranks_when_spend_unset(self):
        self.two_profiles()
        d = os.path.join(self.home, ".claude", "cc-usage-live")
        os.makedirs(d)
        with open(os.path.join(d, f"{PERSONAL}.json"), "w") as fh:
            json.dump({"fiveHourPercent": 90, "writtenAt": datetime.now(timezone.utc).isoformat()}, fh)
        with open(os.path.join(d, f"{WORK}.json"), "w") as fh:
            json.dump({"fiveHourPercent": 10, "writtenAt": datetime.now(timezone.utc).isoformat()}, fh)
        self.assertEqual(self.plan()["order"][:2], ["claude[work]", "claude[personal]"])

    def test_bad_payload_shapes_do_not_crash(self):
        self.two_profiles()
        for bad in ({"maxUsage": "x"}, {"maxUsage": [None, 3, {"accountUuid": PERSONAL, "session": "no"}]}, {}):
            self.spend = bad
            self.assertEqual(self.plan()["order"][:2], ["claude[personal]", "claude[work]"])


class LocalCache(Base):
    def write_cache(self, uuid, age_s, five=None, seven=None, five_reset=None, seven_reset=None):
        d = os.path.join(self.home, ".claude", "cc-usage-live")
        os.makedirs(d, exist_ok=True)
        written = datetime.fromtimestamp(time.time() - age_s, timezone.utc).isoformat()
        with open(os.path.join(d, f"{uuid}.json"), "w") as fh:
            json.dump({"accountUuid": uuid, "fiveHourPercent": five, "sevenDayPercent": seven,
                       "fiveHourResetsAt": five_reset, "sevenDayResetsAt": seven_reset,
                       "writtenAt": written}, fh)

    def test_recent_cache_used_when_spend_has_no_reading(self):
        self.signin(".claude", PERSONAL)
        self.spend = {"maxUsage": []}
        self.write_cache(PERSONAL, 3600, five=40, seven=15, seven_reset=time.time() + 86400)
        u = self.mod.claude_usage(PERSONAL, self.spend)
        self.assertEqual((u["source"], u["util"]), ("local cache", 40.0))

    def test_stale_cache_ignored(self):
        self.signin(".claude", PERSONAL)
        self.write_cache(PERSONAL, 8 * 86400, five=90, seven=90)
        u = self.mod.claude_usage(PERSONAL, None)
        self.assertIsNone(u["util"])
        self.assertEqual(u["source"], "offline")

    def test_window_past_reset_ignored_in_cache(self):
        self.signin(".claude", PERSONAL)
        self.write_cache(PERSONAL, 3600, five=95, seven=15, five_reset=time.time() - 10,
                         seven_reset=time.time() + 86400)
        self.assertEqual(self.mod.claude_usage(PERSONAL, None)["util"], 15.0)

    def test_five_hour_reading_older_than_five_hours_ignored(self):
        self.signin(".claude", PERSONAL)
        self.write_cache(PERSONAL, 6 * 3600, five=95, seven=None)
        self.assertIsNone(self.mod.claude_usage(PERSONAL, None)["util"])

    def test_spend_wins_over_cache(self):
        self.signin(".claude", PERSONAL)
        self.write_cache(PERSONAL, 60, five=90, seven=90)
        self.spend = {"maxUsage": [usage(PERSONAL, 5, 5)]}
        u = self.mod.claude_usage(PERSONAL, self.spend)
        self.assertEqual((u["source"], u["util"]), ("agentic-spend", 5.0))


class Chain(Base):
    def test_profiles_consecutive_before_other_providers(self):
        self.two_profiles()
        self.assertEqual(self.plan(profile="personal")["order"],
                         ["claude[personal]", "claude[work]", "codex", "opencode"])
        self.assertEqual(self.plan(profile="work")["order"],
                         ["claude[personal]", "claude[work]", "opencode", "codex"])

    def test_prefer_codex_first_then_claude_profiles(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 90, 90), usage(WORK, 1, 1)]}
        self.assertEqual(self.plan(prefer="codex")["order"],
                         ["codex", "claude[work]", "claude[personal]", "opencode"])

    def test_prefer_claude_keeps_claude_first(self):
        self.two_profiles()
        self.assertEqual(self.plan(prefer="claude")["order"][:2], ["claude[personal]", "claude[work]"])

    def test_manual_override_goes_first_other_follows(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 1, 1), usage(WORK, 90, 90)]}
        self.assertEqual(self.plan(claude_profile="work")["order"][:2], ["claude[work]", "claude[personal]"])

    def test_override_via_env(self):
        self.two_profiles()
        os.environ["AGENT_LOOP_CLAUDE_PROFILE"] = "work"
        self.assertEqual(self.plan()["order"][0], "claude[work]")

    def test_override_by_dir_suffix_and_dir_name(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 1, 1), usage(WORK, 90, 90)]}
        for name in ("work", ".claude-work", "claude-work", "WORK"):
            self.assertEqual(self.plan(claude_profile=name)["order"][0], "claude[work]", name)

    def test_override_by_custom_label(self):
        self.signin(".claude", PERSONAL)
        self.signin(".claude-secondary", WORK, "claude_team")
        plan = self.plan(claude_profile="secondary")
        self.assertEqual(plan["order"][:2], ["claude[secondary]", "claude[personal]"])
        os.environ["AGENT_LOOP_CLAUDE_PROFILE"] = "secondary"
        self.assertEqual(self.plan()["order"][0], "claude[secondary]")

    def test_override_missing_locally_is_a_clear_error(self):
        self.signin(".claude", PERSONAL)
        with self.assertRaises(SystemExit) as cm:
            self.plan(claude_profile="nonesuch")
        self.assertIn("personal", str(cm.exception))
        self.assertIn("nonesuch", str(cm.exception))

    def test_override_ignored_when_user_sets_config_dir(self):
        self.two_profiles()
        os.environ["CLAUDE_CONFIG_DIR"] = "/somewhere"
        self.assertEqual(self.plan(claude_profile="nonesuch")["order"], ["claude", "codex", "opencode"])

    def test_split_slot(self):
        self.assertEqual(self.mod.split_slot("claude[work]"), ("claude", "work"))
        self.assertEqual(self.mod.split_slot("codex"), ("codex", None))


class GatewayDefaults(Base):
    def test_gateway_default_is_local_proxy(self):
        # https when the local listener speaks TLS, http when it still speaks plain HTTP.
        self.assertIn(self.mod.GATEWAY_URL, ("https://127.0.0.1:18790", "http://127.0.0.1:18790"))
        self.assertEqual(self.mod.GATEWAY_URL, self.mod.local_gateway_url())

    def test_local_gateway_scheme_follows_the_listener(self):
        import http.server, threading
        srv = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.mod.LOCAL_GATEWAY = ("127.0.0.1", srv.server_address[1])
            self.assertEqual(self.mod.local_gateway_url(), "http://127.0.0.1:%d" % srv.server_address[1])
        finally:
            srv.shutdown()
            srv.server_close()
            self.mod.LOCAL_GATEWAY = ("127.0.0.1", 18790)

    def test_gateway_env_override(self):
        os.environ["AGENT_LOOP_GATEWAY_URL"] = "http://127.0.0.1:1234/"
        self.assertEqual(load().GATEWAY_URL, "http://127.0.0.1:1234")

    def test_gateway_config_env_and_no_personal_paths(self):
        os.environ["AGENT_LOOP_GATEWAY_CONFIG"] = "/tmp/x.yaml"
        self.assertEqual(load().GATEWAY_CONFIG_PATHS[0], "/tmp/x.yaml")
        for path in self.mod.GATEWAY_CONFIG_PATHS:
            self.assertIn(".config/agentgateway/run", path)

    def test_no_otlp_endpoint_without_env(self):
        for var in ("AGENT_LOOP_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"):
            os.environ.pop(var, None)
        self.assertIsNone(self.mod.discover_otlp_endpoint())

    def test_plan_preview_needs_notify_url(self):
        os.environ.pop("AGENT_LOOP_NOTIFY_URL", None)
        ok, detail = self.mod.post_plan_preview("plan", "s1", "high")
        self.assertFalse(ok)
        self.assertIn("AGENT_LOOP_NOTIFY_URL", detail)

    def test_opencode_provider_from_config(self):
        os.makedirs(os.path.join(self.home, ".config", "opencode"))
        cfg = os.path.join(self.home, ".config", "opencode", "opencode.json")
        with open(cfg, "w") as fh:
            json.dump({"provider": {"mygw": {"models": {"medium": {}}}}}, fh)
        self.mod.OPENCODE_CONFIG_PATHS = [cfg]
        self.mod.opencode_config = lambda: {"provider": {"mygw": {"models": {"medium": {}}}}}
        self.mod.opencode_cli_providers = lambda b, timeout=45.0: set()
        self.mod.OPENCODE_MODEL_ENV = None
        self.assertEqual(self.mod.resolve_opencode_model(None)[0], "mygw/medium")


class Subcommands(Base):
    def test_headroom_rewrites_to_tiers_and_status_to_jobs(self):
        for cmd in ("headroom", "tiers"):
            self.assertEqual(self.mod.rewrite_argv([cmd]), ["--tiers"])
        # extra words keep it an ordinary prompt
        self.assertEqual(self.mod.rewrite_argv(["status"]), ["--job-status="])
        job = "alj-20261229-101500-abc123"
        self.assertEqual(self.mod.rewrite_argv(["status", job]), ["--job-status=" + job])
        self.assertEqual(self.mod.rewrite_argv(["status", "please"]), ["status", "please"])
        self.assertEqual(self.mod.rewrite_argv(["status", "of", "the", "build"]),
                         ["status", "of", "the", "build"])


class RunChain(Base):
    """run_chain with a faked provider runner: env, failover, sessions, logging."""

    def run_chain(self, plan, results, meta=None, resume=False):
        calls = []

        def fake(argv, workdir, timeout, extra_env=None):
            calls.append((argv, dict(extra_env or {})))
            return results.pop(0)
        self.mod.run_provider = fake
        meta = {} if meta is None else meta
        bins = {"claude": "/bin/claude", "codex": "/bin/codex", "opencode": None}
        out = self.mod.run_chain(
            plan["order"], bins, "hi", workdir=self.home, timeout=5, tier="medium",
            session_id="s1", meta=meta, gw_ok=False, gw_detail="x", codex_full_auto=True,
            resume=resume, quiet=True, claude_profiles=plan["profiles"])
        return out, calls, meta

    @staticmethod
    def ok(text="done"):
        return {"stdout": text, "stderr": "", "exit_code": 0, "timed_out": False, "duration_ms": 1}

    @staticmethod
    def bad():
        return {"stdout": "", "stderr": "rate limit reached", "exit_code": 1, "timed_out": False, "duration_ms": 1}

    def test_failover_to_second_profile_with_its_env(self):
        self.two_profiles()
        (provider, attempts, _), calls, meta = self.run_chain(self.plan(), [self.bad(), self.ok()])
        self.assertEqual(provider, "claude")
        self.assertIn("CLAUDE_CONFIG_DIR", calls[0][1])
        self.assertIsNone(calls[0][1]["CLAUDE_CONFIG_DIR"])  # default dir: stripped
        self.assertEqual(calls[1][1]["CLAUDE_CONFIG_DIR"], os.path.join(self.home, ".claude-work"))
        self.assertEqual([a.get("claude_profile") for a in attempts], ["personal", "work"])
        self.assertEqual(meta["claude_profile_dir"], os.path.join(self.home, ".claude-work"))
        self.assertNotIn("token", json.dumps(attempts).lower())

    def test_all_claude_profiles_fail_then_codex(self):
        self.two_profiles()
        (provider, attempts, _), calls, _ = self.run_chain(self.plan(), [self.bad(), self.bad(), self.ok()])
        self.assertEqual(provider, "codex")
        self.assertEqual([a["provider"] for a in attempts], ["claude", "claude", "codex"])

    def test_native_resume_only_for_same_profile_dir(self):
        self.two_profiles()
        work = os.path.join(self.home, ".claude-work")
        meta = {"seen": ["claude"], "claude_profile_dir": work}
        _, calls, _ = self.run_chain(self.plan(claude_profile="work"), [self.ok()], meta=meta, resume=True)
        self.assertIn("--resume", calls[0][0])
        meta = {"seen": ["claude"], "claude_profile_dir": work}
        _, calls, _ = self.run_chain(self.plan(claude_profile="personal"), [self.ok()], meta=meta, resume=True)
        self.assertNotIn("--resume", calls[0][0])

    def test_unexpanded_chain_unchanged(self):
        (provider, _, _), calls, _ = self.run_chain(self.plan(), [self.ok()])
        self.assertEqual(provider, "claude")
        self.assertNotIn("CLAUDE_CONFIG_DIR", calls[0][1])


FAKE_CLAUDE = """#!/usr/bin/env python3
import os, sys
store = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["FAKE_HOME"], ".claude"), "sessions.txt")
known = open(store).read().split() if os.path.exists(store) else []
a = sys.argv[1:]
if "--session-id" in a:
    sid = a[a.index("--session-id") + 1]
    if sid in known:
        sys.stderr.write("Error: Session ID %s is already in use.\\n" % sid)
        sys.exit(1)
elif "--resume" in a:
    sid = a[a.index("--resume") + 1]
    if sid not in known:
        sys.stderr.write("No conversation found with session ID %s\\n" % sid)
        sys.exit(1)
else:
    sid = None
if sid and sid not in known:
    open(store, "a").write(sid + "\\n")
print("ok from", os.environ.get("CLAUDE_CONFIG_DIR") or "default")
"""


class FakeClaude(Base):
    """Real run_provider against a fake claude that enforces per-config-dir session ids."""

    def setUp(self):
        super().setUp()
        self.two_profiles()
        self.fake = os.path.join(self.home, "fake-claude")
        with open(self.fake, "w") as fh:
            fh.write(FAKE_CLAUDE)
        os.chmod(self.fake, 0o755)
        os.environ["FAKE_HOME"] = self.home
        self.default_dir = os.path.join(self.home, ".claude")
        self.work_dir = os.path.join(self.home, ".claude-work")

    def turn(self, meta, claude_profile=None, resume=True):
        plan = self.plan(claude_profile=claude_profile)
        out = self.mod.run_chain(
            plan["order"], {"claude": self.fake, "codex": None, "opencode": None}, "hi",
            workdir=self.home, timeout=20, tier="medium", session_id="s1", meta=meta, gw_ok=False,
            gw_detail="x", codex_full_auto=True, resume=resume, quiet=True,
            claude_profiles=plan["profiles"])
        return out[0], out[1]

    def test_legacy_meta_resumes_natively_on_default_profile(self):
        sid = self.mod.native_id_for("claude", "s1", {})
        with open(os.path.join(self.default_dir, "sessions.txt"), "w") as fh:
            fh.write(sid + "\n")
        legacy = {"seen": ["claude"], "native": {"claude": sid}}  # no claude_profile_dir
        provider, attempts = self.turn(legacy)
        self.assertEqual(provider, "claude")
        self.assertEqual([a["ok"] for a in attempts], [True])
        self.assertEqual(attempts[0]["resume_mode"], "native")
        self.assertEqual(attempts[0]["claude_profile"], "personal")

    def test_fallback_to_owning_profile_later_turn_is_not_already_in_use(self):
        meta = {}
        self.assertEqual(self.turn(meta, "personal", resume=False)[0], "claude")  # personal owns it
        self.assertEqual(meta["claude_profile_dir"], self.default_dir)
        # work ranked first on the next turn: fresh claude session (no id), handoff context
        provider, attempts = self.turn(meta, "work")
        self.assertEqual([(a["claude_profile"], a["ok"]) for a in attempts], [("work", True)])
        self.assertNotEqual(attempts[0]["resume_mode"], "native")
        self.assertEqual(meta["claude_profile_dir"], self.default_dir)  # owner unchanged
        # personal first again: resumes the original thread natively
        provider, attempts = self.turn(meta, "personal")
        self.assertEqual([(a["claude_profile"], a["ok"], a["resume_mode"]) for a in attempts],
                         [("personal", True, "native")])
        # and when personal is ranked later and the chain falls back to it, it still works
        provider, attempts = self.turn(meta, "work")
        self.assertTrue(attempts[-1]["ok"])
        self.assertFalse(any("already in use" in a["reason"] for a in attempts))

    def test_fresh_run_still_passes_session_id(self):
        calls = []
        real = self.mod.run_provider
        self.mod.run_provider = lambda argv, *a, **k: (calls.append(argv), real(argv, *a, **k))[1]
        self.turn({}, resume=False)
        self.assertIn("--session-id", calls[0])

    def test_owner_rule(self):
        m = self.mod
        self.assertTrue(m.claude_owns_session({}, self.default_dir))
        self.assertFalse(m.claude_owns_session({}, self.work_dir))
        self.assertTrue(m.claude_owns_session({"claude_profile_dir": self.work_dir}, self.work_dir))
        self.assertTrue(m.claude_owns_session({}, None))


class ConfigFile(Base):
    def write(self, text):
        path = os.path.join(self.home, "config.env")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def apply(self, text, env=None):
        env = {} if env is None else env
        applied = self.mod.load_config_env(env, self.write(text))
        return env, applied

    def test_parsing_comments_export_quotes_whitespace(self):
        env, _ = self.apply(
            "# comment\n\n"
            "AGENT_LOOP_GATEWAY_URL = http://127.0.0.1:1234  \n"
            "export AGENT_LOOP_TIERS='low,high'\n"
            'AGENT_LOOP_CALLER="a b"\n'
            "AGENT_LOOP_AGENTIC_SPEND_URL=http://127.0.0.1:9/#frag\n")
        self.assertEqual(env["AGENT_LOOP_GATEWAY_URL"], "http://127.0.0.1:1234")
        self.assertEqual(env["AGENT_LOOP_TIERS"], "low,high")
        self.assertEqual(env["AGENT_LOOP_CALLER"], "a b")
        self.assertEqual(env["AGENT_LOOP_AGENTIC_SPEND_URL"], "http://127.0.0.1:9/#frag")

    def test_only_agent_loop_and_otlp_keys_applied(self):
        env, _ = self.apply("PATH=/evil\nHOME=/evil\nOTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318\n"
                            "AGENT_LOOP_X=1\n")
        self.assertEqual(sorted(env), ["AGENT_LOOP_X", "OTEL_EXPORTER_OTLP_ENDPOINT"])

    def test_real_env_wins_even_when_empty(self):
        env, _ = self.apply("AGENT_LOOP_A=file\nAGENT_LOOP_B=file\nAGENT_LOOP_C=file\n",
                            {"AGENT_LOOP_A": "real", "AGENT_LOOP_B": ""})
        self.assertEqual((env["AGENT_LOOP_A"], env["AGENT_LOOP_B"], env["AGENT_LOOP_C"]), ("real", "", "file"))

    def test_malformed_lines_warn_with_number_not_value(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            env, _ = self.apply("AGENT_LOOP_OK=1\nsecret-looking-garbage\nAGENT_LOOP_Q='unterminated\n"
                                "9BAD=1\nAGENT_LOOP_OK2=2\n")
        self.assertEqual(sorted(env), ["AGENT_LOOP_OK", "AGENT_LOOP_OK2"])
        text = err.getvalue()
        for n in ("line 2", "line 3", "line 4"):
            self.assertIn(n, text)
        self.assertNotIn("secret-looking-garbage", text)
        self.assertNotIn("unterminated", text)

    def test_missing_file_is_fine(self):
        self.assertEqual(self.mod.load_config_env({}, os.path.join(self.home, "nope")), {})

    def test_agent_loop_config_points_at_file_and_sets_defaults(self):
        path = self.write("AGENT_LOOP_GATEWAY_URL=http://127.0.0.1:4321\nAGENT_LOOP_AGENTIC_SPEND_URL=http://127.0.0.1:4322\n")
        os.environ["AGENT_LOOP_CONFIG"] = path
        mod = load()
        self.assertEqual(mod.GATEWAY_URL, "http://127.0.0.1:4321")
        self.assertEqual(mod.SPEND_URL, "http://127.0.0.1:4322")
        os.environ["AGENT_LOOP_GATEWAY_URL"] = "http://127.0.0.1:1"
        self.assertEqual(load().GATEWAY_URL, "http://127.0.0.1:1")

    def test_file_is_not_executed(self):
        marker = os.path.join(self.home, "pwned")
        self.apply(f"AGENT_LOOP_X=$(touch {marker})\nAGENT_LOOP_Y=`touch {marker}`\n")
        self.assertFalse(os.path.exists(marker))


def ns(**kw):
    base = dict(interactive=True, no_picker=False, advisor=False, resume=None, tier=None, prefer=None,
                claude_profile=None, prompt=None, prompt_positional=None, prompt_file=None)
    base.update(kw)
    return argparse.Namespace(**base)


def keys(*chunks):
    """A fake terminal input: read() yields one char at a time, ready() is true while bytes remain."""
    data = list("".join(chunks))

    def read():
        return data.pop(0) if data else ""

    def ready(timeout):
        return bool(data)
    return read, ready


UP, DOWN = "\x1b[A", "\x1b[B"


class Picker(Base):
    def test_wanted_only_for_bare_interactive_on_a_tty(self):
        w = self.mod.picker_wanted
        self.assertTrue(w(ns(), True, True))
        self.assertFalse(w(ns(), False, True))
        self.assertFalse(w(ns(), True, False))
        self.assertFalse(w(ns(interactive=False), True, True))

    def test_skipped_by_explicit_flags_prompt_advisor_resume(self):
        w = self.mod.picker_wanted
        for kw in ({"tier": "high"}, {"prefer": "codex"}, {"claude_profile": "work"}, {"no_picker": True},
                   {"advisor": True}, {"prompt": "x"}, {"prompt_positional": "x"}, {"prompt_file": "f"},
                   {"resume": ""}, {"resume": "al-1"}):
            self.assertFalse(w(ns(**kw), True, True), kw)

    def test_skipped_when_env_profile_set(self):
        os.environ["AGENT_LOOP_CLAUDE_PROFILE"] = "work"
        self.assertFalse(self.mod.picker_wanted(ns(), True, True))

    def test_tier_options(self):
        o = self.mod.picker_tier_options
        self.assertEqual(o(["low", "medium", "high", "super-high", "grok"]),
                         ["medium", "low", "high", "super-high", "grok"])
        self.assertEqual(o(["high", "super-high"]), ["medium", "high", "super-high"])
        self.assertEqual(o([], known=False), ["medium", "low", "high", "super-high", "grok"])
        self.assertEqual(o(["low"])[0], "medium")

    def test_client_options_and_auto_winner(self):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 80, 10), usage(WORK, 15, 30)],
                      "codexLive": {"primary": {"percent": 20}, "secondary": {"percent": 5}}}
        plan = self.plan()
        bins = {"claude": "/c", "codex": "/x", "opencode": "/o"}
        _, auto, _ = self.mod.first_interactive_slot(plan["order"], bins, True, "")
        self.assertEqual(auto, "claude[work]")
        opts = self.mod.picker_client_options(plan, auto, bins)
        self.assertEqual(opts[0]["label"], "Auto: claude[work] (70% headroom)")
        labels = [o["label"] for o in opts[1:]]
        self.assertTrue(labels[0].startswith("claude[work]"))
        self.assertTrue(labels[1].startswith("claude[personal]"))
        self.assertEqual(labels[2], "codex (5h 20%, 7d 5%)")
        self.assertTrue(labels[3].startswith("opencode (gateway"))

    def test_headroom_unknown_label_and_missing_binaries(self):
        self.two_profiles()
        plan = self.plan()
        opts = self.mod.picker_client_options(plan, "claude[personal]", {"claude": "/c", "codex": None, "opencode": None})
        self.assertEqual(opts[0]["label"], "Auto: claude[personal] (headroom unknown)")
        self.assertEqual([o["provider"] for o in opts[1:]], ["claude", "claude"])

    def test_auto_skips_opencode_when_gateway_down(self):
        plan = self.plan(profile="work")
        _, slot, skipped = self.mod.first_interactive_slot(["opencode", "codex"], {"codex": "/x", "opencode": "/o"}, False, "down")
        self.assertEqual(slot, "codex")
        self.assertIn("gateway down", skipped[0])

    def test_model_options(self):
        opts = self.mod.picker_model_options("medium")
        self.assertEqual([v for _, v in opts], [None, "sonnet", "opus", "fable"])
        self.assertIn("sonnet", opts[0][0])

    def test_keys(self):
        rk = self.mod.read_key
        for chunk, want in ((UP, "up"), (DOWN, "down"), ("\x1bOB", "down"), ("\r", "enter"), ("\n", "enter"),
                            ("3", "3"), ("q", "cancel"), ("\x03", "cancel"), ("\x1b", "cancel"), ("", "cancel"),
                            ("x", "other"), ("0", "other")):
            read, ready = keys(chunk)
            self.assertEqual(rk(read, ready), want, repr(chunk))

    def menu(self, chunks, default=0, labels=("a", "b", "c")):
        read, ready = keys(*chunks)
        out = []
        return self.mod.select_menu("T", list(labels), default, read, out.append, ready), "".join(out)

    def test_menu_navigation(self):
        self.assertEqual(self.menu(["\r"])[0], 0)
        self.assertEqual(self.menu([DOWN, DOWN, "\r"])[0], 2)
        self.assertEqual(self.menu([DOWN, UP, UP, "\r"])[0], 2)  # wraps
        self.assertEqual(self.menu(["2"])[0], 1)
        self.assertEqual(self.menu(["9", "x", "3"])[0], 2)  # out of range digit ignored
        self.assertIs(self.menu(["q"])[0], self.mod.PICKER_CANCEL)
        self.assertIs(self.menu([DOWN, "\x1b"])[0], self.mod.PICKER_CANCEL)
        self.assertIs(self.menu([])[0], self.mod.PICKER_CANCEL)
        self.assertEqual(self.menu(["\r"], default=1)[0], 1)

    def run_picker(self, chunks, bins=None):
        self.two_profiles()
        self.spend = {"maxUsage": [usage(PERSONAL, 80, 10), usage(WORK, 15, 30)]}
        plan = self.plan()
        read, ready = keys(*chunks)
        return self.mod.run_picker(["low", "medium", "high", "super-high"], True, plan, plan["order"],
                                   bins or {"claude": "/c", "codex": "/x", "opencode": "/o"}, True, "",
                                   read, lambda t: None, ready)

    def test_defaults_launch_auto_with_tier_default_model(self):
        r = self.run_picker(["\r", "\r", "\r"])
        self.assertEqual((r["tier"], r["prefer"], r["claude_profile"], r["model"]), ("medium", None, None, None))
        self.assertIn("auto claude[work]", r["summary"])
        self.assertIn("tier default (sonnet)", r["summary"])

    def test_pick_claude_profile_and_model(self):
        r = self.run_picker([DOWN, "\r", "3", "3"])  # tier low, client claude[personal], model opus
        self.assertEqual(r["tier"], "low")
        self.assertEqual((r["claude_profile"], r["prefer"], r["model"]), ("personal", "claude", "opus"))

    def test_pick_codex_and_opencode_skip_model_step(self):
        r = self.run_picker(["\r", "4", ])
        self.assertEqual((r["prefer"], r["claude_profile"], r["model"]), ("codex", None, None))
        r = self.run_picker(["\r", "5"])
        self.assertEqual(r["prefer"], "opencode")
        self.assertIn("model n/a", r["summary"])

    def test_cancel_in_any_step(self):
        self.assertIs(self.run_picker(["q"]), self.mod.PICKER_CANCEL)
        self.assertIs(self.run_picker(["\r", "q"]), self.mod.PICKER_CANCEL)
        self.assertIs(self.run_picker(["\r", "\r", "q"]), self.mod.PICKER_CANCEL)

    def test_picked_override_feeds_picker_choice_into_ranking(self):
        r = self.run_picker(["\r", "3", "\r"])
        a = self.args(prefer=r["prefer"], claude_profile=r["claude_profile"])
        plan = self.mod.expand_claude_order(self.mod.provider_order(a), self.mod.claude_override(a))
        self.assertEqual(plan["order"][:2], ["claude[personal]", "claude[work]"])

    def test_model_override_reaches_claude_argv(self):
        b, i = self.mod.build_argv, self.mod.build_interactive_argv
        self.assertEqual(b("claude", "/c", "hi", False, tier="medium")[4:6], ["--model", "sonnet"])
        self.mod.CLAUDE_MODEL_OVERRIDE = "fable"
        argv = b("claude", "/c", "hi", False, tier="medium")
        self.assertEqual(argv[argv.index("--model") + 1], "fable")
        argv, _ = i("claude", "/c", "low", None, False)
        self.assertEqual(argv[argv.index("--model") + 1], "fable")
        self.mod.CLAUDE_MODEL_OVERRIDE = None
        argv, _ = i("claude", "/c", "low", None, False)
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")



ENV_DUMP_CLAUDE = """#!/usr/bin/env python3
import os, json, sys
keys = ["ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"]
json.dump({k: os.environ.get(k) for k in keys}, open(os.environ["DUMP"], "w"))
print("OK")
"""

HERE = os.path.dirname(os.path.abspath(__file__))
LAUNCHER = os.path.join(HERE, "agent-launcher")
LOOP_LINK = os.path.join(HERE, "agent-loop")


class ClaudePassthrough(Base):
    """Claude children get the gateway base URL, lose placeholder credentials and
    lose stale oauth-tools-* model pins. Runs the real script with a stub claude."""

    def setUp(self):
        super().setUp()
        self.stub = os.path.join(self.home, "stub-claude")
        with open(self.stub, "w") as fh:
            fh.write(ENV_DUMP_CLAUDE)
        os.chmod(self.stub, 0o755)
        self.dump = os.path.join(self.home, "dump.json")

    def run_launcher(self, script=None, extra=None):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AGENT_LOOP_", "AGENT_LAUNCHER_", "ANTHROPIC_"))}
        env.update({
            "HOME": self.home,
            "DUMP": self.dump,
            "AGENT_LAUNCHER_CONFIG": os.path.join(self.home, "no-such-config.env"),
            "AGENT_LAUNCHER_BIN_CLAUDE": self.stub,
            "AGENT_LAUNCHER_BIN_CODEX": "/nonexistent",
            "AGENT_LAUNCHER_BIN_OPENCODE": "/nonexistent",
            "AGENT_LAUNCHER_GATEWAY_URL": "http://127.0.0.1:9",
        })
        env.update(extra or {})
        proc = subprocess.run(
            [sys.executable, script or LAUNCHER, "--prefer", "claude", "--no-picker", "--quiet",
             "--workdir", self.home, "Reply with just OK"],
            env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK", proc.stdout)
        with open(self.dump) as fh:
            return json.load(fh)

    def test_sets_base_url_and_drops_placeholder_credentials(self):
        got = self.run_launcher(extra={"ANTHROPIC_AUTH_TOKEN": "placeholder", "ANTHROPIC_API_KEY": "key"})
        self.assertIn(got["ANTHROPIC_BASE_URL"], ("https://127.0.0.1:18790", "http://127.0.0.1:18790"))
        self.assertIsNone(got["ANTHROPIC_AUTH_TOKEN"])
        self.assertIsNone(got["ANTHROPIC_API_KEY"])

    def test_custom_base_url_with_new_and_old_variable(self):
        got = self.run_launcher(extra={"AGENT_LAUNCHER_ANTHROPIC_BASE_URL": "https://gateway.example:8448/"})
        self.assertEqual(got["ANTHROPIC_BASE_URL"], "https://gateway.example:8448")
        got = self.run_launcher(extra={"AGENT_LOOP_ANTHROPIC_BASE_URL": "https://old.example:8448"})
        self.assertEqual(got["ANTHROPIC_BASE_URL"], "https://old.example:8448")
        got = self.run_launcher(extra={"AGENT_LOOP_ANTHROPIC_BASE_URL": "https://old.example:8448",
                                       "AGENT_LAUNCHER_ANTHROPIC_BASE_URL": "https://new.example:8448"})
        self.assertEqual(got["ANTHROPIC_BASE_URL"], "https://new.example:8448")

    def test_empty_base_url_leaves_environment_alone(self):
        got = self.run_launcher(extra={"AGENT_LAUNCHER_ANTHROPIC_BASE_URL": "",
                                       "ANTHROPIC_BASE_URL": "https://kept.example"})
        self.assertEqual(got["ANTHROPIC_BASE_URL"], "https://kept.example")

    def test_strips_oauth_tools_pins_but_keeps_real_model_names(self):
        got = self.run_launcher(extra={
            "ANTHROPIC_MODEL": "oauth-tools-medium",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "oauth-tools-low",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "oauth-tools-high",
            "ANTHROPIC_SMALL_FAST_MODEL": "oauth-tools-low",
            "CLAUDE_CODE_SUBAGENT_MODEL": "oauth-tools-medium",
        })
        for var in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                    "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
            self.assertIsNone(got[var], var)
        self.assertEqual(got["ANTHROPIC_DEFAULT_SONNET_MODEL"], "claude-sonnet-5-5")

    def test_agent_loop_symlink_behaves_the_same(self):
        self.assertTrue(os.path.islink(LOOP_LINK))
        self.assertEqual(os.readlink(LOOP_LINK), "agent-launcher")
        got = self.run_launcher(script=LOOP_LINK, extra={"ANTHROPIC_AUTH_TOKEN": "placeholder",
                                                         "ANTHROPIC_MODEL": "oauth-tools-low"})
        self.assertIn(got["ANTHROPIC_BASE_URL"], ("https://127.0.0.1:18790", "http://127.0.0.1:18790"))
        self.assertIsNone(got["ANTHROPIC_AUTH_TOKEN"])
        self.assertIsNone(got["ANTHROPIC_MODEL"])

    def test_help_works_through_both_names(self):
        for script in (LAUNCHER, LOOP_LINK):
            proc = subprocess.run([sys.executable, script, "--help"], capture_output=True, text=True,
                                  timeout=30, env={**os.environ, "HOME": self.home})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("agent-launcher", proc.stdout)


class Caller(Base):
    """--caller, then the notify bot, then the env variable, then "unknown"."""

    WARNING = 'agent-launcher: --caller missing; pass --caller "<bot name>"'

    def run_launcher(self, *flags, **extra):
        stub = os.path.join(self.home, "stub-claude")
        with open(stub, "w") as fh:
            fh.write(ENV_DUMP_CLAUDE)
        os.chmod(stub, 0o755)
        jobs = os.path.join(self.home, "jobs")
        shutil.rmtree(jobs, ignore_errors=True)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AGENT_LOOP_", "AGENT_LAUNCHER_", "ANTHROPIC_", "SSH_"))}
        env.update({
            "HOME": self.home,
            "DUMP": os.path.join(self.home, "dump.json"),
            "AGENT_LAUNCHER_CONFIG": os.path.join(self.home, "no-such-config.env"),
            "AGENT_LAUNCHER_BIN_CLAUDE": stub,
            "AGENT_LAUNCHER_BIN_CODEX": "/nonexistent",
            "AGENT_LAUNCHER_BIN_OPENCODE": "/nonexistent",
            "AGENT_LAUNCHER_GATEWAY_URL": "http://127.0.0.1:9",
            "AGENT_LAUNCHER_JOBS_DIR": jobs,
            "AGENT_LAUNCHER_BROKER_TOKENS": os.path.join(self.home, "no-tokens"),
        })
        env.update(extra)
        proc = subprocess.run(
            [sys.executable, LAUNCHER, "--prefer", "claude", "--no-picker", "--quiet",
             "--workdir", self.home, *flags, "Reply with just OK"],
            env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        [name] = [n for n in os.listdir(jobs) if n.endswith(".json")]
        with open(os.path.join(jobs, name)) as fh:
            job = json.load(fh)
        with open(os.path.join(self.home, ".local", "state", "agent-loop", "runs.jsonl")) as fh:
            run = json.loads(fh.read().splitlines()[-1])
        self.assertEqual(job["caller"], run["caller"])
        return job["caller"], proc.stderr.count(self.WARNING)

    def test_flag_wins(self):
        got = self.run_launcher("--caller", "ciera", "--notify-bot", "dr-eggbot",
                                AGENT_LAUNCHER_CALLER="env-bot")
        self.assertEqual(got, ("ciera", 0))

    def test_notify_bot_flag_and_env_beat_caller_env(self):
        got = self.run_launcher("--notify-bot", "dr-eggbot", AGENT_LAUNCHER_CALLER="env-bot")
        self.assertEqual(got, ("dr-eggbot", 0))
        got = self.run_launcher(AGENT_LAUNCHER_NOTIFY_BOT="dr-eggbot", AGENT_LAUNCHER_CALLER="env-bot")
        self.assertEqual(got, ("dr-eggbot", 0))

    def test_caller_env(self):
        self.assertEqual(self.run_launcher(AGENT_LAUNCHER_CALLER="env-bot"), ("env-bot", 0))

    def test_missing_caller_warns_and_still_runs(self):
        self.assertEqual(self.run_launcher(), ("unknown", 1))
        self.assertEqual(self.run_launcher("--caller", " ", "--notify-bot", "Not A Slug"), ("unknown", 1))

    def test_status_does_not_warn(self):
        proc = subprocess.run([sys.executable, LAUNCHER, "status"], capture_output=True, text=True,
                              timeout=30, env={**os.environ, "HOME": self.home})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(self.WARNING, proc.stderr)


class LauncherConfigPaths(Base):
    def write(self, rel, text):
        path = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def with_home(self):
        mod = self.mod
        mod.HOME = self.home
        mod.CONFIG_ENV_PATH = os.path.join(self.home, ".config", "agent-launcher", "config.env")
        mod.LEGACY_CONFIG_ENV_PATH = os.path.join(self.home, ".config", "agent-loop", "config.env")
        return mod

    def test_legacy_config_used_when_new_one_is_missing(self):
        os.environ.pop("AGENT_LOOP_CONFIG", None)
        self.write(".config/agent-loop/config.env", "AGENT_LOOP_GATEWAY_URL=http://127.0.0.1:11\n")
        env = {}
        self.with_home().load_config_env(env)
        self.assertEqual(env.get("AGENT_LOOP_GATEWAY_URL"), "http://127.0.0.1:11")

    def test_new_config_wins_over_legacy_config(self):
        os.environ.pop("AGENT_LOOP_CONFIG", None)
        self.write(".config/agent-loop/config.env", "AGENT_LOOP_GATEWAY_URL=http://127.0.0.1:11\n")
        self.write(".config/agent-launcher/config.env", "AGENT_LOOP_GATEWAY_URL=http://127.0.0.1:22\n")
        env = {}
        self.with_home().load_config_env(env)
        self.assertEqual(env.get("AGENT_LOOP_GATEWAY_URL"), "http://127.0.0.1:22")

    def test_launcher_keys_in_config_file_map_to_old_names(self):
        env = {}
        path = self.write("c.env", "AGENT_LAUNCHER_GATEWAY_URL=http://127.0.0.1:33\nPATH=/evil\n")
        self.mod.load_config_env(env, path)
        self.assertEqual(env, {"AGENT_LOOP_GATEWAY_URL": "http://127.0.0.1:33"})

    def test_launcher_env_alias_overrides_old_name(self):
        env = {"AGENT_LOOP_TIERS": "low", "AGENT_LAUNCHER_TIERS": "high", "AGENT_LAUNCHER_CONFIG": "x"}
        self.mod.apply_launcher_env_aliases(env)
        self.assertEqual(env["AGENT_LOOP_TIERS"], "high")

class Jobs(Base):
    TOKEN = "gb_" + "t" * 40

    def setUp(self):
        super().setUp()
        self.posts = []
        self.status_code = 200
        test = self

        class Stub(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.posts.append((self.headers["X-Broker-Token"], body))
                raw = json.dumps({"job_id": "job_1", "error": "nope"}).encode()
                self.send_response(test.status_code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tokens = os.path.join(self.home, "tokens.local")
        with open(tokens, "w") as fh:
            fh.write("personal=" + self.TOKEN + "\n")
        os.environ["AGENT_LOOP_BROKER_TOKENS"] = tokens
        os.environ["AGENT_LOOP_BROKER_URL"] = f"http://127.0.0.1:{server.server_port}"
        self.mod.NOTIFY_RETRY_DELAYS = (0, 0, 0)

    def finished_job(self, code=0, prompt="say hello", bot="dr-eggbot", account="personal"):
        job = self.mod.Job(caller="t", bot=bot, account=account, prompt=prompt, cwd=self.home)
        spawned = []
        self.mod.spawn_notifier = lambda path, record: spawned.append(path)
        stderr, sys.stderr = sys.stderr, open(os.devnull, "w")
        try:
            job.start()
            job.log("hello\n" + "token=" + "s" * 30 + "\n" + self.TOKEN + "\n")
            job.finish(code)
        finally:
            sys.stderr.close()
            sys.stderr = stderr
        return job, spawned

    def record(self, job):
        with open(job.path) as fh:
            return json.load(fh)

    def test_status_file_and_redaction(self):
        job, spawned = self.finished_job(prompt="x" * 500, bot="")
        rec = self.record(job)
        self.assertEqual((rec["state"], rec["exit_code"], rec["bot"]), ("done", 0, None))
        self.assertEqual(len(rec["prompt"]), 200)
        self.assertIn("hello", rec["log_tail"])
        self.assertEqual(spawned, [])
        with open(job.log_path) as fh:
            text = fh.read() + json.dumps(rec)
        self.assertNotIn(self.TOKEN, text)
        self.assertNotIn("s" * 30, text)
        self.assertEqual(os.stat(job.path).st_mode & 0o777, 0o600)

    def test_notice_payload(self):
        job, spawned = self.finished_job(code=1)
        self.assertEqual(spawned, [job.path])
        self.assertEqual(self.mod.send_notice(job.path), 0)
        token, body = self.posts[0]
        self.assertEqual(token, self.TOKEN)
        self.assertEqual((body["to_account"], body["target_bot"], body["classification"]),
                         ("personal", "dr-eggbot", "public"))
        self.assertEqual(body["subject"], "launcher job failed: say hello")
        self.assertEqual(body["metadata"]["kind"], "launcher_notice")
        self.assertNotIn(self.TOKEN, json.dumps(body))
        self.assertEqual(self.record(job)["notify"], "accepted")

    def test_notice_failure_is_retried_then_recorded(self):
        self.status_code = 403
        job, _ = self.finished_job()
        self.mod.send_notice(job.path)
        rec = self.record(job)
        self.assertEqual(len(self.posts), 4)
        self.assertEqual((rec["state"], rec["notify"], rec["notify_error"]), ("done", "error", "HTTP 403 nope"))

    def test_missing_account_token(self):
        job, _ = self.finished_job(account="work")
        self.mod.send_notice(job.path)
        self.assertEqual(self.posts, [])
        self.assertIn("no bot-broker token", self.record(job)["notify_error"])

    def test_signal_stops_child_and_marks_job_failed(self):
        stub = os.path.join(self.home, "claude")
        pidfile = os.path.join(self.home, "child.pid")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\necho $$ > " + pidfile + "\necho working >&2\nexec sleep 60\n")
        os.chmod(stub, 0o755)
        jobs = os.path.join(self.home, "jobs")
        env = dict(os.environ, HOME=self.home, AGENT_LOOP_JOBS_DIR=jobs, AGENT_LOOP_BIN_CLAUDE=stub,
                   AGENT_LOOP_BIN_CODEX="/nonexistent", AGENT_LOOP_BIN_OPENCODE="/nonexistent",
                   AGENT_LOOP_GATEWAY_URL=f"http://127.0.0.1:{unused_port()}")
        for var in ("SSH_CONNECTION", "SSH_TTY"):
            env.pop(var, None)
        for sig in (signal.SIGTERM, signal.SIGINT):
            if os.path.exists(pidfile):
                os.unlink(pidfile)
            proc = subprocess.Popen([sys.executable, PATH, "--workdir", self.home, "go"], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(proc.kill)
            deadline = time.time() + 30
            while not (os.path.exists(pidfile) and open(pidfile).read().strip()) and time.time() < deadline:
                time.sleep(0.05)
            child = int(open(pidfile).read())
            proc.send_signal(sig)
            self.assertEqual(proc.wait(timeout=20), 128 + sig)
            newest = max((os.path.join(jobs, n) for n in os.listdir(jobs) if n.endswith(".json")),
                         key=os.path.getmtime)
            with open(newest) as fh:
                rec = json.load(fh)
            self.assertEqual((rec["state"], rec["exit_code"]), ("failed", 128 + sig))
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)


class FailureDetection(Base):
    """classify() reads only the CLI's own error lines, never tool or file output.

    The stderr excerpts are taken from two real job logs:
    alj-20261230-220845-183cc3 (codex finished and committed, but was failed
    over on 'RateLimit' found in file content it echoed) and
    alj-20261231-001510-c09a8d (codex really did hit its usage limit)."""

    # Lines codex echoed while reading and editing files; none is an error.
    ECHOED = "\n".join([
        "OpenAI Codex v0.174.0",
        "--------",
        "approval: on-request",
        "sandbox: workspace-write [workdir, /tmp, $TMPDIR]",
        "--------",
        "- Step 0 rig (own ports): `agentid.*` metadata works in authorisation, `localRateLimit` key, `standardAttributes` budget and access log.",
        "    `spec.traffic.entRateLimit`, `spec.traffic.entWAF`",
        "\tRateLimits    []AGWRateRule `json:\"rateLimits\"`",
        "\t\t\t\t} `json:\"localRateLimit\"`",
        "\t\"localRateLimit\": \"Rate limit\", \"remoteRateLimit\": \"Rate limit\", \"enterpriseBudget\": \"Budget\", \"promptGuard\": \"Prompt guard\",",
        "\t\"JwtAuth\": {\"JWT\"}, \"APIKeyAuth\": {\"API key\"}, \"Guardrail\": {\"Prompt guard\"}, \"RateLimit\": {\"Rate limit\", \"Budget\"},",
        "server/goodbad_test.go:220:\t\t\"reason\": \"RateLimit\", \"agentgateway.keyName\": \"kagent-cluster\", \"span.id\": \"abc\"}",
        "\tif v := verdictFor(map[string]string{\"reason\": \"RateLimit\", \"http.status\": \"429\"}); v != VerdictBlock {",
        "  const REFUSALS = new Set(['JwtAuth', 'APIKeyAuth', 'Guardrail', 'RateLimit', 'Authorization', 'ExtAuth', 'BudgetExceeded', 'CSRF', 'Budget']);",
        "- **Detectors:** I fixed false or missed results for gateway bypass, external traffic, rate limits and credential names.",
        "Automatic approval review rejected each retry with \u201capproval request failed\u201d. I stopped those steps as instructed.",
        "tokens used",
        "496,402",
    ]) + "\n"

    # The end of the run that really ran out of quota (exit code 1).
    USAGE_LIMIT = "\n".join([
        "hook: PostToolUse",
        "hook: PostToolUse Completed",
        "ERROR: You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at 3:12 AM.",
        "ERROR: You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at 3:12 AM.",
        "tokens used",
        "175,988",
    ]) + "\n"

    @staticmethod
    def result(stderr="", stdout="All done, committed.", code=0, timed_out=False):
        return {"stdout": stdout, "stderr": stderr, "exit_code": code, "timed_out": timed_out, "duration_ms": 1}

    def test_old_pattern_did_match_the_echoed_file_content(self):
        # Guards the fixture: this is the text that caused the false failover.
        self.assertIsNotNone(self.mod.STDERR_RE.search(self.ECHOED))

    def test_echoed_file_content_is_not_a_failure(self):
        self.assertEqual(self.mod.cli_error_lines(self.ECHOED), [])
        self.assertEqual(self.mod.classify(self.result(self.ECHOED), 900), (True, "ok"))

    def test_real_codex_usage_limit_fails_over_and_names_the_error(self):
        ok, reason = self.mod.classify(self.result(self.ECHOED + self.USAGE_LIMIT, stdout="", code=1), 900)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("exit code 1: ERROR: You\u2019ve hit your usage limit"), reason)

    def test_codex_usage_limit_line_fails_over_even_with_exit_zero(self):
        ok, reason = self.mod.classify(self.result(self.ECHOED + self.USAGE_LIMIT), 900)
        self.assertFalse(ok)
        self.assertIn("error pattern in stderr", reason)
        self.assertIn("hit your usage limit", reason)

    def test_cli_error_lines_from_each_provider_fail_over(self):
        for line in [
            "API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\"}}",
            "API Error: Repeated 529 Overloaded errors",
            "You've hit your monthly spend limit \u00b7 raise it at clau.de/usage-credits",
            "Claude AI usage limit reached|1767225600",
            "Credit balance is too low",
            "Invalid API key \u00b7 Please run /login",
            "Error: 429 Too Many Requests",
            "AI_APICallError: Rate limit exceeded",
            "error: unexpected status 401 Unauthorized",
            "429 Too Many Requests",
            "! Rate limit exceeded, try again later",
            "ERROR: stream error: exceeded retry limit, last status: 429 Too Many Requests",
            "grok_relogin_required",
        ]:
            ok, reason = self.mod.classify(self.result("some progress\n" + line + "\n"), 900)
            self.assertFalse(ok, line)
            self.assertIn("error pattern in stderr", reason, line)

    def test_tool_and_file_output_never_fails_over(self):
        for line in [
            "    ERROR: rate limit exceeded",                       # indented tool output
            "\tError: 429 Too Many Requests",
            "server/x.go:12: return errors.New(\"rate limit exceeded\")",
            "+ r\"usage limit reached\",",                           # a diff of this very file
            "HTTP/1.1 429 Too Many Requests",
            "429:    const text = async u => (await fetch(u)).text();",   # grep -n output, from the real log
            "504:### Agent identity",
            "401:  async function pollDemo() {",
            "503 lines changed",
            "ok   rate limit test passed (quota 5, 403 forbidden as expected)",
            "ERROR: build failed: missing semicolon",               # an error line, but not a limit
            "Error: listen tcp 127.0.0.1:8080: bind: operation not permitted",
            "I checked the token expired path and the unauthorized branch.",
        ]:
            self.assertEqual(self.mod.classify(self.result(line + "\n"), 900), (True, "ok"), line)

    def test_claude_limit_message_on_stdout_still_fails_over(self):
        for out in [
            "You've hit your limit \u00b7 resets 11:20pm (Europe/London)",
            "You\u2019ve hit your usage limit. Try again at 3:12 AM.",
            "Claude AI usage limit reached|1767225600",
            "API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\"}}",
            "Invalid API key \u00b7 Please run /login",
        ]:
            ok, reason = self.mod.classify(self.result(stdout=out), 900)
            self.assertFalse(ok, out)
            self.assertIn("error pattern in stdout", reason, out)

    def test_exit_code_timeout_and_empty_output_still_fail_over(self):
        ok, reason = self.mod.classify(self.result(timed_out=True, code=-15), 900)
        self.assertEqual((ok, reason), (False, "idle timeout after 900s with no output/progress"))
        ok, reason = self.mod.classify(self.result("boom\n", code=2), 900)
        self.assertEqual((ok, reason), (False, "exit code 2: boom"))
        self.assertEqual(self.mod.classify(self.result(stdout="  \n"), 900), (False, "empty output"))


class CodexAccess(Base):
    """codex one-shot runs get no sandbox and no approval prompts by default."""

    FLAG = "--dangerously-bypass-approvals-and-sandbox"

    def setUp(self):
        super().setUp()
        self._saved = os.environ.pop("AGENT_LOOP_CODEX_SANDBOX", None)

    def tearDown(self):
        os.environ.pop("AGENT_LOOP_CODEX_SANDBOX", None)
        if self._saved is not None:
            os.environ["AGENT_LOOP_CODEX_SANDBOX"] = self._saved
        super().tearDown()

    def test_default_is_full_access(self):
        for full_auto in (True, False):
            argv = self.mod.build_argv("codex", "/c", "hi", full_auto, tier="medium")
            self.assertEqual(argv[:3], ["/c", "exec", self.FLAG])
            self.assertNotIn("--sandbox", argv)
            self.assertNotIn("--full-auto", argv)
            self.assertEqual(argv[-2:], ["--skip-git-repo-check", "hi"])

    def test_resume_is_full_access_too(self):
        argv = self.mod.build_argv("codex", "/c", "hi", True, tier="medium", native_id="abc", resume_native=True)
        self.assertEqual(argv[:4], ["/c", "exec", "resume", "abc"])
        self.assertIn(self.FLAG, argv)
        self.assertNotIn('approval_policy="never"', argv)

    def test_sandbox_can_be_turned_back_on(self):
        os.environ["AGENT_LOOP_CODEX_SANDBOX"] = "workspace-write"
        b = self.mod.build_argv
        self.assertIn("--full-auto", b("codex", "/c", "hi", True))
        argv = b("codex", "/c", "hi", False)
        self.assertEqual(argv[2:6], ["--sandbox", "workspace-write", "-c", 'approval_policy="never"'])
        os.environ["AGENT_LOOP_CODEX_SANDBOX"] = "read-only"
        argv = b("codex", "/c", "hi", True)
        self.assertEqual(argv[2:4], ["--sandbox", "read-only"])
        for argv in (b("codex", "/c", "hi", True), b("codex", "/c", "hi", True, native_id="abc", resume_native=True)):
            self.assertNotIn(self.FLAG, argv)
            self.assertIn('approval_policy="never"', argv)

    def test_unknown_value_keeps_full_access(self):
        os.environ["AGENT_LOOP_CODEX_SANDBOX"] = "none"
        self.assertIn(self.FLAG, self.mod.build_argv("codex", "/c", "hi", True))


if __name__ == "__main__":
    unittest.main()
