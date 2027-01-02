"""Isolated regression tests; never read the user's session stores."""

import contextlib
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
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
        # macOS temporary paths contain a symlink; launched programs report the real path.
        self.root = Path(self.temporary.name).resolve()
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
    def test_windows_launcher_suffixes_select_the_right_context(self):
        cases = {
            "CoDeX.CMD": "CODEX_HOME", "claude.EXE": "CLAUDE_CONFIG_DIR",
            "opencode.ps1": "XDG_DATA_HOME", "OMP2.bat": "PI_CODING_AGENT_DIR",
            "cline.COM": "CLINE_DATA_DIR",
        }
        for filename, variable in cases.items():
            with self.subTest(filename=filename), mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="win32")):
                expression, _ = sessions.launch_context(
                    ["C:\\Tools\\" + filename, "resume", "safe-id"], self.work, {variable: "selected-store"})
                self.assertIn("$env:" + variable + " = 'selected-store'", expression)
                self.assertIn("C:\\Tools\\" + filename, expression)
        with self.assertRaisesRegex(ValueError, "Unsupported session launcher"):
            sessions.launch_context(["C:\\Tools\\unrecognized.CMD"], self.work, {})

    def test_windows_save_uses_powershell_encoding_without_unix_permissions(self):
        with mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="win32")), \
                mock.patch.object(sessions.os, "fchmod", side_effect=AssertionError("Unix-only permission call")):
            saved = sessions.save_launch_script("Write-Output 'caf\u00e9'\n")
        self.addCleanup(saved.unlink, missing_ok=True)
        self.assertEqual(saved.suffix, ".ps1")
        self.assertTrue(saved.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertEqual(saved.read_text(encoding="utf-8-sig"), "Write-Output 'caf\u00e9'\n")

    def test_failed_save_removes_partial_script(self):
        created = []
        original = tempfile.mkstemp
        def capture(*args, **kwargs):
            descriptor, name = original(*args, **kwargs)
            created.append(Path(name))
            return descriptor, name
        with mock.patch.object(sessions.tempfile, "mkstemp", side_effect=capture), \
                self.assertRaises(UnicodeError):
            sessions.save_launch_script("invalid surrogate: \ud800")
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required for execution coverage")
    def test_powershell_copy_and_save_preserve_arguments_and_restore_context(self):
        work = self.root / "work [literal]; caf\u00e9 'quoted'"
        work.mkdir()
        cases = {
            "codex.CMD": ({"CODEX_HOME": "chosen 'store'"}, {}),
            "OMP2.EXE": ({"PI_CODING_AGENT_DIR": "chosen-agent"}, {"OMP_PROFILE": "wrong", "PI_PROFILE": "wrong-too"}),
            "cline.BAT": ({"CLINE_DIR": "chosen-cline", "CLINE_DATA_DIR": "chosen-data"},
                          {"CLINE_SESSION_DATA_DIR": "wrong-sessions", "CLINE_DB_DATA_DIR": "wrong-db"}),
        }
        quote = lambda value: "'" + str(value).replace("'", "''") + "'"
        for filename, (selected, inherited) in cases.items():
            with self.subTest(filename=filename):
                marker, after = self.root / "child.json", self.root / "parent.json"
                launcher = self.recorder(self.root / "bin" / filename, marker)
                arguments = ["resume", "id 'quoted'; $(throw 'injected') & < >", "caf\u00e9"]
                environment = dict(os.environ, **inherited, SECRET="not-to-be-serialized")
                for name in selected:
                    environment[name] = "original-" + name
                with mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="win32")):
                    expression, script = sessions.launch_context([str(launcher), *arguments], work, selected)
                    saved = sessions.save_launch_script(script)
                self.addCleanup(saved.unlink, missing_ok=True)
                self.assertNotIn("not-to-be-serialized", expression + script)
                report = "@{cwd=(Get-Location).Path"
                for name in (*selected, *inherited):
                    report += "; " + name + "=$env:" + name
                report += "} | ConvertTo-Json -Compress | Set-Content -Encoding utf8 -LiteralPath " + quote(after)
                result = subprocess.run([shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-Command",
                                         expression + "; " + report], cwd=self.root, env=environment,
                                        text=True, capture_output=True, timeout=15, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                parent = json.loads(after.read_text(encoding="utf-8-sig"))
                self.assertEqual(parent["cwd"], str(self.root))
                for name in (*selected, *inherited):
                    self.assertEqual(parent[name], environment[name])
                for invocation in (None, [shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-File", str(saved)]):
                    if invocation:
                        result = subprocess.run(invocation, cwd=self.root, env=environment,
                                                text=True, capture_output=True, timeout=15, check=False)
                        self.assertEqual(result.returncode, 0, result.stderr)
                    child = self.read_marker(marker)
                    self.assertEqual(child["cwd"], str(work))
                    self.assertEqual(child["argv"], arguments)
                    for name, value in selected.items():
                        self.assertEqual(child["env"][name], value)
                    for name in inherited:
                        self.assertNotIn(name, child["env"])
                    self.assertEqual(child["env"]["SECRET"], "not-to-be-serialized")

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required for execution coverage")
    def test_powershell_missing_directory_does_not_launch_or_change_parent(self):
        marker = self.root / "must-not-launch.json"
        launcher = self.recorder(self.root / "bin" / "codex.CMD", marker)
        after = self.root / "failure-context.json"
        with mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="win32")):
            expression, _ = sessions.launch_context([str(launcher), "resume", "id"], self.root / "missing", {"CODEX_HOME": "changed"})
        quote = lambda value: "'" + str(value).replace("'", "''") + "'"
        wrapper = ("$caught=$false; try { " + expression + " } catch { $caught=$true }; "
                   "@{caught=$caught;cwd=(Get-Location).Path;home=$env:CODEX_HOME} | ConvertTo-Json -Compress | "
                   "Set-Content -Encoding utf8 -LiteralPath " + quote(after))
        result = subprocess.run([shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-Command", wrapper],
                                cwd=self.root, env=dict(os.environ, CODEX_HOME="original"),
                                text=True, capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(after.read_text(encoding="utf-8-sig")),
                         {"caught": True, "cwd": str(self.root), "home": "original"})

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

    def test_claude_desktop_subagent_resumes_transcript_in_terminal(self):
        launcher = self.recorder(self.root / "bin" / "claude", self.root / "unused.json")
        transcript = self.jsonl(self.roots["claude"] / "projects/p/s/subagents/agent-a.jsonl", {})
        session = sessions.Session("claude", "agent-a", str(self.work), subagent=True,
                                   source=str(transcript), origin="Desktop")
        with mock.patch.object(sessions.shutil, "which", return_value=str(launcher)):
            command, _, _ = sessions.prepare_launch(session, self.args)
        self.assertEqual(command, [str(launcher), "--resume", str(transcript.resolve())])

    def test_codex_desktop_opens_app_only_when_it_can(self):
        launcher = self.recorder(self.root / "bin" / "codex", self.root / "unused.json")
        thread = "019ab6e2-0000-7c90-ae35-2f84d1b96370"
        home = self.root / "home"
        default = home / ".codex"
        default.mkdir(parents=True)
        for label, changes, platform, store, opens in (
            ("desktop", {}, "darwin", default, True),
            ("cli", {"origin": "CLI"}, "darwin", default, False),
            ("ide", {"origin": "IDE"}, "darwin", default, False),
            ("subagent", {"subagent": True}, "darwin", default, False),
            ("invalid thread", {"id": "new?prompt=x"}, "darwin", default, False),
            ("other platform", {}, "linux", default, False),
            ("other store", {}, "darwin", self.roots["codex"], False),
        ):
            session = sessions.Session(**{"tool": "codex", "id": thread, "directory": str(self.work),
                                          "origin": "Desktop", **changes})
            args = sessions.parser().parse_args(["--codex-home", str(store)])
            with self.subTest(label), mock.patch.object(sessions.Path, "home", return_value=home), \
                    mock.patch.object(sessions, "sys", types.SimpleNamespace(platform=platform)), \
                    mock.patch.object(sessions.shutil, "which", return_value=str(launcher)):
                command, directory, environment = sessions.prepare_launch(session, args)
                if opens:
                    self.assertEqual(command, ["/usr/bin/open", f"codex://threads/{thread}"])
                    expression, _ = sessions.launch_context(command, directory, environment)
                    self.assertTrue(expression.endswith(f"&& exec /usr/bin/open codex://threads/{thread})"))
                else:
                    self.assertEqual(command[:3], [str(launcher), "resume", session.id])

    def test_cline_desktop_opens_app_only_when_it_can(self):
        home = self.root / "home"
        data = home / ".cline" / "data"
        app = home / "Applications" / "Cline.app"
        data.mkdir(parents=True)
        app.mkdir(parents=True)
        launcher = self.recorder(self.root / "bin" / "cline", self.root / "unused.json")
        real_is_dir = Path.is_dir
        for label, changes, platform, store, environment, installed, opens in (
            ("desktop", {}, "darwin", data, {}, True, True),
            ("cli", {"origin": "CLI"}, "darwin", data, {}, True, False),
            ("subagent", {"subagent": True}, "darwin", data, {}, True, False),
            ("other tool", {"tool": "omp"}, "darwin", data, {}, True, False),
            ("other platform", {}, "linux", data, {}, True, False),
            ("other store", {}, "darwin", self.roots["cline"] / "data", {}, True, False),
            ("other component", {}, "darwin", data, {"CLINE_DB_DATA_DIR": "/elsewhere"}, True, False),
            ("not installed", {}, "darwin", data, {}, False, False),
        ):
            session = sessions.Session(**{"tool": "cline", "id": "chosen", "directory": str(self.work),
                                          "title": "Find me", "origin": "Desktop", **changes})
            args = sessions.parser().parse_args(["--cline-data-dir", str(store)])

            def is_dir(path):
                if path.name == "Cline.app":
                    return installed and path == app
                return real_is_dir(path)

            with self.subTest(label), mock.patch.object(sessions.Path, "home", return_value=home), \
                    mock.patch.object(sessions.Path, "is_dir", is_dir), \
                    mock.patch.object(sessions, "sys", types.SimpleNamespace(platform=platform, stderr=io.StringIO())), \
                    mock.patch.dict(os.environ, environment), \
                    mock.patch.object(sessions.shutil, "which", return_value=str(launcher)), \
                    mock.patch.object(sessions, "run_resume") as run:
                run.return_value.returncode = 0
                self.assertEqual(sessions.launch_session(session, args), 0)
                message = sessions.sys.stderr.getvalue()
                if opens:
                    self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-a", str(app)])
                    self.assertIn("select this session there: Find me", message)
                    # COPY and SAVE use this command.
                    self.assertEqual(sessions.prepare_launch(session, args)[0][:3], [str(launcher), "--id", "chosen"])
                else:
                    self.assertEqual(run.call_args.args[0][0], str(launcher))
                    self.assertIn("Resuming", message)

    def test_opencode_desktop_opens_app_only_when_it_can(self):
        home = self.root / "home"
        store = home / ".local" / "share" / "opencode"
        app = home / "Applications" / "OpenCode.app"
        store.mkdir(parents=True)
        app.mkdir(parents=True)
        launcher = self.recorder(self.root / "bin" / "opencode", self.root / "unused.json")
        real_is_dir = Path.is_dir
        link = ["/usr/bin/open", "-a", str(app), "opencode://session/ses_1aB"]
        for label, changes, platform, root, installed, opens in (
            ("available", {}, "darwin", store, True, True),
            ("subagent", {"subagent": True}, "darwin", store, True, False),
            ("other platform", {}, "linux", store, True, False),
            ("other store", {}, "darwin", self.root / "other" / "opencode", True, False),
            ("not installed", {}, "darwin", store, False, False),
            ("unsafe id", {"id": "ses_1?x=/y"}, "darwin", store, True, False),
        ):
            session = sessions.Session(**{"tool": "opencode", "id": "ses_1aB", "directory": str(self.work), **changes})
            args = sessions.parser().parse_args(["--opencode-home", str(root)])

            def is_dir(path):
                if path.name == "OpenCode.app":
                    return installed and path == app
                return real_is_dir(path)

            with self.subTest(label), mock.patch.object(sessions.Path, "home", return_value=home), \
                    mock.patch.object(sessions.Path, "is_dir", is_dir), \
                    mock.patch.object(sessions, "sys", types.SimpleNamespace(platform=platform)), \
                    mock.patch.object(sessions.shutil, "which", return_value=str(launcher)):
                # The origin is unknown, so the terminal stays the default.
                self.assertEqual(sessions.launch_targets(session, args), ["cli", "desktop"] if opens else ["cli"])
                self.assertEqual(sessions.prepare_launch(session, args)[0], [str(launcher), "--session", session.id])
                if opens:
                    command, directory, environment = sessions.prepare_launch(session, args, "desktop")
                    self.assertEqual(command, link)
                    self.assertIn("opencode://session/ses_1aB", sessions.launch_context(command, directory, environment)[0])
                else:
                    with self.assertRaisesRegex(ValueError, "desktop app"):
                        sessions.prepare_launch(session, args, "desktop")

    def test_launch_option_chooses_desktop_or_cli(self):
        launcher = self.recorder(self.root / "bin" / "tool", self.root / "unused.json")
        thread = "019ab6e2-0000-7c90-ae35-2f84d1b96370"
        home = self.root / "home"
        (home / ".codex").mkdir(parents=True)
        link = ["/usr/bin/open", f"codex://threads/{thread}"]
        for tool, origin, launch, expected in (
            ("claude", "Desktop", "cli", [str(launcher), "--resume", thread]),
            ("claude", "CLI", "desktop", [str(launcher), "--desktop", "--resume", thread]),
            ("codex", "Desktop", "cli", [str(launcher), "resume", thread]),
            ("codex", "CLI", "desktop", link), ("omp", "CLI", "desktop", None),
        ):
            session = sessions.Session(tool, thread, str(self.work), origin=origin)
            args = sessions.parser().parse_args(["--codex-home", str(home / ".codex"), "--launch", launch])
            with self.subTest(tool=tool, launch=launch), \
                    mock.patch.object(sessions.Path, "home", return_value=home), \
                    mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="darwin", stderr=io.StringIO())), \
                    mock.patch.object(sessions.shutil, "which", return_value=str(launcher)), \
                    mock.patch.object(sessions, "run_resume") as run:
                run.return_value.returncode = 0
                self.assertEqual(sessions.launch_session(session, args), 0 if expected else 1)
                if expected:
                    self.assertEqual(run.call_args.args[0][:len(expected)], expected)
                else:
                    run.assert_not_called()
                    self.assertIn("cannot be opened in a desktop app", sessions.sys.stderr.getvalue())

    def test_claude_config_dir_is_set_only_for_a_non_default_store(self):
        # Setting the variable, even to the default directory, selects another sign-in.
        marker = self.root / "claude-config.json"
        launcher = self.recorder(self.root / "bin" / "claude", marker)
        home = self.root / "home"
        default, other = home / ".claude", self.root / "other-claude"
        default.mkdir(parents=True)
        other.mkdir()
        alias = self.root / "claude-alias"
        alias.symlink_to(default)
        session = sessions.Session("claude", "chosen", str(self.work), origin="Desktop")
        for label, inherited, selected, expected in (
            ("default", None, default, None),
            ("empty", "", default, None),
            ("explicit default overrides another store", str(other), default, None),
            ("inherited default is kept", str(default), default, str(default)),
            ("inherited spelling is kept", str(alias), default, str(alias)),
            ("inherited other store is kept", str(other), other, str(other)),
            ("custom", None, other, str(other.resolve())),
        ):
            environment = {key: value for key, value in os.environ.items() if key != "CLAUDE_CONFIG_DIR"}
            if inherited is not None:
                environment["CLAUDE_CONFIG_DIR"] = inherited
            args = sessions.parser().parse_args(["--claude-home", str(selected)])
            with self.subTest(label), mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(sessions.Path, "home", return_value=home), \
                    mock.patch.object(sessions.shutil, "which", return_value=str(launcher)):
                command, directory, environment = sessions.prepare_launch(session, args)
                expression, script = sessions.launch_context(command, directory, environment)
                saved = self.root / "claude-config.sh"
                saved.write_text(script, encoding="utf-8")
                saved.chmod(0o700)
                # A later shell may have another store selected.
                later = {**os.environ, "CLAUDE_CONFIG_DIR": "/wrong-store"}
                for run in (lambda: sessions.run_resume(command, directory, environment),
                            lambda: subprocess.run(["/bin/sh", "-c", expression], env=later, check=False),
                            lambda: subprocess.run([str(saved)], env=later, check=False)):
                    marker.unlink(missing_ok=True)
                    self.assertEqual(run().returncode, 0)
                    self.assertEqual(self.read_marker(marker)["env"].get("CLAUDE_CONFIG_DIR"), expected)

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
    def test_opencode_missing_optional_tables_do_not_warn(self):
        for table in ("session", "session_v2"):
            with self.subTest(table=table):
                db = self.roots["opencode"] / "opencode.db"
                db.unlink(missing_ok=True)
                with contextlib.closing(sqlite3.connect(db)) as connection, connection:
                    connection.execute(f'CREATE TABLE "{table}" (id TEXT, directory TEXT, title TEXT)')
                    connection.execute(f'INSERT INTO "{table}" VALUES (?, ?, ?)', ("existing", str(self.work), "Healthy session"))
                store = sessions.Store()
                store.opencode(self.roots["opencode"])
                self.assertEqual(set(store.sessions), {("opencode", "existing")})
                self.assertEqual(store.warnings, [])

    def test_opencode_incompatible_existing_table_still_warns(self):
        db = self.roots["opencode"] / "opencode.db"
        with contextlib.closing(sqlite3.connect(db)) as connection, connection:
            connection.execute('CREATE TABLE session (id TEXT, directory TEXT)')
            connection.execute('INSERT INTO session VALUES (?, ?)', ("healthy", str(self.work)))
            connection.execute('CREATE TABLE session_v2 (id TEXT)')
        store = sessions.Store()
        store.opencode(self.roots["opencode"])
        self.assertEqual(set(store.sessions), {("opencode", "healthy")})
        self.assertTrue(any("Unsupported session_v2 schema" in warning for warning in store.warnings))
        required = sessions.Store()
        self.assertEqual(list(required.rows(db, "threads", ("id", "cwd"), ("id", "cwd"))), [])
        self.assertTrue(any("Unsupported threads schema" in warning for warning in required.warnings))

    def test_timestamp_rejects_nonfinite_and_malformed_values(self):
        for value in (float("nan"), float("inf"), -float("inf"), "NaN", "Infinity", [], {}):
            with self.subTest(value=value):
                self.assertEqual(sessions.timestamp(value), 0.0)
        self.assertEqual(sessions.timestamp(1_700_000_000_000), 1_700_000_000.0)
        self.assertEqual(sessions.timestamp("1970-01-01T00:00:01Z"), 1.0)

    def claude_titles(self):
        store = sessions.Store()
        store.claude(self.roots["claude"])
        self.assertEqual(store.warnings, [])
        return {session.id: session.title for session in store.sessions.values()}

    def test_claude_title_precedence(self):
        project = self.roots["claude"] / "projects/demo"
        custom, generated, summary = {"customTitle": "Chosen"}, {"aiTitle": "Generated"}, {"summary": "Summary"}
        for sid, rows in (("custom", (custom, generated, summary)), ("ai", (generated, summary)),
                          ("summary", (summary,)), ("indexed", (generated,)), ("renamed", (custom,))):
            self.jsonl(project / f"{sid}.jsonl", {"sessionId": sid, "cwd": str(self.work)}, *rows)
        self.document(project / "sessions-index.json", {"entries": [
            {"sessionId": "indexed", "customTitle": "Index choice"},
            {"sessionId": "renamed", "customTitle": "Old choice"},
            {"sessionId": "index-ai", "aiTitle": "Index generated", "summary": "Summary"},
        ]})
        self.assertEqual(self.claude_titles(), {
            "custom": "Chosen", "ai": "Generated", "summary": "Summary",
            "indexed": "Index choice", "renamed": "Chosen", "index-ai": "Index generated",
        })

    def test_claude_fork_stays_separate_from_its_parent(self):
        project = self.roots["claude"] / "projects/demo"
        parent = {"sessionId": "parent", "cwd": str(self.work)}
        self.jsonl(project / "parent.jsonl", parent, {"sessionId": "parent", "customTitle": "Parent"})
        self.jsonl(project / "fork.jsonl", parent, {"sessionId": "parent", "customTitle": "Parent"},
                   {"sessionId": "fork", "customTitle": "Fork"}, parent)
        self.assertEqual(self.claude_titles(), {"parent": "Parent", "fork": "Fork"})

    def test_claude_titles_after_metadata_scan_are_used(self):
        project = self.roots["claude"] / "projects/demo"
        filler = [{"sessionId": "long", "text": "x" * 8192}] * 300
        path = self.jsonl(project / "long.jsonl", {"sessionId": "long", "customTitle": "Before"},
                          *filler, {"customTitle": "Middle"}, {"customTitle": "After"}, {"text": '"customTitle"'})
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"customTitle": "Incomplete')
        self.assertGreater(path.stat().st_size, sessions.MAX_TITLE_TAIL_BYTES)
        self.assertEqual(self.claude_titles(), {"long": "After"})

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
                         ("codex-db-ide", str(self.work), "vscode", "codex_vscode"))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                         ("codex-db-tui", str(self.work), "vscode", "codex-tui"))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                         ("codex-db-desktop", str(self.work), "Codex Desktop", None))
            conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                         ("codex-app", str(self.work), "vscode", "Codex Desktop"))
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
                   {"type": "session", "id": "omp-cli", "cwd": str(self.work), "title": "OMP"})
        self.args.tool = ["codex", "claude", "opencode", "omp", "cline"]
        store = sessions.collect(self.args)
        expected = {
            ("codex", "codex-db-cli"): "CLI",
            ("codex", "codex-db-ide"): "IDE",
            ("codex", "codex-db-tui"): "CLI",
            ("codex", "codex-db-desktop"): "Desktop",
            ("codex", "codex-app"): "Desktop",
            ("codex", "codex-rollout"): "CLI",
            ("claude", "claude-cli"): "CLI",
            ("claude", "claude-ide"): "IDE",
            ("claude", "claude-sdk"): "SDK",
            ("cline", "cline-cli"): "CLI",
            ("opencode", "opencode-unknown"): "Unknown",
            ("omp", "omp-cli"): "CLI",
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
                        self.assertEqual(store.warnings, [])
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
    def test_dot_resumes_latest_current_directory_session(self):
        self.document(self.roots["claude"] / "projects/p/sessions-index.json", {"entries": [
            {"sessionId": "older", "projectPath": str(self.work), "summary": "Earlier work", "modified": 10},
            {"sessionId": "latest", "projectPath": str(self.work), "summary": "Latest", "modified": 20},
            {"sessionId": "elsewhere", "projectPath": str(self.root), "summary": ".", "modified": 100},
            {"sessionId": "child", "projectPath": str(self.work / "child"), "modified": 200},
            {"sessionId": "agent", "projectPath": str(self.work), "modified": 300, "isSidechain": True},
        ]})
        transcript = self.jsonl(self.roots["omp"] / "sessions/p/current.jsonl", {
            "type": "session", "id": "omp-current", "cwd": str(self.work), "title": "OMP current",
        })
        os.utime(transcript, (15, 15))
        marker = self.root / "resumed.json"
        for tool in ("claude", "omp2"):
            self.recorder(self.root / "bin" / tool, marker)
        for arguments, expected in (
            (["."], ["--resume", "latest"]),
            ([".", "--tool", "omp"], ["--resume", str(transcript)]),
            ([".", "--search", "Earlier work"], ["--resume", "older"]),
            ([".", "--limit", "1", "--sort", "title"], ["--resume", "latest"]),
            (["--last"], ["--resume", "latest"]),
            (["Latest"], ["--resume", "latest"]),
        ):
            marker.unlink(missing_ok=True)
            with self.subTest(arguments=arguments), contextlib.chdir(self.work), \
                    mock.patch.object(sessions.shutil, "which", side_effect=lambda tool: str(self.root / "bin" / tool)), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sessions.main(arguments + self.flags), 0)
                recorded = self.read_marker(marker)
                self.assertEqual(recorded["cwd"], str(self.work))
                self.assertEqual(recorded["argv"], expected)

    def test_dot_does_not_fall_back_to_another_directory(self):
        self.document(self.roots["claude"] / "projects/p/sessions-index.json", {"entries": [
            {"sessionId": "elsewhere", "projectPath": str(self.root), "summary": ".", "modified": 100},
        ]})
        with contextlib.chdir(self.work), contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(sessions.main(["."] + self.flags), 1)
        self.assertIn("No session for current directory", stderr.getvalue())
        self.assertIn(str(self.work), stderr.getvalue())

    def test_run_matches_title_folder_and_id(self):
        store = sessions.Store()
        for sid, folder, title, updated in (
            ("ses_metal0001", "/w/hello-world", "Swift Metal modes", 50),
            ("ses_other0002", "/w/hello-world-2", "Notes on hello-world", 90),
            ("ses_older0003", "/w/hello-world", "Older", 10),
            ("ses_title0004", "/w/api", "Deploy", 20),
        ):
            store.add(sessions.Session("omp", sid, folder, title, updated))
        for name, expected in (
            ("hello-world", "ses_metal0001"),      # exact folder beats a newer partial match; newest wins
            ("Hello-World/", "ses_metal0001"),
            ("/w/hello-world", "ses_metal0001"),
            ("deploy", "ses_title0004"),
            ("SES_OLDER0003", "ses_older0003"),
            ("ses_olde", "ses_older0003"),
            ("hello", "ses_other0002"),            # newest partial match
            ("metal", "ses_metal0001"),
            ("ses_", None), ("w", "ses_other0002"), ("absent", None), ("/", None),
        ):
            args = sessions.parser().parse_args(["--run", name])
            with self.subTest(name=name), mock.patch.object(sessions, "launch_session", return_value=0) as launch, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(sessions.run_named_session(store, args), 0 if expected else 1)
                self.assertEqual(launch.call_args.args[0].id if expected else launch.called, expected or False)

    def test_partial_transcripts_do_not_warn_when_listing_or_resuming(self):
        self.jsonl(self.roots["claude"] / "projects/p/partial.jsonl",
                   {"cwd": str(self.work)}, {"message": {"content": "x" * 400}})
        marker = self.root / "resumed.json"
        launcher = self.recorder(self.root / "bin" / "claude", marker)
        for mode, expected in ((["--list"], 0), (["--run", "absent"], 1), (["."], 0)):
            with self.subTest(mode=mode), contextlib.chdir(self.work), \
                    mock.patch.multiple(sessions, MAX_RECORD_BYTES=256, MAX_SCAN_BYTES=1024), \
                    mock.patch.object(sessions.shutil, "which", return_value=str(launcher)), \
                    contextlib.redirect_stdout(io.StringIO()) as stdout, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(sessions.main(mode + self.flags), expected)
                self.assertNotIn("Warning:", stderr.getvalue())
                if mode == ["--list"]:
                    self.assertIn("partial", stdout.getvalue())
                elif mode == ["."]:
                    self.assertEqual(self.read_marker(marker)["argv"], ["--resume", "partial"])
                else:
                    self.assertIn("No session matching", stderr.getvalue())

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

    async def test_cline_desktop_dialog_runs_app_and_copies_terminal_command(self):
        launcher = self.recorder(self.root / "bin" / "cline", self.root / "unused.json")
        store = sessions.Store()
        store.add(sessions.Session("cline", "chosen", str(self.work), "Find me", origin="Desktop"))
        opener = ["/usr/bin/open", "-a", "/Applications/Cline.app"]
        app = sessions.create_tui_app(store, self.args)
        with mock.patch.object(sessions.shutil, "which", return_value=str(launcher)), \
                mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="linux")), \
                mock.patch.object(sessions, "cline_desktop_command", return_value=opener), \
                mock.patch.object(app, "copy_to_clipboard") as clipboard, \
                mock.patch.object(app, "suspend", contextlib.nullcontext), \
                mock.patch.object(sessions, "run_resume") as run:
            run.return_value.returncode = 0
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.press("enter")
                await pilot.pause()
                self.assertIn("select this session there: Find me", app.screen.note)
                self.assertTrue(app.screen.query_one("#launch-note").display)
                await pilot.click("#launch-copy")
                await pilot.click("#launch-run")
                await pilot.pause()
        self.assertIn("--id chosen --tui", clipboard.call_args.args[0])
        self.assertNotIn("Cline.app", clipboard.call_args.args[0])
        self.assertEqual(run.call_args.args[0], opener)

    async def test_dialog_switches_between_desktop_and_cli(self):
        launcher = self.recorder(self.root / "bin" / "claude", self.root / "unused.json")
        desktop, terminal = [str(launcher), "--desktop", "--resume", "chosen"], [str(launcher), "--resume", "chosen"]
        for label, origin, launch, keys, expected in (
            ("desktop first", "Desktop", "auto", (), desktop), ("cli first", "CLI", "auto", (), terminal),
            ("change to cli", "Desktop", "auto", ("c",), terminal), ("change to desktop", "CLI", "auto", ("d",), desktop),
            ("change back", "Desktop", "auto", ("c", "d"), desktop), ("option", "Desktop", "cli", (), terminal),
        ):
            store = sessions.Store()
            store.add(sessions.Session("claude", "chosen", str(self.work), "Task", origin=origin))
            args = sessions.parser().parse_args(self.flags + ["--launch", launch])
            app = sessions.create_tui_app(store, args)
            with self.subTest(label), mock.patch.object(sessions.shutil, "which", return_value=str(launcher)), \
                    mock.patch.object(sessions, "sys", types.SimpleNamespace(platform="darwin")), \
                    mock.patch.object(app, "suspend", contextlib.nullcontext), \
                    mock.patch.object(sessions, "run_resume") as run:
                run.return_value.returncode = 0
                async with app.run_test(size=(130, 40)) as pilot:
                    await pilot.press("enter")
                    await pilot.pause()
                    for key in keys:
                        await pilot.press(key)
                        await pilot.pause()
                    dialog = app.screen
                    self.assertFalse(dialog.query_one("#launch-note").display)
                    self.assertEqual("--desktop" in dialog.command, "--desktop" in expected)
                    self.assertEqual(dialog.command + "\n", dialog.script.partition("\n")[2])
                    await pilot.press("enter")
                    await pilot.pause()
                self.assertEqual(run.call_args.args[0], expected)

    async def test_dialog_has_no_choice_when_only_cli_is_available(self):
        launcher = self.recorder(self.root / "bin" / "omp2", self.root / "unused.json")
        store = sessions.Store()
        store.add(sessions.Session("omp", "chosen", str(self.work), "Task", origin="CLI"))
        app = sessions.create_tui_app(store, self.args)
        with mock.patch.object(sessions.shutil, "which", return_value=str(launcher)):
            async with app.run_test(size=(130, 40)) as pilot:
                await pilot.press("enter")
                await pilot.pause()
                self.assertFalse(app.screen.query("#launch-target"))
                await pilot.press("d")
                self.assertEqual(app.screen.target, "cli")

    async def test_copy_uses_terminal_clipboard(self):
        await self.check_copy_save_and_cancel("linux")

    async def test_copy_uses_pbcopy_on_macos(self):
        await self.check_copy_save_and_cancel("darwin")

    async def check_copy_save_and_cancel(self, platform):
        """Preserve launch context without launching or touching the real clipboard."""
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
                    mock.patch.object(sessions, "sys", types.SimpleNamespace(platform=platform)), \
                    mock.patch.object(sessions.subprocess, "run") as pbcopy, \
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
            if platform == "darwin":
                clipboard.assert_not_called()
                pbcopy.assert_called_once()
                self.assertEqual(pbcopy.call_args.args[0], ["pbcopy"])
                expression = pbcopy.call_args.kwargs["input"]
            else:
                pbcopy.assert_not_called()
                clipboard.assert_called_once()
                expression = clipboard.call_args.args[0]
            self.assertEqual(len(saved_paths), 1)
            saved = saved_paths[0]
            self.assertTrue(saved.name.startswith("mwt-sessions-"))
            self.assertEqual(saved.suffix, ".sh")
            self.assertEqual(saved.stat().st_mode & 0o777, 0o700)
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
