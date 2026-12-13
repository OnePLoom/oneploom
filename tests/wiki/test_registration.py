"""위치표 후보는 필요한 연결 하나 외의 변경을 만들지 않는다."""

import json
import unittest

from oneploom.errors import Problem
from oneploom.wiki.registration import registered_content


class RegistrationTests(unittest.TestCase):
    def test_create_and_extend_only_the_top_level_array(self):
        expected = {"role": "requirements", "scope": "common", "root": "wiki", "path": "REQUIREMENTS.md"}
        self.assertEqual(json.loads(registered_content(None)), {"entries": [expected]})
        for text in ('{"maps":["team.json"]}', '{"maps":["팀.json"],"entries":[]}',
                     '{"entries" : [{"role":"index","scope":"team","path":"a]b.md","root":"wiki"}] }',
                     r'{"maps":["m.json"],"\u0065ntries":[ ]}'):
            with self.subTest(text=text):
                body = text.encode("utf-8-sig")
                updated = registered_content(body)
                previous = json.loads(body)
                self.assertTrue(updated.startswith(b"\xef\xbb\xbf"))
                self.assertEqual(json.loads(updated), {**previous, "entries": [*previous.get("entries", []), expected]})

    def test_existing_or_ambiguous_ownership_is_not_replaced(self):
        for text in (b"", b"{}", b'{"settings":[]}', b'{"entries":[],"entries":[]}',
                     b'{"entries":[{"role":"requirements","path":"team.md","root":"code","scope":"common"}]}',
                     registered_content(None)):
            with self.subTest(text=text), self.assertRaises(Problem):
                registered_content(text)
