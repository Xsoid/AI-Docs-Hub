from __future__ import annotations

import unittest

from rag.lint import _check_broken_wiki_links, _check_orphan_pages
from rag.security import scan_text_for_secrets


def make_index(files: dict[str, str]) -> dict:
    return {
        "documents": [{"source_path": path, "chunk_ids": [path]} for path in files],
        "chunks": [{"source_path": path, "text": text, "section": ""} for path, text in files.items()],
    }


class LintLinkTests(unittest.TestCase):
    def test_shell_test_brackets_are_not_wiki_links(self) -> None:
        index = make_index(
            {
                "scripts/build.sh": 'if [[ -z "$CLIENT_ID" ]]; then exit 1; fi\n',
                "docs/guide.md": "See [[missing-page]].\n",
            }
        )

        issues = _check_broken_wiki_links(index, {"guide", "build"})

        self.assertEqual([(i["source_path"], i["target"]) for i in issues], [("docs/guide.md", "missing-page")])

    def test_orphan_check_ignores_code_and_counts_markdown_links(self) -> None:
        index = make_index(
            {
                "core/src/worker.rs": "fn main() {}\n",
                "docs/README.md": "[Architecture](architecture/overview.md)\n",
                "docs/architecture/overview.md": "# Overview\n\nNo outgoing links.\n",
                "docs/development/linked-out.md": "Back to [docs](../README.md#top).\n",
                "docs/lonely.md": "# Lonely\n\n`[not](a-link.md)` stays code.\n",
            }
        )

        issues = _check_orphan_pages(index, set())

        self.assertEqual([issue["source_path"] for issue in issues], ["docs/lonely.md"])


class SecretPatternTests(unittest.TestCase):
    def test_call_expression_is_not_an_assigned_secret(self) -> None:
        self.assertEqual(scan_text_for_secrets("  password: z.string().min(8)"), [])
        self.assertEqual(scan_text_for_secrets("password = read_password()"), [])
        self.assertEqual(scan_text_for_secrets("client = Client(api_key=gemini_api_key)"), [])
        self.assertEqual(scan_text_for_secrets("func load(session: URLSession) -> Void"), [])

    def test_types_paths_and_references_are_not_assigned_secrets(self) -> None:
        for line in (
            "    password: Option<AccessToken>,",
            "    _ url: UnsafePointer<CChar>?, _ login: UnsafePointer<CChar>?, _ password: UnsafePointer<CChar>?,",
            "    static func set(_ password: String?, user: String, for connectionID: String) throws {",
            "    let Ok(mut session) = qadren_core::ispmanager::Session::new(url, login, password) else {",
            "            match ispmanager::Session::new(url, login, password)",
            "        connectionID: entry.id, login: credentials.login, password: credentials.password",
            "    Request(connection_id: id, login: login, password: password, database_passwords: passwords)",
            "if token == expectedToken {",
        ):
            with self.subTest(line=line):
                self.assertEqual(scan_text_for_secrets(line), [])

    def test_go_short_assignment_and_quoted_words_are_detected(self) -> None:
        for line in ('password := "synthetic-value-123"', 'password: "plainwordsecret",', "secret=synthetic-value-abc;"):
            with self.subTest(line=line):
                self.assertEqual(scan_text_for_secrets(line)[0]["kind"], "assignment_secret")

    def test_literal_assigned_secrets_are_still_detected(self) -> None:
        for line in ('PASSWORD="synthetic-value-123"', "api_key=synthetic1234567890", "token: synthetic.value-123", "api_key=synthetic1234567890)"):
            with self.subTest(line=line):
                self.assertEqual(scan_text_for_secrets(line)[0]["kind"], "assignment_secret")


    def test_strong_formats_and_quoted_json_keys_are_detected(self) -> None:
        fixtures = {
            "bearer_header": "Authorization: Bearer " + "SymbolicPart123456789",
            "jwt": "eyJ" + "Header0001" + "." + "SyntheticPayload01" + "." + "FakeSig0001",
            "dsn_credential": "postgresql://" + "fixture-user" + ":" + "synthetic-123" + "@example.test/db",
            "assignment_secret": '{"pass' + 'word": "' + 'fixture-1234567' + '"}',
            "gitlab_token": "gl" + "pat-" + "A" * 22,
            "slack_token": "xo" + "xb-" + "A0-" * 8 + "Z",
        }
        for kind, fragment in fixtures.items():
            findings = scan_text_for_secrets(fragment)
            self.assertIn({"kind": kind, "line": 1}, findings)
            self.assertNotIn(fragment, repr(findings))

    def test_placeholders_and_uncredentialed_examples_remain_readable(self) -> None:
        for fragment in (
            "Authorization: Bearer <access-token>",
            "Authorization: Bearer $" + "{ACCESS_TOKEN}",
            "Connect to postgresql://db.example.test/database",
            '{"password": null}',
            "docs/api-token.md is excluded",
        ):
            self.assertEqual(scan_text_for_secrets(fragment), [], fragment)


if __name__ == "__main__":
    unittest.main()
