"""Isolated regression tests; never read the user's session stores."""

import contextlib
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "mwt-sessions.py"
SPEC = importlib.util.spec_from_file_location("mwt_sessions_tests_subject", SOURCE)
sessions = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sessions
SPEC.loader.exec_module(sessions)


class FixtureMixin:
    def setUp(self):
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory(prefix="mwt-sessions-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        # Clear provider/profile overrides without changing HOME or consulting real stores.
        self.env = mock.patch.dict(os.environ, {
            "CLINE_SESSION_DATA_DIR": "", "CLINE_DB_DATA_DIR": "",
            "CLINE_DATA_DIR": "", "OMP_PROFILE": "", "PI_PROFILE": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.work = self.root / "working dir 'quoted'"
        self.work.mkdir()
        self.roots = {tool: self.root / tool for tool in sessions.TOOLS}
        for root in self.roots.values():
            root.mkdir()
        self.flags = [part for tool, root in self.roots.items()
                      for part in (f"--{tool}-home", str(root))]
        self.flags += ["--cline-data-dir", str(self.roots["cline"] / "data")]
        self.args = sessions.parser().parse_args(self.flags + ["--all", "--include-subagents"])

    def document(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def jsonl(self, path, *values):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(value) + "\n" for value in values), encoding="utf-8")
        return path

    def recorder(self, path, marker):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(marker)!r}, 'w') as stream:\n"
            "    json.dump({'cwd': os.getcwd(), 'argv': sys.argv[1:], "
            "'env': dict(os.environ)}, stream)\n", encoding="utf-8")
        path.chmod(0o700)
        return path

    def read_marker(self, marker):
        return json.loads(marker.read_text(encoding="utf-8"))

    def cline_file(self, data, sid):
        return self.document(data / "sessions" / sid / f"{sid}.json", {
            "session_id": sid, "cwd": str(self.work), "metadata": {"title": sid},
        })

    def cline_database(self, directory, sid):
        directory.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(directory / "sessions.db")) as conn, conn:
            conn.execute("CREATE TABLE sessions (session_id TEXT, cwd TEXT, metadata_json TEXT)")
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                         (sid, str(self.work), json.dumps({"title": sid})))


class LaunchTests(FixtureMixin, unittest.TestCase):
    def test_relative_path_launcher_is_anchored_before_chdir(self):
        origin = self.root / "origin"
        origin.mkdir()
        trusted_marker, malicious_marker = self.root / "trusted.json", self.root / "malicious.json"
        trusted = self.recorder(origin / "bin" / "claude", trusted_marker)
        self.recorder(self.work / "bin" / "claude", malicious_marker)
        previous = Path.cwd()
        try:
            os.chdir(origin)
            with mock.patch.dict(os.environ, {"PATH": "bin"}):
                command, directory, environment = sessions.prepare_launch(
                    sessions.Session("claude", "safe-session", str(self.work)), self.args)
            self.assertEqual(command[0], str(trusted))
            self.assertEqual(sessions.run_resume(command, directory, environment).returncode, 0)
        finally:
            os.chdir(previous)
        self.assertFalse(malicious_marker.exists())
        self.assertEqual(self.read_marker(trusted_marker)["argv"], ["--resume", "safe-session"])

    def test_claude_desktop_origin_uses_desktop_resume_flag(self):
        marker = self.root / "claude-desktop.json"
        launcher = self.recorder(self.root / "bin" / "claude", marker)
        for origin, expected in (("Desktop", ["--desktop", "--resume", "chosen"]),
                                 ("CLI", ["--resume", "chosen"]),
                                 ("Unknown", ["--resume", "chosen"])):
            with self.subTest(origin=origin), mock.patch.object(
                sessions.shutil, "which", return_value=str(launcher)
            ):
                session = sessions.Session("claude", "chosen", str(self.work), origin=origin)
                command, directory, environment = sessions.prepare_launch(session, self.args)
                self.assertEqual(command, [str(launcher), *expected])
                expression, script = sessions.launch_context(command, directory, environment)
                if origin == "Desktop":
                    self.assertIn("--desktop --resume chosen", expression)
                    self.assertIn("--desktop --resume chosen", script)
                else:
                    self.assertNotIn("--desktop", expression)
                marker.unlink(missing_ok=True)
                self.assertEqual(sessions.run_resume(command, directory, environment).returncode, 0)
                self.assertEqual(self.read_marker(marker)["argv"], expected)

    def test_copy_and_save_do_not_lookup_helpers_in_project(self):
        origin = self.root / "origin"
        origin.mkdir()
        trusted_marker = self.root / "trusted-copy.json"
        malicious_marker = self.root / "malicious-helper.json"
        self.recorder(origin / "bin" / "claude", trusted_marker)
        self.recorder(self.work / "bin" / "env", malicious_marker)
        self.recorder(self.work / "bin" / "claude", malicious_marker)
        previous = Path.cwd()
        try:
            os.chdir(origin)
            with mock.patch.dict(os.environ, {"PATH": "bin"}):
                command, directory, environment = sessions.prepare_launch(
                    sessions.Session("claude", "safe-session", str(self.work)), self.args)
                expression, script = sessions.launch_context(command, directory, environment)
                saved = self.root / "safe-launch.sh"
                saved.write_text(script, encoding="utf-8")
                saved.chmod(0o700)
                for invocation in (["/bin/sh", "-c", expression], [str(saved)]):
                    with self.subTest(invocation=invocation):
                        trusted_marker.unlink(missing_ok=True)
                        self.assertEqual(subprocess.run(invocation, check=False).returncode, 0)
                        self.assertFalse(malicious_marker.exists())
                        result = self.read_marker(trusted_marker)
                        self.assertEqual(result["cwd"], str(self.work))
                        self.assertEqual(result["argv"], ["--resume", "safe-session"])
        finally:
            os.chdir(previous)

    def test_cline_saved_context_preserves_absent_and_empty_components(self):
        self.args.cline_data_dir = None
        marker = self.root / "cline-later.json"
        launcher = self.recorder(self.root / "bin" / "cline", marker)
        components = ("CLINE_SESSION_DATA_DIR", "CLINE_DB_DATA_DIR")
        for state in (None, "", str(self.root / "selected 'component'")):
            with self.subTest(component_value=state), mock.patch.dict(os.environ):
                for key in components:
                    if state is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = state
                with mock.patch.object(sessions.shutil, "which", return_value=str(launcher)):
                    command, directory, environment = sessions.prepare_launch(
                        sessions.Session("cline", "chosen", str(self.work)), self.args)
                expression, script = sessions.launch_context(command, directory, environment)
                saved = self.root / "cline-later.sh"
                saved.write_text(script, encoding="utf-8")
                saved.chmod(0o700)
                for key in components:
                    os.environ[key] = str(self.root / "wrong-store")
                invocations = (
                    lambda: sessions.run_resume(command, directory, environment),
                    lambda: subprocess.run(["/bin/sh", "-c", expression], check=False),
                    lambda: subprocess.run([str(saved)], check=False),
                )
                for invoke in invocations:
                    marker.unlink(missing_ok=True)
                    self.assertEqual(invoke().returncode, 0)
                    result = self.read_marker(marker)
                    for key in components:
                        if state is None:
                            self.assertNotIn(key, result["env"])
                        else:
                            self.assertEqual(result["env"][key], state)
                    self.assertEqual(result["env"]["CLINE_DATA_DIR"],
                                     str(self.roots["cline"] / "data"))

    def test_launcher_symlink_path_is_preserved(self):
        target = self.recorder(self.root / "real-wrapper", self.root / "unused.json")
        alias = self.root / "bin" / "claude"
        alias.parent.mkdir()
        alias.symlink_to(target)
        with mock.patch.dict(os.environ, {"PATH": str(alias.parent)}):
            command, _, _ = sessions.prepare_launch(
                sessions.Session("claude", "session", str(self.work)), self.args)
        self.assertEqual(command[0], str(alias))

    def test_cline_explicit_root_overrides_components_for_discovery_and_launch(self):
        chosen = self.roots["cline"] / "data"
        conflicting = self.root / "conflicting"
        self.cline_file(chosen, "chosen-file")
        self.cline_database(chosen / "db", "chosen-db")
        self.cline_file(conflicting, "wrong-file")
        self.cline_database(conflicting / "db", "wrong-db")
        environment = {"CLINE_DATA_DIR": str(conflicting),
                       "CLINE_SESSION_DATA_DIR": str(conflicting / "sessions"),
                       "CLINE_DB_DATA_DIR": str(conflicting / "db")}
        self.args.tool = ["cline"]
        with mock.patch.dict(os.environ, environment):
            store = sessions.collect(self.args)
            self.assertEqual({sid for _, sid in store.sessions}, {"chosen-file", "chosen-db"})
            marker = self.root / "cline-launch.json"
            self.recorder(self.root / "bin" / "cline", marker)
            with mock.patch.dict(os.environ, {"PATH": str(self.root / "bin") + os.pathsep + os.defpath}):
                command, directory, env = sessions.prepare_launch(
                    store.sessions[("cline", "chosen-db")], self.args)
            self.assertEqual(sessions.run_resume(command, directory, env).returncode, 0)
        actual = self.read_marker(marker)
        for name, expected in (("CLINE_DIR", self.roots["cline"]), ("CLINE_DATA_DIR", chosen),
                               ("CLINE_SESSION_DATA_DIR", chosen / "sessions"),
                               ("CLINE_DB_DATA_DIR", chosen / "db")):
            self.assertEqual(actual["env"][name], str(expected))
        self.assertEqual(actual["cwd"], str(self.work))
        self.assertEqual(actual["argv"], ["--id", "chosen-db", "--tui", "--cwd", str(self.work)])

    def test_cline_default_root_and_component_overrides_remain_supported(self):
        default_data = self.roots["cline"] / "data"
        self.cline_file(default_data, "default-file")
        self.cline_database(default_data / "db", "default-db")
        self.args.cline_data_dir = None
        self.args.tool = ["cline"]
        self.assertEqual({sid for _, sid in sessions.collect(self.args).sessions},
                         {"default-file", "default-db"})
        selected = self.root / "environment-data"
        components = self.root / "components"
        self.cline_file(selected, "env-file")
        self.cline_file(components, "component-file")
        self.cline_database(components / "db", "component-db")
        with mock.patch.dict(os.environ, {"CLINE_DATA_DIR": str(selected)}):
            self.assertEqual({sid for _, sid in sessions.collect(self.args).sessions}, {"env-file"})
            with mock.patch.dict(os.environ, {
                "CLINE_SESSION_DATA_DIR": str(components / "sessions"),
                "CLINE_DB_DATA_DIR": str(components / "db"),
            }):
                store = sessions.collect(self.args)
                self.assertEqual({sid for _, sid in store.sessions}, {"component-file", "component-db"})
                with mock.patch.object(sessions.shutil, "which", return_value="/test/cline"):
                    _, _, env = sessions.prepare_launch(store.sessions[("cline", "component-db")], self.args)
                self.assertEqual(env["CLINE_DATA_DIR"], str(selected))
                self.assertEqual(env["CLINE_SESSION_DATA_DIR"], str(components / "sessions"))
                self.assertEqual(env["CLINE_DB_DATA_DIR"], str(components / "db"))

    def test_run_copy_and_save_preserve_launch_context_without_serializing_secrets(self):
        marker = self.root / "context.json"
        self.recorder(self.root / "bin" / "omp2", marker)
        session = sessions.Session("omp", "id 'quoted'; $(false)", str(self.work))
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "bin") + os.pathsep + os.defpath,
                                         "OMP_PROFILE": "wrong", "PI_PROFILE": "wrong-too",
                                         "SECRET": "unrelated-private-value"}):
            command, directory, env = sessions.prepare_launch(session, self.args)
            expression, script = sessions.launch_context(command, directory, env)
            self.assertNotIn("unrelated-private-value", expression + script)
            self.assertNotIn("SECRET=", expression + script)
            saved = self.root / "saved context.sh"
            saved.write_text(script, encoding="utf-8")
            saved.chmod(0o700)
            invocations = (
                lambda: sessions.run_resume(command, directory, env),
                lambda: subprocess.run(["/bin/sh", "-c", expression], check=False),
                lambda: subprocess.run([str(saved)], check=False),
            )
            for invoke in invocations:
                with self.subTest(invocation=invoke):
                    marker.unlink(missing_ok=True)
                    self.assertEqual(invoke().returncode, 0)
                    result = self.read_marker(marker)
                    self.assertEqual(result["cwd"], str(self.work))
                    self.assertEqual(result["argv"], ["--resume", session.id])
                    self.assertEqual(result["env"]["PI_CODING_AGENT_DIR"], str(self.roots["omp"]))
                    self.assertNotIn("OMP_PROFILE", result["env"])
                    self.assertNotIn("PI_PROFILE", result["env"])
                    self.assertEqual(result["env"]["SECRET"], "unrelated-private-value")


    def test_copy_and_saved_context_apply_each_provider_store(self):
        mappings = {
            "codex": {"CODEX_HOME": self.roots["codex"]},
            "claude": {"CLAUDE_CONFIG_DIR": self.roots["claude"]},
            "opencode": {"XDG_DATA_HOME": self.roots["opencode"].parent},
            "cline": {"CLINE_DIR": self.roots["cline"],
                      "CLINE_DATA_DIR": self.roots["cline"] / "data",
                      "CLINE_SESSION_DATA_DIR": self.roots["cline"] / "data" / "sessions",
                      "CLINE_DB_DATA_DIR": self.roots["cline"] / "data" / "db"},
        }
        for tool, expected in mappings.items():
            with self.subTest(tool=tool):
                marker = self.root / f"{tool}-context.json"
                self.recorder(self.root / "bin" / tool, marker)
                with mock.patch.dict(os.environ, {"PATH": str(self.root / "bin") + os.pathsep + os.defpath,
                                                 "SECRET": "provider-private-value"}):
                    command, directory, environment = sessions.prepare_launch(
                        sessions.Session(tool, "quoted 'session'", str(self.work)), self.args)
                    expression, script = sessions.launch_context(command, directory, environment)
                    self.assertNotIn("provider-private-value", expression + script)
                    saved = self.root / f"{tool}-saved.sh"
                    saved.write_text(script, encoding="utf-8")
                    saved.chmod(0o700)
                    for invocation in (["/bin/sh", "-c", expression], [str(saved)]):
                        marker.unlink(missing_ok=True)
                        self.assertEqual(subprocess.run(invocation, check=False).returncode, 0)
                        result = self.read_marker(marker)
                        self.assertEqual(result["cwd"], str(self.work))
                        self.assertEqual(result["argv"], command[1:])
                        for name, value in expected.items():
                            self.assertEqual(result["env"][name], str(value))
                        self.assertEqual(result["env"]["SECRET"], "provider-private-value")


class RecordTests(FixtureMixin, unittest.TestCase):
    def test_timestamp_rejects_nonfinite_and_malformed_values(self):
        for value in (float("nan"), float("inf"), -float("inf"), "NaN", "Infinity", [], {}):
            with self.subTest(value=value):
                self.assertEqual(sessions.timestamp(value), 0.0)
        self.assertEqual(sessions.timestamp(1_700_000_000_000), 1_700_000_000.0)
        self.assertEqual(sessions.timestamp("1970-01-01T00:00:01Z"), 1.0)

    def test_malformed_provider_records_do_not_hide_healthy_sessions(self):
        codex = self.roots["codex"]
        self.jsonl(codex / "session_index.jsonl", {"id": ["bad"]},
                   {"id": "bad-title", "thread_name": ["bad"]},
                   {"id": "codex-good", "thread_name": "Healthy Codex"})
        self.jsonl(codex / "sessions" / "bad.jsonl",
                   {"type": "session_meta", "payload": ["bad"]})
        self.jsonl(codex / "sessions" / "good.jsonl",
                   {"type": "session_meta", "payload": {"id": "codex-good", "cwd": str(self.work)}})
        claude = self.roots["claude"]
        self.jsonl(claude / "history.jsonl", {"sessionId": ["bad"]})
        self.document(claude / "projects" / "broken" / "sessions-index.json", {"entries": None})
        self.document(claude / "projects" / "healthy" / "sessions-index.json", {"entries": [
            {"sessionId": ["bad"]}, {"sessionId": "bad-title", "customTitle": ["bad"]},
            {"sessionId": "claude-good", "customTitle": "Healthy Claude", "projectPath": str(self.work)},
        ]})
        self.jsonl(claude / "projects" / "healthy" / "malformed.jsonl",
                   {"sessionId": ["bad"], "customTitle": ["bad"], "cwd": ["bad"]})
        opencode = self.roots["opencode"] / "storage" / "session"
        self.document(opencode / "bad.json", {"id": ["bad"], "title": ["bad"], "time": []})
        self.document(opencode / "good.json", {"id": "opencode-good", "title": "Healthy OpenCode",
                                               "directory": str(self.work), "time": {"updated": 1000}})
        omp = self.roots["omp"] / "sessions" / "bucket"
        self.jsonl(omp / "bad.jsonl", {"type": "session", "id": ["bad"], "cwd": ["bad"]},
                   {"type": "title", "title": ["bad"]})
        self.jsonl(omp / "good.jsonl", {"type": "session", "id": "omp-good", "cwd": str(self.work)},
                   {"type": "title", "title": "Healthy OMP"})
        cline = self.roots["cline"] / "data"
        self.document(cline / "sessions" / "bad" / "bad.json", {
            "session_id": ["bad"], "metadata": {"title": ["bad"]}, "cwd": ["bad"],
        })
        self.document(cline / "sessions" / "bad-nested" / "bad-nested.json", {
            "session_id": "bad-nested", "metadata": ["bad"], "prompt": ["bad"],
        })
        self.cline_file(cline, "cline-good")
        store = sessions.collect(self.args)
        selected = sessions.select(store, self.args)
        expected = {(tool, tool + "-good") for tool in sessions.TOOLS}
        self.assertTrue(expected <= {(s.tool, s.id) for s in selected})
        self.assertTrue(store.warnings)
        for session in selected:
            for field in ("id", "title", "directory", "source", "origin"):
                self.assertIsInstance(getattr(session, field), str)
        self.args.mode = "json"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sessions.output(selected, self.args)
        decoded = json.loads(out.getvalue())
        self.assertTrue(expected <= {(row["tool"], row["id"]) for row in decoded})

    def test_origin_detection_uses_explicit_provider_metadata_only(self):
        for value, expected in (
            ("cli", "CLI"), ("codex-tui", "CLI"), ("codex_cli_rs", "CLI"),
            ("vscode", "IDE"), ("claude-vscode", "IDE"), ("cursor", "IDE"),
            ("desktop", "Desktop"), ("Codex Desktop", "Desktop"), ("app", "Desktop"),
            ("sdk-py", "SDK"), ("sdk-cli", "SDK"),
            ("", "Unknown"), (None, "Unknown"), ({"subagent": "x"}, "Unknown"),
            ("/home/user/vscode-project", "Unknown"), ("mcp-server", "Unknown"),
            ("codex_app_server", "Unknown"),
        ):
            with self.subTest(value=value):
                self.assertEqual(sessions.origin_label(value), expected)

        codex = self.roots["codex"]
        with contextlib.closing(sqlite3.connect(codex / "state_1.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE threads (id TEXT, cwd TEXT, source TEXT, originator TEXT)")
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                         ("codex-db-cli", str(self.work), "cli", "codex-tui"))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                         ("codex-db-ide", str(self.work), "vscode", "codex-tui"))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                         ("codex-db-desktop", str(self.work), "Codex Desktop", None))
        self.jsonl(codex / "sessions" / "rollout.jsonl", {
            "type": "session_meta",
            "payload": {"id": "codex-rollout", "cwd": str(self.work), "originator": "codex_cli_rs"},
        })
        claude = self.roots["claude"]
        self.document(claude / "projects" / "p" / "sessions-index.json", {"entries": [
            {"sessionId": "claude-cli", "projectPath": str(self.work)},
        ]})
        self.jsonl(claude / "projects" / "p" / "claude-cli.jsonl",
                   {"sessionId": "claude-cli", "cwd": str(self.work), "entrypoint": "cli"})
        self.jsonl(claude / "projects" / "p" / "claude-ide.jsonl",
                   {"sessionId": "claude-ide", "cwd": str(self.work), "entrypoint": "claude-vscode"})
        self.jsonl(claude / "projects" / "p" / "claude-sdk.jsonl",
                   {"sessionId": "claude-sdk", "cwd": str(self.work), "entrypoint": "sdk-py"})
        cline = self.roots["cline"] / "data"
        (cline / "db").mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(cline / "db" / "sessions.db")) as conn, conn:
            conn.execute("CREATE TABLE sessions (session_id TEXT, cwd TEXT, source TEXT, metadata_json TEXT)")
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                         ("cline-cli", str(self.work), "cli", json.dumps({"title": "Cline CLI"})))
        opencode = self.roots["opencode"] / "storage" / "session"
        self.document(opencode / "unknown.json", {"id": "opencode-unknown", "directory": str(self.work),
                                                  "title": "OpenCode", "time": {"updated": 1000}})
        self.jsonl(self.roots["omp"] / "sessions" / "bucket" / "unknown.jsonl",
                   {"type": "session", "id": "omp-unknown", "cwd": str(self.work), "title": "OMP"})
        self.args.tool = ["codex", "claude", "opencode", "omp", "cline"]
        store = sessions.collect(self.args)
        expected = {
            ("codex", "codex-db-cli"): "CLI",
            ("codex", "codex-db-ide"): "IDE",
            ("codex", "codex-db-desktop"): "Desktop",
            ("codex", "codex-rollout"): "CLI",
            ("claude", "claude-cli"): "CLI",
            ("claude", "claude-ide"): "IDE",
            ("claude", "claude-sdk"): "SDK",
            ("cline", "cline-cli"): "CLI",
            ("opencode", "opencode-unknown"): "Unknown",
            ("omp", "omp-unknown"): "Unknown",
        }
        for key, origin in expected.items():
            with self.subTest(session=key):
                self.assertEqual(store.sessions[key].origin, origin)

    def test_origin_is_searchable_sortable_and_exported(self):
        store = sessions.Store()
        store.add(sessions.Session("codex", "desktop-only", str(self.work), "Desktop work",
                                   updated=2, origin="Desktop"))
        store.add(sessions.Session("claude", "cli-only", str(self.work), "CLI work",
                                   updated=1, origin="CLI"))
        self.assertEqual([s.id for s in sessions.select(store, self.args, query="desktop")],
                         ["desktop-only"])
        self.assertEqual([s.id for s in sessions.select(store, self.args, sort="origin", descending=False)],
                         ["cli-only", "desktop-only"])
        self.args.mode = "json"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sessions.output(sessions.select(store, self.args), self.args)
        self.assertEqual({row["id"]: row["origin"] for row in json.loads(out.getvalue())},
                         {"desktop-only": "Desktop", "cli-only": "CLI"})
        self.args.mode = "tsv"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sessions.output(sessions.select(store, self.args), self.args)
        self.assertEqual(out.getvalue().splitlines()[0].split("\t")[-1], "origin")
        self.assertTrue(out.getvalue().splitlines()[1].endswith("\tDesktop"))
        self.args.mode = "list"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sessions.output(sessions.select(store, self.args), self.args)
        self.assertIn("ORIGIN", out.getvalue())
        self.assertIn("Desktop", out.getvalue())

    def test_repeated_invalid_entries_have_bounded_diagnostics(self):
        healthy = {"sessionId": "healthy", "customTitle": "Keep this session"}
        index = self.document(self.root / "index.json", {"entries": [None] * 4096 + [healthy]})
        store = sessions.Store()
        self.assertEqual(store.document(index)["entries"], [healthy])
        self.assertEqual(len(store.warnings), 1)
        self.assertIn("non-object", store.warnings[0])
        history = self.root / "history.jsonl"
        history.write_text("null\n" * 4096 + '{"id":"healthy"}\n', encoding="utf-8")
        self.assertEqual(list(store.objects(history)), [{"id": "healthy"}])
        self.assertEqual(len(store.warnings), 2)
        # Even different filenames cannot grow the warning collection indefinitely.
        with mock.patch.object(sessions, "MAX_WARNINGS", 8):
            for number in range(40):
                store.record(None, self.root / f"bad-{number}.json")
            self.assertEqual(len(store.warnings), 8)
            self.assertIn("suppressed", store.warnings[-1])
            self.assertEqual(store.record({"title": "Still usable"}, index),
                             {"title": "Still usable"})

    def test_metadata_nesting_limits_keep_healthy_records(self):
        def nested(depth):
            obj = {"title": "Nested session"}
            for _ in range(depth):
                obj = {"metadata": obj}
            return obj

        with mock.patch.object(sessions, "MAX_METADATA_DEPTH", 8):
            store = sessions.Store()
            accepted = nested(7)
            self.assertEqual(store.record(accepted, self.root / "boundary.json"), accepted)
            self.assertIsNone(store.record(nested(8), self.root / "boundary.json"))
            index = self.document(self.root / "deep.json", {
                "entries": [nested(40), {"sessionId": "healthy"}],
            })
            self.assertEqual(store.document(index)["entries"], [{"sessionId": "healthy"}])
            lines = self.jsonl(self.root / "deep.jsonl", nested(40), {"id": "healthy"})
            self.assertEqual(list(store.objects(lines)), [{"id": "healthy"}])
            data = self.roots["cline"] / "data"
            self.cline_database(data / "db", "healthy-db")
            with contextlib.closing(sqlite3.connect(data / "db/sessions.db")) as conn, conn:
                # Include decoder-rejected nesting as well as validator-rejected nesting.
                for sid, metadata in (("too-deep", json.dumps(nested(40))),
                                      ("decoder-depth", '{"metadata":' * 1500 + '{}' + '}' * 1500)):
                    conn.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                                 (sid, str(self.work), metadata))
            self.args.tool = ["cline"]
            collected = sessions.collect(self.args)
            self.assertEqual(set(collected.sessions), {("cline", "healthy-db")})
            self.assertTrue(any("nesting limit" in warning for warning in collected.warnings))

    def test_jsonl_byte_limits_plain_and_gzip(self):
        with mock.patch.multiple(sessions, MAX_RECORD_BYTES=128, MAX_SCAN_BYTES=512):
            for compressed in (False, True):
                for case in ("record", "scan"):
                    with self.subTest(compressed=compressed, case=case):
                        path = self.root / (case + (".jsonl.gz" if compressed else ".jsonl"))
                        first = json.dumps({"id": "first"}) + "\n"
                        payload = first + ((json.dumps({"text": "x" * 200}) + "\n") if case == "record"
                                           else (json.dumps({"text": "x" * 80}) + "\n") * 20)
                        payload += json.dumps({"id": "after-limit"}) + "\n"
                        raw = payload.encode()
                        path.write_bytes(gzip.compress(raw) if compressed else raw)
                        store = sessions.Store()
                        rows = list(store.objects(path))
                        self.assertEqual(rows[0], {"id": "first"})
                        self.assertNotIn({"id": "after-limit"}, rows)
                        self.assertTrue(store.warnings)
                        self.assertLess(len(rows), 7)

    def test_document_byte_limit(self):
        with mock.patch.object(sessions, "MAX_DOCUMENT_BYTES", 256):
            store = sessions.Store()
            small = self.document(self.root / "small.json", {"title": "healthy"})
            large = self.document(self.root / "large.json", {"title": "x" * 300})
            self.assertEqual(store.document(small), {"title": "healthy"})
            self.assertEqual(store.document(large), {})
            self.assertTrue(store.warnings)

    def test_malformed_jsonl_keeps_later_healthy_records(self):
        path = self.root / "malformed.jsonl"
        path.write_text('{"id":"first"}\nnot json\n{"id":"last"}\n', encoding="utf-8")
        store = sessions.Store()
        self.assertEqual(list(store.objects(path)), [{"id": "first"}, {"id": "last"}])
        self.assertTrue(store.warnings)

    def test_record_limit_does_not_read_a_following_record(self):
        path = self.root / "guarded.jsonl"
        path.touch()
        record = b'{"id":"only"}\n'

        class Guarded(io.BytesIO):
            def read(self, size=-1):
                if self.tell() >= len(record):
                    raise AssertionError("read beyond requested record limit")
                return super().read(size)

            def readline(self, size=-1):
                if self.tell() >= len(record):
                    raise AssertionError("readline beyond requested record limit")
                return super().readline(size)

            def __next__(self):
                value = self.readline()
                if not value:
                    raise StopIteration
                return value

        original_open = Path.open

        def open_guard(candidate, mode="r", *args, **kwargs):
            if candidate == path:
                stream = Guarded(record)
                return stream if "b" in mode else io.TextIOWrapper(stream, encoding="utf-8")
            return original_open(candidate, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", autospec=True, side_effect=open_guard):
            self.assertEqual(list(sessions.Store().objects(path, limit=1)), [{"id": "only"}])


class CLITests(FixtureMixin, unittest.TestCase):
    def test_warning_terminal_controls_are_cleaned_for_list_and_run_no_match(self):
        bad = self.roots["claude"] / "projects" / "bad\x1b[31m\rname" / "sessions-index.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{not json", encoding="utf-8")
        for mode in (["--list"], ["--run", "absent\x1b[2J\rtitle"]):
            with self.subTest(mode=mode):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    result = sessions.main(self.flags + ["--tool", "claude"] + mode)
                self.assertEqual(result, 1 if mode[0] == "--run" else 0)
                self.assertIn("Warning:", stderr.getvalue())
                self.assertNotIn("\x1b", stdout.getvalue() + stderr.getvalue())
                self.assertNotIn("\r", stdout.getvalue() + stderr.getvalue())
                if mode[0] == "--run":
                    self.assertIn("No session matching", stderr.getvalue())

    def test_version_help_and_build_use_project_name(self):
        self.assertIn("mwt-sessions", sessions.build_label())
        self.assertNotIn("AI sessions", sessions.build_label())
        for option in ("--help", "--version"):
            output = io.StringIO()
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exited:
                sessions.main([option])
            self.assertEqual(exited.exception.code, 0)
            self.assertIn("mwt-sessions", output.getvalue())
            self.assertNotIn("ai--sessions", output.getvalue())


class TUITests(FixtureMixin, unittest.IsolatedAsyncioTestCase):
    async def test_origin_column_and_details_show_evidence(self):
        from textual.widgets import DataTable, RichLog

        store = sessions.Store()
        store.add(sessions.Session("codex", "desk", str(self.work), "Desktop task",
                                   updated=2, origin="Desktop"))
        store.add(sessions.Session("claude", "cli", str(self.work), "CLI task",
                                   updated=1, origin="CLI"))
        app = sessions.create_tui_app(store, self.args)
        async with app.run_test(size=(160, 36)) as pilot:
            table = app.query_one("#sessions", DataTable)
            origin_column = next(column for column in table.columns.values()
                                 if column.key.value == "origin")
            self.assertEqual(str(origin_column.label), "Origin")
            first_row = [str(cell) for cell in table.get_row_at(0)]
            self.assertIn("Desktop", first_row)
            details = "\n".join(line.text for line in app.query_one("#details", RichLog).lines)
            self.assertIn("Origin: Desktop", details)
            await pilot.press("down")
            details = "\n".join(line.text for line in app.query_one("#details", RichLog).lines)
            self.assertIn("Origin: CLI", details)

    async def test_page_and_jump_shortcuts_move_selection_and_details(self):
        from textual.widgets import DataTable, RichLog

        store = sessions.Store()
        for index in range(80):
            store.add(sessions.Session("codex", f"navigation-{index:03}", str(self.work),
                                       f"Task {index:03}", updated=1000 - index))
        app = sessions.create_tui_app(store, self.args)
        async with app.run_test(size=(120, 30)) as pilot:
            table = app.query_one("#sessions", DataTable)
            await pilot.press("pagedown")
            expected_page_down = table.cursor_row
            self.assertGreater(expected_page_down, 1)
            await pilot.press("less_than_sign")
            self.assertEqual(table.cursor_row, 0)
            await pilot.press("ctrl+f")
            self.assertEqual(table.cursor_row, expected_page_down)
            self.assertGreater(table.scroll_y, 0)
            details = "\n".join(line.text for line in app.query_one("#details", RichLog).lines)
            self.assertIn(f"Task {expected_page_down:03}", details)

            await pilot.press("greater_than_sign")
            self.assertEqual(table.cursor_row, 79)
            await pilot.press("pageup")
            expected_page_up = table.cursor_row
            self.assertLess(expected_page_up, 78)
            await pilot.press("greater_than_sign")
            await pilot.press("ctrl+b")
            self.assertEqual(table.cursor_row, expected_page_up)
            await pilot.press("greater_than_sign", "ctrl+f")
            self.assertEqual(table.cursor_row, 79)
            await pilot.press("less_than_sign", "ctrl+b")
            self.assertEqual(table.cursor_row, 0)

    async def test_search_keeps_angle_brackets_as_text(self):
        from textual.widgets import DataTable, Input

        store = sessions.Store()
        store.add(sessions.Session("codex", "matching", str(self.work), "Use <> syntax"))
        store.add(sessions.Session("codex", "other", str(self.work), "Unrelated task"))
        app = sessions.create_tui_app(store, self.args)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("/")
            await pilot.press("less_than_sign", "greater_than_sign")
            search = app.query_one("#search", Input)
            self.assertTrue(search.has_focus)
            self.assertEqual(search.value, "<>")
            table = app.query_one("#sessions", DataTable)
            self.assertEqual(table.row_count, 1)
            self.assertEqual(app.displayed[0].id, "matching")

    async def test_page_and_jump_shortcuts_preserve_empty_results(self):
        from textual.widgets import DataTable, RichLog

        app = sessions.create_tui_app(sessions.Store(), self.args)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("ctrl+f", "ctrl+b", "less_than_sign", "greater_than_sign")
            table = app.query_one("#sessions", DataTable)
            self.assertTrue(table.has_focus)
            self.assertEqual(table.row_count, 0)
            details = "\n".join(line.text for line in app.query_one("#details", RichLog).lines)
            self.assertIn("No matching sessions.", details)

    async def test_copy_save_and_cancel_preserve_context_without_launching(self):
        marker = self.root / "tui-launch.json"
        self.recorder(self.root / "bin" / "omp2", marker)
        store = sessions.Store()
        store.add(sessions.Session("omp", "tui 'session'", str(self.work), "Selected session"))
        saved_paths = []
        original_mkstemp = tempfile.mkstemp

        def capture_tempfile(*args, **kwargs):
            descriptor, name = original_mkstemp(*args, **kwargs)
            saved_paths.append(Path(name))
            self.addCleanup(Path(name).unlink, missing_ok=True)
            return descriptor, name

        with mock.patch.dict(os.environ, {"PATH": str(self.root / "bin") + os.pathsep + os.defpath,
                                         "OMP_PROFILE": "wrong", "PI_PROFILE": "wrong-too",
                                         "SECRET": "tui-private-value"}):
            app = sessions.create_tui_app(store, self.args)
            self.assertEqual(app.TITLE, "mwt-sessions")
            with mock.patch.object(app, "copy_to_clipboard") as clipboard, \
                    mock.patch.object(sessions.tempfile, "mkstemp", side_effect=capture_tempfile), \
                    mock.patch.object(sessions, "run_resume", side_effect=AssertionError("cancel launched child")):
                async with app.run_test(size=(130, 40)) as pilot:
                    await pilot.press("enter")
                    await pilot.pause()
                    await pilot.click("#launch-copy")
                    await pilot.click("#launch-save")
                    await pilot.click("#launch-cancel")
                    await pilot.pause()
                    self.assertFalse(marker.exists())
                clipboard.assert_called_once()
                self.assertEqual(len(saved_paths), 1)
                saved = saved_paths[0]
                self.assertTrue(saved.name.startswith("mwt-sessions-"))
                self.assertEqual(saved.suffix, ".sh")
                self.assertEqual(saved.stat().st_mode & 0o777, 0o700)
                expression = clipboard.call_args.args[0]
                script = saved.read_text(encoding="utf-8")
                self.assertNotIn("tui-private-value", expression + script)
                self.assertNotIn("SECRET=", expression + script)
                for command in (["/bin/sh", "-c", expression], [str(saved)]):
                    marker.unlink(missing_ok=True)
                    self.assertEqual(subprocess.run(command, check=False).returncode, 0)
                    actual = self.read_marker(marker)
                    self.assertEqual(actual["cwd"], str(self.work))
                    self.assertEqual(actual["argv"], ["--resume", "tui 'session'"])
                    self.assertEqual(actual["env"]["PI_CODING_AGENT_DIR"], str(self.roots["omp"]))
                    self.assertNotIn("OMP_PROFILE", actual["env"])
                    self.assertNotIn("PI_PROFILE", actual["env"])
                    self.assertEqual(actual["env"]["SECRET"], "tui-private-value")


if __name__ == "__main__":
    unittest.main()
