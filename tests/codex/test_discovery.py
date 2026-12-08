"""합성 Windows 설치에서 선택, 형식, 경로와 비실행 조건을 확인한다.

합성 npm cmd 입력의 ISC 고지는 THIRD_PARTY_NOTICES.md에 있다.
실제 Codex의 설치 또는 실행 성공을 이 합성 검사로 대체하지 않는다.
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from oneploom.codex.discovery import InstallationKind, discover_codex
from oneploom.errors import Problem


@unittest.skipUnless(os.name == "nt", "Windows 설치 발견")
class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="oneploom-codex-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env = {"PATH": "", "PATHEXT": ".COM;.EXE;.BAT;.CMD"}

    def native(self, folder="native"):
        path = self.root / folder / "codex.exe"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"synthetic executable: must not run")
        return path

    def npm(self, folder="npm", *, node=True):
        prefix = self.root / folder
        package = prefix / "node_modules/@openai/codex"
        script = package / "bin/codex.js"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env node\nthrow new Error('must not run');\n", encoding="utf-8")
        (package / "package.json").write_text(json.dumps({
            "name": "@openai/codex", "version": "0.1.0-fixture", "bin": {"codex": "bin/codex.js"},
        }), encoding="utf-8")
        entry = prefix / "codex.cmd"
        entry.write_text(
            '@ECHO off\nGOTO start\n:find_dp0\nSET dp0=%~dp0\nEXIT /b\n:start\n'
            'SETLOCAL\nCALL :find_dp0\n\nIF EXIST "%dp0%\\node.exe" (\n'
            '  SET "_prog=%dp0%\\node.exe"\n) ELSE (\n  SET "_prog=node"\n'
            '  SET PATHEXT=%PATHEXT:;.JS;=;%\n)\n\n'
            'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
            '"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\n', encoding="utf-8")
        if node:
            (prefix / "node.exe").write_bytes(b"synthetic node: must not run")
        return entry, script

    def fails(self, reason, **kwargs):
        with self.assertRaises(Problem) as failure:
            discover_codex(environment=self.env, **kwargs)
        self.assertEqual(failure.exception.reason, reason)

    def test_explicit_overrides_saved_and_path(self):
        first, second, third = [self.native(name) for name in ("first", "second", "third")]
        self.env["PATH"] = str(third.parent)
        result = discover_codex(explicit_path=first, saved_path=second, environment=self.env)
        self.assertEqual(result.entry_path, first)
        self.assertEqual(result.kind, InstallationKind.NATIVE)
        self.assertEqual(result.command, (str(first),))

    def test_saved_precedes_path(self):
        first, second = self.native("saved"), self.native("path")
        self.env["PATH"] = str(second.parent)
        self.assertEqual(discover_codex(saved_path=first, environment=self.env).entry_path, first)

    def test_missing_explicit_does_not_fall_back(self):
        saved = self.native()
        self.env["PATH"] = str(saved.parent)
        self.fails("codex_not_found", explicit_path=self.root / "missing.exe", saved_path=saved)

    def test_missing_saved_does_not_fall_back(self):
        self.env["PATH"] = str(self.native().parent)
        self.fails("codex_not_found", saved_path=self.root / "missing.exe")

    def test_empty_relative_command_and_uri_paths_fail(self):
        for value in ("", "codex.cmd", "C:codex.exe", "\\codex.exe", '"C:\\codex.exe"',
                      "C:\\codex.exe --help", "https://example.test/codex.exe", "\\\\host\\codex.exe"):
            with self.subTest(value=value):
                # A path with spaces may be valid syntax, but it cannot silently fall back.
                with self.assertRaises(Problem):
                    discover_codex(explicit_path=value, environment=self.env)

    def test_path_directory_order_precedes_extension_order(self):
        npm, _ = self.npm()
        native = self.native()
        self.env["PATH"] = f"{npm.parent};{native.parent}"
        self.assertEqual(discover_codex(environment=self.env).entry_path, npm)
        self.env["PATH"] = f"{native.parent};{npm.parent}"
        self.assertEqual(discover_codex(environment=self.env).entry_path, native)

    def test_pathext_order_is_preserved_within_directory(self):
        npm, _ = self.npm()
        exe = npm.with_suffix(".exe")
        exe.write_bytes(b"not executed")
        self.env["PATH"] = str(npm.parent)
        self.env["PATHEXT"] = ".CMD;.EXE"
        self.assertEqual(discover_codex(environment=self.env).entry_path, npm)
        self.env["PATHEXT"] = ".EXE;.CMD"
        self.assertEqual(discover_codex(environment=self.env).entry_path, exe)

    def test_unknown_first_command_is_not_bypassed(self):
        entry, _ = self.npm()
        entry.with_suffix(".bat").write_text("echo custom", encoding="utf-8")
        self.env["PATH"] = str(entry.parent)
        self.fails("unsupported_codex_installation")

    def test_empty_and_relative_path_entries_do_not_add_cwd(self):
        self.native()
        with patch("os.getcwd", return_value=str(self.root / "native")):
            self.env["PATH"] = ";.;native;"
            self.fails("codex_not_found")

    def test_quoted_path_and_case_insensitive_extensions(self):
        entry, _ = self.npm("한글 설치 A")
        self.env["PATH"] = f'"{entry.parent}"'
        self.env["PATHEXT"] = ".CMD;.cmd"
        self.assertEqual(discover_codex(environment=self.env).entry_path, entry)

    def test_missing_path_does_not_guess_default_install(self):
        self.native()
        self.fails("codex_not_found")

    def test_directory_is_not_an_executable(self):
        candidate = self.root / "codex.exe"
        candidate.mkdir()
        self.fails("unsupported_codex_location", explicit_path=candidate)

    def test_npm_command_preserves_special_paths_without_shell(self):
        entry, script = self.npm("한글 A & B %TEMP% ' ! (x)")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch("subprocess.run", side_effect=AssertionError("discovery must not execute")):
            result = discover_codex(explicit_path=entry, environment=self.env)
        self.assertEqual(result.kind, InstallationKind.NPM)
        self.assertEqual(result.command, (str(entry.parent / "node.exe"), str(script)))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_local_node_precedes_path_node(self):
        entry, _ = self.npm()
        other = self.root / "other"
        other.mkdir()
        (other / "node.exe").write_bytes(b"other")
        self.env["PATH"] = str(other)
        self.assertEqual(discover_codex(explicit_path=entry, environment=self.env).command[0],
                         str(entry.parent / "node.exe"))

    def test_missing_local_node_uses_path(self):
        entry, _ = self.npm(node=False)
        node = self.root / "runtime/node.exe"
        node.parent.mkdir()
        node.write_bytes(b"node")
        self.env["PATH"] = str(node.parent)
        self.assertEqual(discover_codex(explicit_path=entry, environment=self.env).command[0], str(node))

    def test_npm_without_node_reports_preparation(self):
        entry, _ = self.npm(node=False)
        self.fails("node_not_found", explicit_path=entry)

    def test_native_does_not_need_node(self):
        entry = self.native()
        self.assertEqual(discover_codex(explicit_path=entry, environment=self.env).command, (str(entry),))

    def test_node_wrapper_is_not_bypassed(self):
        entry, _ = self.npm(node=False)
        (entry.parent / "node.cmd").write_text("echo wrapper", encoding="utf-8")
        self.env["PATH"] = str(entry.parent)
        self.fails("unsupported_node_installation", explicit_path=entry)

    def test_wrong_package_is_not_npm_codex(self):
        entry, script = self.npm()
        (script.parent.parent / "package.json").write_text('{"name":"other","bin":{"codex":"bin/codex.js"}}', encoding="utf-8")
        self.fails("unsupported_codex_installation", explicit_path=entry)

    def test_duplicate_json_fields_are_not_silently_selected(self):
        entry, script = self.npm()
        (script.parent.parent / "package.json").write_text(
            '{"name":"other","name":"@openai/codex","bin":{"codex":"bin/codex.js"}}', encoding="utf-8")
        self.fails("unsupported_codex_installation", explicit_path=entry)

    def test_unsupported_package_location_is_rejected_before_reading_metadata(self):
        entry, _ = self.npm()
        with patch("oneploom.codex.npm.check_local_path", side_effect=ValueError("network")):
            with patch("pathlib.Path.read_text", side_effect=AssertionError("must not read")):
                self.fails("unsupported_codex_installation", explicit_path=entry)

    def test_invalid_metadata_and_external_bin_paths_fail(self):
        entry, script = self.npm()
        metadata = script.parent.parent / "package.json"
        inputs = [b"not json", b"\xff", b"[]", b"null"]
        inputs.extend(json.dumps({"name": "@openai/codex", "bin": {"codex": value}}).encode()
                      for value in (None, "../outside.js", "C:\\outside.js", "bin/run.cmd", "bin"))
        for body in inputs:
            with self.subTest(body=body):
                metadata.write_bytes(body)
                self.fails("unsupported_codex_installation", explicit_path=entry)

    def test_missing_js_does_not_select_internal_binary(self):
        entry, script = self.npm()
        script.rename(script.with_suffix(".saved"))
        self.fails("unsupported_codex_installation", explicit_path=entry)

    def test_other_shebang_is_not_executed_with_node(self):
        entry, script = self.npm()
        script.write_text("#!/usr/bin/env other\n", encoding="utf-8")
        self.fails("unsupported_codex_installation", explicit_path=entry)

    def test_cmd_body_is_neither_read_nor_executed(self):
        entry, script = self.npm()
        # 본문/문자 인코딩과 무관하게 설치 위치만 사용하고 추가 명령을 실행하지 않는다.
        entry.write_bytes(b"@echo custom command & node --require other\n\xff")
        original = Path.read_text
        def read(path, *args, **kwargs):
            self.assertNotEqual(path, entry)
            return original(path, *args, **kwargs)
        with patch.object(Path, "read_text", read), patch("subprocess.Popen", side_effect=AssertionError("must not execute")):
            result = discover_codex(explicit_path=entry, environment=self.env)
        self.assertEqual(result.command, (str(entry.parent / "node.exe"), str(script)))

    def test_registered_bin_changes_are_followed_without_fixed_filename_or_version(self):
        entry, script = self.npm()
        package = script.parent.parent
        for relative in ("dist/start.cjs", "dist/start.mjs", "dist/launch"):
            with self.subTest(relative=relative):
                target = package / relative
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(script.read_bytes())
                for bins in ({"codex": relative}, relative):
                    (package / "package.json").write_text(json.dumps({
                        "name": "@openai/codex", "version": "future-fixture", "bin": bins,
                    }), encoding="utf8")
                    self.assertEqual(discover_codex(explicit_path=entry, environment=self.env).command[1], str(target))

    def test_newer_standard_shim_form(self):
        entry, _ = self.npm()
        body = entry.read_text(encoding="utf-8").replace("  SET PATHEXT=%PATHEXT:;.JS;=;%\n", "")
        body = body.replace('title %COMSPEC% & ', 'title %COMSPEC% & set PATHEXT=%PATHEXT:;.JS;=;% & ')
        entry.write_text(body, encoding="utf-8")
        self.assertEqual(discover_codex(explicit_path=entry, environment=self.env).kind, InstallationKind.NPM)

    def test_powershell_script_requires_supported_entry(self):
        entry, _ = self.npm()
        ps1 = entry.with_suffix(".ps1")
        ps1.write_text("# custom PowerShell", encoding="utf-8")
        self.fails("unsupported_codex_installation", explicit_path=ps1)

    def test_cannot_query_path_is_not_treated_as_absent(self):
        self.env["PATH"] = str(self.root)
        with patch("pathlib.Path.lstat", side_effect=PermissionError("cannot inspect")):
            self.fails("codex_access_failed")

    def test_discovery_does_not_change_environment(self):
        entry, _ = self.npm()
        before = dict(os.environ)
        self.env.update({"CODEX_HOME": "unchanged", "NODE_OPTIONS": "unchanged"})
        original = dict(self.env)
        discover_codex(explicit_path=entry, environment=self.env)
        self.assertEqual(self.env, original)
        self.assertEqual(dict(os.environ), before)

    def test_junction_keeps_public_path_and_rechecks_new_target(self):
        first, second = self.native("release1"), self.native("release2")
        visible = self.root / "visible"
        def link(target):
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(visible), str(target)],
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
        link(first.parent)
        self.addCleanup(lambda: visible.rmdir() if visible.exists() else None)
        public = visible / "codex.exe"
        result = discover_codex(explicit_path=public, environment=self.env)
        self.assertEqual(result.entry_path, public)
        self.assertEqual(result.command, (str(public),))
        visible.rmdir()
        link(second.parent)
        self.assertEqual(discover_codex(explicit_path=public, environment=self.env).command, (str(public),))
        self.assertEqual(public.resolve(), second)


if __name__ == "__main__":
    unittest.main()
