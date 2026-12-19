"""같은 프로젝트에서 본문 점검과 기존 목록 조회의 범위, 출력, 보존을 대조한다."""

import contextlib
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from oneploom import cli
from oneploom.commands.arguments import parse_args
from oneploom.errors import Problem
from oneploom.wiki import inspection
from oneploom.projects.git import GitQuery
from oneploom.wiki.screening import Finding, check_content
from tests.projects.fixtures import ConnectionFixture


class InputTests(unittest.TestCase):
    def test_transfer_distinguishes_public_syntax_from_contact_and_device_data(self):
        public = ('https://example.invalid/users/me', r'key = "\\u00e9\\u0020"', r'path = "\\n"',
                  'token = event.identity()\nreturn token', 'import package::module', 'changed:: 1.2', '1.2.300.7')
        for text in public:
            with self.subTest(text=text):
                self.assertIsNone(check_content(text.encode()))
        for value in ("test@example.invalid", r"D:\Users\Example\note", "/home/example/data",
                      "/Users/Example/document", "/mnt/d/notes", r"\\host\folder", "192.0.2.17",
                      "[2001:db8::20]:80", "::1", "token = os.getenv('NAME', 'fallback')"):
            with self.subTest(value=value):
                body = ("token = event.identity()\n# " + value).encode()
                self.assertEqual(check_content(body), Finding.SENSITIVE)
        self.assertIsNone(check_content(b"test@example.invalid", local_only=True))
        self.assertEqual(check_content(b"password=example", local_only=True), Finding.SENSITIVE)

    def test_only_python_subscripts_can_explain_an_address_like_expression(self):
        source = "목록 = data[::2]\r\nresult = 목록[1::3, ::4 ]\r\n".encode()
        self.assertIsNone(check_content(source, code_path="a.py"))
        self.assertEqual(check_content(source), Finding.SENSITIVE)
        self.assertEqual(check_content(source, code_path="a.md"), Finding.SENSITIVE)
        for extra in ('# data[::2]', 'url = "http://[::1]/"', '"""data[::1]"""',
                      'lookup() [abcd::3]', 'node [d::]', 'return[::1]',
                      'host = "[2001:db8::20]"', 'value = "[::2]"', "secret = 'example'", "x = [::1]"):
            with self.subTest(extra=extra):
                self.assertEqual(check_content(source + extra.encode(), code_path="a.py"), Finding.SENSITIVE)

    def test_opening_quote_is_not_a_mailbox_and_does_not_hide_an_address(self):
        code = 'sample = """@package.option.when("value")"""\n'
        self.assertIsNone(check_content(code.encode(), code_path="a.py"))
        for contact in ('"two words"@example.invalid', 'other@example.invalid', '""@example.invalid'):
            with self.subTest(contact=contact):
                data = code + "other = '''" + contact + "'''"
                self.assertEqual(check_content(data.encode(), code_path="a.py"), Finding.SENSITIVE)
        for separator in (" ", " + ", "\n# note\n"):
            data = code + 'other = ("name"' + separator + '"@example.invalid")'
            with self.subTest(separator=separator):
                self.assertEqual(check_content(data.encode(), code_path="a.py"), Finding.SENSITIVE)

    def test_basic_in_markdown_never_exempts_the_rest_of_the_document(self):
        for paragraph in ('Basic Configuration Guide\n=========================\n',
                          '## Basic Configuration Guide', '- Read basic configuration values from the file.'):
            with self.subTest(paragraph=paragraph):
                self.assertIsNone(check_content(paragraph.encode()))
                for value in ('Basic ZDpw', 'Authorization: Basic placeholder', 'password=example'):
                    self.assertEqual(check_content((paragraph + " " + value).encode()), Finding.SENSITIVE)
        self.assertEqual(check_content(b"Basic ZDpw Guide\n================"), Finding.SENSITIVE)

    def test_transfer_checks_escaped_identifiers_and_credential_forms(self):
        for source in (r"\/home\/test\/data", "/root/.config/test", r"user\u0040example.invalid",
                       "Authorization: example", "auth = example", "kind: Secret\nstringData:\n  name: example",
                       'name,"password",role\r\nexample,example,reader', "account\tapi_key\nsample\tvalue",
                       'cacheDirectory: "/srv/example/cache"', "APP_HOME=/opt/example",
                       r"user\x40example.invalid", 'passwd: " example"', "--password sample",
                       'Authorization: Basic ZDpw', '{"Authorization": "Bearer demo"}',
                       "mailto:example%40example.invalid", "file://host/share/report",
                       'headers("Authorization", "Bearer demo")', "Set-Cookie: id=example",
                       '"test account"@example.invalid', 'team!@example.invalid',
                       "headers['Authorization'] = 'Basic ZDpw'", 'h["Cookie"] = "id=example"',
                       'config["apiKey"] = "example"', "cfg[ 'clientSecret' ] = 'example'",
                       "<password>example</password>", 'dbPassword = ";example"',
                       "token=event.identity();accessToken='example'", 'clientSecret=",example"',
                       "secret=process.env.DEMO;password=example",
                       "eyJhbGciOiJub25lIn0.e30.sample"):
            with self.subTest(source=source):
                self.assertEqual(check_content(source.encode()), Finding.SENSITIVE)
        for source in (r'"heading\\n\\nsubheading"', "name --token", "password is required",
                       'headers["Authorization"]', 'config["apiKey"] = os.getenv("KEY")',
                       "dbPassword: " + "$" + "{DB_PASSWORD}", "<password></password>", "token: " + " " * 10000,
                       "kind: SecretProviderClass", "name,role\nexample,reader", 'home: "https://example.invalid"',
                       "def request(data, token, result):"):
            with self.subTest(source=source):
                self.assertIsNone(check_content(source.encode()))

    def test_credential_columns_and_key_value_rows_do_not_require_inline_assignments(self):
        protected = (
            "| user | Password |\n| --- | --- |\n| one | sample |",
            "account | `session_token`\r\n:---|---:\r\none|sample",
            "label|value\n-|-\nuser|one\n**clientSecret**|sample",
            "|db.password|sample|", 'user,"db.password",role\none,sample,reader',
            "# \ufeffpassword;user\nsample;one", "// user,,password,\none,,sample,",
            "> user | password\n> --- | ---\n> one | sample",
        )
        public = (
            "type Field = Id | Password | Description",
            "if (!token || !password) return false;",
            "| field | status |\n| --- | --- |\n| password rules | enabled |",
            "name|active\n----|------\nuser|yes\n\ntype Field = Id | Password | Description",
        )
        for text in protected:
            with self.subTest(text=text):
                self.assertEqual(check_content(text.encode()), Finding.SENSITIVE)
        for text in public:
            with self.subTest(text=text):
                self.assertIsNone(check_content(text.encode()))

    def test_credentials_stay_private_when_the_field_and_value_are_formatted_separately(self):
        protected = (
            '<property name="password" value="sample"/>',
            "<property value='sample'\n name='service.api-key' />",
            '<entry key="clientSecret">sample</entry>',
            '<property name="dbPassword"><value>sample</value></property>',
            '<property name="dbPassword" type="String"><value><![CDATA[sample]]></value></property>',
            '<property value="${INPUT:sample}" name="dbPassword" />',
            '<property name="dbPassword" value="${INPUT}/sample"/>',
            'env:\n  - name: DB_PASSWORD\n    value: "sample"\n',
            'env:\n  - value: sample\n    name: DB_PASSWORD\n',
            '{"name": "SERVICE_TOKEN", "value": "sample"}',
            "labels: [{key: apiKey, value: sample}]",
            "| 계정 | **비밀번호** |\n| --- | --- |\n| example | sample |",
            "- **Password**: sample", "> *API key:* sample", "- `clientSecret` = sample",
            "계정,비밀번호\nexample,sample", "비밀번호：sample", "db.password sample",
            "login,dbPassword\none,sample", "- <strong>Password</strong>: sample",
            "```properties\npassword sample\n```", 'password = "${INPUT} sample"', 'password = ${INPUT}#sample',
            "~~~java-properties\npass\\\n word sample\n~~~",
        )
        for text in protected:
            with self.subTest(text=text):
                self.assertEqual(check_content(text.encode()), Finding.SENSITIVE)
        for text in ("password sample", "db.password\tsample", "jdbc.pass\\\n  word sample"):
            with self.subTest(text=text):
                self.assertEqual(check_content(text.encode(), code_path="app.properties"), Finding.SENSITIVE)
        for text in ('<property name="timeout" value="30"/>', '<property name="password" ref="provider"/>',
                     'env:\n  - name: DB_PASSWORD\n    valueFrom:\n      secretKeyRef:\n        name: config\n'
                     '        key: login\n  - name: LOG_LEVEL\n    value: INFO',
                     'name: DB_PASSWORD\nvalue: ${DB_PASSWORD}', '{"name":"token", "description":"input"}',
                     "Password guidelines\n\n~~~properties\napp.limit = 7\n~~~\n\nToken processing",
                     '<property name="db.password" value="${INPUT}"/>',
                     "비밀번호를 변경한다.", "| 계정 | 비밀번호 변경일 |\n| --- | --- |\n| a | today |",
                     "- **Password** is required", "db.password = ${PASSWORD}", "if (parser.token == null) return;"):
            with self.subTest(text=text):
                self.assertIsNone(check_content(text.encode()))

    def test_nested_secrets_and_private_links_are_checked_before_transfer(self):
        for text in (r'{"body":"{\"password\":\"demo\"}"}', r'\"api_key\"%3A\"sample\"',
                     'password = """\nexample\n"""', "secret = '''example'''", "password is 'example'",
                     "--service-db-password example", "-Dpassword=test", "sessionCookie=example",
                     "https://example.invalid/path?sv=one&sig=demo", "?X-Amz-Signature=sample",
                     "?X-Goog-Signature=sample", "obsidian://open?vault=demo", r"%USERPROFILE%\Notes"):
            with self.subTest(text=text):
                self.assertEqual(check_content(text.encode()), Finding.SENSITIVE)

    def test_only_the_complete_assembly_name_identifies_a_public_key_token_and_version(self):
        display = '"Component.Core, Version=4.0.0.0, Culture=neutral, PublicKeyToken=0123456789abcdef"'
        self.assertIsNone(check_content(("attribute(" + display + ")").encode()))
        for text in (display[:-2] + '"', display[:-1] + ', Password=value"', "password = " + display,
                     display + ' + "192.0.2.1"', 'PublicKeyToken=0123456789abcdef', 'Version=4.0.0.0'):
            with self.subTest(text=text):
                self.assertEqual(check_content(text.encode()), Finding.SENSITIVE)

    def test_comment_and_local_expressions_do_not_exempt_other_values(self):
        expressions = (" * Basic description of the interface", "// other basic properties of a class",
                       "# Basic description of a class", "review: // Basic description of a class",
                       "for (String token : parts) {", "return (token == null ? 0 : token.size());",
                       "Object token = parser.readAs(Map.class);", "token = line.substring(start, end);")
        for source in expressions:
            with self.subTest(source=source):
                self.assertIsNone(check_content(source.encode()))
                self.assertEqual(check_content((source + " token = 'demo'").encode()), Finding.SENSITIVE)
        for source in ("// Authorization: Basic abcdefgh in the example", "* Basic dXNlcjpwYXNz in the example",
                       "// Bearer abcdefgh in the example",
                       "token == 'demo'", 'token = parser.read("demo");', 'config.token = part.read(value);',
                       "token: abcdefgh", "access_token = item.read(name);", "* Basic description of the Bearer example-only"):
            with self.subTest(source=source):
                self.assertEqual(check_content(source.encode()), Finding.SENSITIVE)

    def test_basic_credentials_in_short_values_and_wrapped_descriptions(self):
        descriptions = ('"""A basic overview of the interface\ncontinues here."""',
                        '# This is a basic description\n# of the available settings.',
                        '// Basic overview of the available settings',
                        'A basic command handles arguments.', 'Basic list', 'Basic description of the interface',
                        'Basic configuration', 'Basic Configuration', 'Basic authentication을 지원한다.',
                        '基本設定｜Basic configuration — проверка', 'BASIC CONFIGURATION GUIDE')
        for text in descriptions:
            with self.subTest(text=text):
                self.assertIsNone(check_content(text.encode()))
                self.assertEqual(check_content((text + " password=example").encode()), Finding.SENSITIVE)
        for text in ("Basic YTo=", "# Basic YTpi in a comment", '"""Basic YTpi in a document."""',
                     "Basic YTpi", "Bearer abc", "Basic Og==", "basic dTpw", "Authorization: Basic word"):
            with self.subTest(text=text):
                self.assertEqual(check_content(text.encode()), Finding.SENSITIVE)

    def test_inspection_and_history_are_explicit(self):
        for options in (["--inspect"], ["--history", "1"], ["--preview", "--history", "1"],
                        ["--inspect", "--scope", ".", "--history", "0"],
                        ["--inspect", "--scope", ".", "--history", "-1"],
                        ["--inspect", "--scope", ".", "--history", "2", "--history", "3"],
                        ["--inspect", "--scope", ".", "--history", "2147483647"],
                        ["--inspect", "--scope", ".", "--models"], ["--inspect", "--scope", ".", "--preview"]):
            with self.subTest(options=options), self.assertRaises(Problem):
                parse_args(["reconstruct", *options])

    def test_detects_synthetic_values_without_returning_them(self):
        for source in ('password = "demo"', '{"api_key":"demo"}', 'access_token: sample',
                       'Authorization: Bearer example-only', 'https://example:demo@example.invalid',
                       '-----BEGIN ' + 'PRIVATE KEY-----', 'DB_PASSWORD=demo',
                       'clientSecret: demo', 'secret_key=demo', 'secretAccessKey: demo'):
            with self.subTest(source=source):
                self.assertEqual(check_content(source.encode()), Finding.SENSITIVE)
        for source in ('password = $' + '{INPUT}', 'token = os.getenv("ACCESS_TOKEN")', '시간 = 100'):
            self.assertIsNone(check_content(source.encode()))
        self.assertEqual(check_content(b"\xff"), Finding.ENCODING)
        self.assertEqual(check_content(b"\0"), Finding.BINARY)


@unittest.skipUnless(os.name == "nt", "Windows 파일과 Git 본문")
class InspectionTests(ConnectionFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.source = self.root / "실행 예시"
        self.source.mkdir()
        self.limit = self.source / "limit[1].py"
        self.limit.write_bytes(b"limit = 100\n")
        (self.root / ".gitignore").write_bytes(b"/.oneploom/\n")
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", role="contract", scope="primary", path="시간 계약.md"),
            dict(root="wiki", role="decision", scope="second", path="second.md")]})
        (self.wiki / "시간 계약.md").write_bytes(b"period in ms\n")
        (self.wiki / "second.md").write_bytes(b"other feature\n")
        self.connect_wiki(self.wiki, clear_codex=True)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), "-c", "user.name=Example",
                                        "-c", "user.email=example@example.invalid", "-c", "commit.gpgSign=false",
                                        *args], stderr=subprocess.PIPE)

    def commit(self, message):
        self.git("add", "--", ".")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").decode().strip()

    def run_cli(self, *args, code=0, text=False, scope=None):
        argv = ["reconstruct", "--project", str(self.root), "--inspect", "--scope", str(scope or self.source), *args]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), patch(
                "oneploom.commands.reconstruct.discover_codex", side_effect=AssertionError):
            actual = cli.main(argv if text else [*argv, "--json"])
        self.assertNotIn("PRIVATE_VALUE", out.getvalue())
        self.assertNotIn(self.base.name, out.getvalue())
        self.assertEqual(actual, code, out.getvalue())
        return out.getvalue() if text else json.loads(out.getvalue())

    def test_primary_ranges_leave_out_second_without_printing_its_title_or_content(self):
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", role="contract", scope=scope, path="시간 계약.md", section=section)
            for scope, section in (("primary", "승인"), ("common", "단위"), ("second", "취소"))]})
        path = self.wiki / "시간 계약.md"
        path.write_bytes("# 단위\n초\n# 승인\n## 취소\nPRIVATE_VALUE\n## 결과".encode())
        args = ("--feature", "primary", "--document", path.name)
        before = self.files()
        result = self.run_cli(*args)
        checked = next(item for item in result["files"] if item["root"] == "wiki")
        self.assertEqual(checked["sections"], {"count": 2, "ranges": [[1, 3], [6, 6]], "candidates": []})
        self.assertNotIn("취소", str(result))
        self.assertIn("1~3, 6~6줄", self.run_cli(*args, text=True))
        summary = self.run_cli(*args, "--summary")
        self.assertEqual(summary["sections"], 2)
        for key in ("files", "ranges", "승인", path.name):
            self.assertNotIn(key, str(summary))
        self.assertEqual(before, self.files())
        path.write_bytes(path.read_bytes() + "\n## 승인".encode())
        duplicate = self.run_cli(*args, text=True, code=3)
        self.assertIn("중복 제목 후보 줄: 3, 7", duplicate)
        self.assertNotIn("선택 구간", duplicate)

    def test_secret_outside_the_selected_section_still_blocks_the_file(self):
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", role="contract", scope="primary", path="시간 계약.md", section="승인")]})
        (self.wiki / "시간 계약.md").write_bytes("# 승인\n# 기타\ntoken = PRIVATE_VALUE".encode())
        with patch.object(inspection, "check_sections", side_effect=AssertionError):
            result = self.run_cli("--feature", "primary", code=3)
        self.assertEqual(result["findings"], {"sensitive_content": 1})
        self.assertNotIn("sections", result)

    def test_change_after_resolving_title_invalidates_the_ranges(self):
        self.write_json(self.mapping, {"entries": [
            dict(root="wiki", role="contract", scope="primary", path="시간 계약.md", section="승인")]})
        path = self.wiki / "시간 계약.md"
        path.write_bytes("# 승인".encode())
        resolve = inspection.check_sections

        def rename_title(document, body):
            result = resolve(document, body)
            path.write_bytes("# 보존".encode())
            return result

        with patch.object(inspection, "check_sections", side_effect=rename_title):
            result = self.run_cli("--feature", "primary", code=3)
        self.assertEqual(result["reason"], "source_changed")
        self.assertNotIn("sections", result)

    def test_filtered_files_and_document_scope_are_checked_without_persisting_data(self):
        skip = self.source / "skip.py"
        for file in (skip, self.root / "else.py", self.source / ".env", self.source / ".npmrc",
                     self.wiki / "second.md"):
            file.write_bytes(b"token = PRIVATE_VALUE")
        before = self.files()
        with patch("oneploom.wiki.inspection.check_history", side_effect=AssertionError):
            result = self.run_cli("--exclude", str(skip), "--feature", "primary",
                                  "--document", "시간 계약.md", "--summary")
        self.assertEqual(result["checked"], {"code": 1, "wiki": 1})
        self.assertEqual(result["excluded"], 3)
        self.assertEqual(result["history"], "not_selected")
        self.assertNotIn("files", result)
        self.assertNotIn("limit", str(result))
        self.assertEqual(before, self.files())

    def test_current_content_blockers_and_recovery_guidance(self):
        self.limit.write_bytes(b"password = PRIVATE_VALUE")
        (self.source / "picture").write_bytes(b"\0\0")
        (self.wiki / "broken").write_bytes(b"\xff")
        before = self.files()
        result = self.run_cli(code=3)
        self.assertEqual(result["findings"], {"sensitive_content": 1, "binary": 1, "unsupported_encoding": 1})
        self.assertEqual(result["status"], "needs_input")
        self.assertIn("민감", self.run_cli(code=3, text=True))
        self.assertEqual(before, self.files())

    def test_history_only_reads_literal_tracked_paths_and_separates_truncation(self):
        first = self.commit("original")
        self.limit.write_bytes(b"limit = 120\n")
        newest = self.commit("change")
        (self.source / "limit1.py").write_bytes(b"password = PRIVATE_VALUE")
        self.commit("token = PRIVATE_VALUE")
        self.limit.write_bytes(b"limit = 150\n")
        before = self.files()
        result = self.run_cli("--history", "2", scope=self.limit)
        self.assertEqual(result["history"]["revisions"], [newest, first])
        self.assertEqual(result["history"]["blobs"], 2)
        self.assertFalse(result["history"]["more"])
        partial = self.run_cli("--history", "1", "--summary", scope=self.limit, code=3)
        self.assertTrue(partial["history"]["more"])
        self.assertNotIn("revisions", partial["history"])
        self.assertNotIn(newest, str(partial))
        self.assertEqual(before, self.files())

    def test_history_uses_the_source_path_only_for_unambiguous_code(self):
        self.limit.write_bytes(b"selected = values[::2]\n")
        self.commit("first")
        self.limit.write_bytes(b"selected = values[1::3]\n")
        self.commit("second")
        self.assertEqual(self.run_cli("--history", "2")["history"]["findings"], {})
        note = self.source / "note.md"
        note.write_bytes(self.limit.read_bytes())
        self.commit("third")
        note.write_bytes(b"unchanged range\n")
        self.commit("reference [::1]")
        result = self.run_cli("--history", "4", code=3)
        self.assertEqual(result["checked"]["code"], 2)
        self.assertEqual(result["findings"], result["history"]["findings"])
        self.assertEqual(result["history"]["findings"], {"sensitive_content": 2})

    def test_history_catches_deleted_value_and_commit_message_never_prints_either(self):
        self.limit.write_bytes(b"token = PRIVATE_VALUE")
        self.commit("before")
        self.limit.write_bytes(b"limit = 120\n")
        self.commit("password = PRIVATE_VALUE")
        self.assertEqual(self.run_cli()["findings"], {})
        before = self.files()
        result = self.run_cli("--history", "1", code=3)
        self.assertEqual(result["history"]["findings"], {"sensitive_content": 2})
        self.assertIn("민감", self.run_cli("--history", "2", code=3, text=True))
        self.assertEqual(before, self.files())

    def test_no_commits_or_only_untracked_files_never_select_full_history(self):
        self.assertFalse(self.run_cli("--history", "1")["history"]["has_head"])
        self.git("add", "--", ".gitignore")
        self.git("commit", "-q", "-m", "password = PRIVATE_VALUE")
        result = self.run_cli("--history", "1")
        self.assertEqual(result["history"]["commits"], 0)
        self.assertTrue(result["history"]["has_head"])

    def test_equal_length_edit_during_history_check_invalidates_current_result(self):
        self.commit("before")
        # 두 시점 모두 Git 상태는 수정됨이고 파일 크기도 같다.
        self.limit.write_bytes(b"limit = 150\n")

        def edit(*args):
            self.limit.write_bytes(b"limit = 200\n")
            return inspection.HistoryCheck()

        with patch("oneploom.wiki.inspection.check_history", side_effect=edit):
            result = self.run_cli("--history", "1", "--summary", code=3)
        self.assertEqual(result["reason"], "source_changed")
        self.assertEqual(self.limit.read_bytes(), b"limit = 200\n")

    def test_ignored_history_stays_out_and_shallow_history_is_incomplete(self):
        self.commit("start")
        self.limit.write_bytes(b"limit = 200\n")
        hidden = self.source / "other.py"
        hidden.write_bytes(b"token = PRIVATE_VALUE")
        head = self.commit("limit and other")
        args = ["--history", "2", "--exclude", str(hidden)]
        self.assertEqual(self.run_cli(*args)["history"]["findings"], {})
        (self.root / ".git/shallow").write_bytes(head.encode() + b"\n")
        result = self.run_cli(*args, code=3)
        self.assertTrue(result["history"]["shallow"])
        self.assertEqual(result["history"]["revisions"], [head])

    def test_ignore_takes_effect_after_commit_for_body_and_history(self):
        private = self.source / "local.py"
        private.write_bytes(b"token = PRIVATE_VALUE")
        self.commit("setup")
        private.write_bytes(b"note = 1")
        self.commit("update")
        (self.root / ".git/info/exclude").write_text("local.py\n")
        result = self.run_cli("--history", "2", "--scope", str(private))
        self.assertEqual(result["checked"]["code"], 1)
        self.assertEqual(result["history"]["blobs"], 1)
        self.assertEqual(result["history"]["findings"], {})
        self.assertNotIn(private.name, str(result))

    def test_external_wiki_exclusions_survive_reinspection_without_reading_the_body(self):
        private = self.wiki / "second.md"
        private.write_bytes(b"token = PRIVATE_VALUE")
        for versioned in (False, True):
            if versioned:
                subprocess.run(["git", "init", "--quiet", str(self.wiki)], check=True, capture_output=True)
            before = self.files()
            result = self.run_cli("--exclude", str(private))
            self.assertEqual(result["checked"]["wiki"], 2)
            self.assertNotIn(private.name, str(result))
            self.assertEqual(self.run_cli("--exclude", str(private), "--feature", "second", code=3)["checked"]["wiki"], 0)
            self.assertEqual(self.files(), before)

    def test_new_ignore_rule_during_inspection_invalidates_the_previous_scope(self):
        original = inspection.check_content
        def change(data, **options):
            (self.wiki / ".gitignore").write_text("second.md\n")
            return original(data, **options)

        with patch.object(inspection, "check_content", side_effect=change):
            self.assertEqual(self.run_cli(code=3)["reason"], "source_changed")

    def test_invalid_git_object_reply_never_authorizes_partial_result(self):
        self.commit("start")
        original = GitQuery.run

        def missing(query, *args, **kwargs):
            if "cat-file" in args:
                return subprocess.CompletedProcess(args, 0, b"missing\n")
            return original(query, *args, **kwargs)

        with patch.object(GitQuery, "run", missing):
            result = self.run_cli("--history", "1", code=3)
        self.assertEqual(result["reason"], "history_unavailable")
        self.assertNotIn("files", result)

    def test_recheck_registered_document_even_when_map_is_not_a_selected_document(self):
        original = inspection.check_history

        def change(*args):
            self.write_json(self.mapping, {"entries": [
                dict(root="wiki", role="contract", scope="primary", path="second.md")]})
            return original(*args)

        with patch("oneploom.wiki.inspection.check_history", side_effect=change):
            result = self.run_cli("--feature", "primary", "--history", "1", code=3)
        self.assertEqual(result["reason"], "source_changed")

    def test_held_sources_are_never_returned_on_error_or_accepted_after_interrupt(self):
        before = self.files()
        with patch("oneploom.wiki.inspection.check_content", side_effect=KeyboardInterrupt):
            result = self.run_cli("--summary", code=4)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(before, self.files())

    def test_no_history_request_or_document_filter_does_not_change_preview(self):
        self.limit.write_bytes(b"password = PRIVATE_VALUE")
        with patch("oneploom.wiki.inspection.check_content", side_effect=AssertionError), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            status = cli.main(["reconstruct", "--project", str(self.root), "--scope", str(self.source),
                               "--preview", "--summary", "--json"])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out.getvalue())["counts"]["code"]["available"], 1)

    def test_hard_link_and_oversize_file_are_not_accepted_as_text(self):
        os.link(self.limit, self.root / "another.py")
        (self.source / "large.py").write_bytes(b"1" * 128)
        with patch("oneploom.wiki.inspection.MAX_INPUT_BYTES", 64):
            result = self.run_cli("--feature", "primary", code=3)
        self.assertEqual(result["findings"], {"unavailable": 1, "split_required": 1})

    def test_inspection_checks_a_long_line_without_an_assumed_model_budget(self):
        report = self.source / "report.txt"
        report.write_bytes(b"line\n" + b"[] " * 35000)
        self.assertEqual(self.run_cli()["findings"], {})
        report.write_bytes(b"[] " * 35000 + b" password=PRIVATE_VALUE")
        self.assertEqual(self.run_cli(code=3)["findings"], {"sensitive_content": 1})
        report.write_bytes(b"[]\n" * 35000)
        self.assertEqual(self.run_cli()["findings"], {})
