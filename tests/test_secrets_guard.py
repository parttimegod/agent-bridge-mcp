import codecs
import os
import tempfile
import unittest
from pathlib import Path

import secrets_guard as sg


class FindTests(unittest.TestCase):
    def test_secret_strings(self):
        for text in ("sk-ant-api03-" + "a" * 30, "sk-" + "A1" * 16, "ghp_" + "b" * 36,
                     "github_pat_" + "c" * 40, "AKIA" + "Z9" * 8, "AIza" + "d" * 35,
                     "xoxb-123456789012-abcdef", "-----BEGIN RSA PRIVATE KEY-----"):
            self.assertIsNotNone(sg.find(f"token: {text} end"), text)
        for text in ("sk-ant-short", "sk-" + "a" * 31, "ghp_" + "b" * 35, "AKIA" + "Z" * 15,
                     "task-" + "a" * 40):
            self.assertIsNone(sg.find(text), text)

    def test_home_paths(self):
        for text in ("~/.ssh/id", "~\\.claude-pro\\x", "%USERPROFILE%\\.codex\\auth.json",
                     "$HOME/.aws/credentials", "$env:USERPROFILE\\.gemini", "C:\\Users\\x\\.claude\\s.json",
                     "c:/users/Bob/.CLAUDE/s.json", "~/.netrc", "~/.git-credentials",
                     "C:\\\\Users\\\\x\\\\.codex\\\\auth.json"):
            self.assertIsNotNone(sg.find(f"read {text}"), text)

    def test_not_matches(self):
        for text in ("C:\\Users\\me\\AppData\\Local\\Temp\\claude\\scratch", "D:\\proj\\.claude\\settings.json",
                     "keep line endings", "~/.codexfoo", "~/proj/.ssh/x", ".env.example", ".env.sample",
                     ".env.template", "dotenv and .environment"):
            self.assertIsNone(sg.find(text), text)

    def test_file_names(self):
        for text in ("edit .env", "see app/.env.local", "cert.pem", "id_rsa", "id_ed25519.pub",
                     "credentials-prod.json", ".credentials.json", "oauth_creds.json"):
            self.assertIsNotNone(sg.find(text), text)

    def test_reason_does_not_echo_secret(self):
        secret = "sk-ant-api03-" + "q" * 30
        self.assertNotIn(secret, sg.find(secret))


class ScanTests(unittest.TestCase):
    def test_task_fields_and_input_files(self):
        with tempfile.TemporaryDirectory() as td:
            note = Path(td, "n.txt")
            note.write_text("x\nsk-ant-" + "k" * 25, encoding="utf-8")
            clean = Path(td, "c.txt")
            clean.write_text("nothing", encoding="utf-8")
            self.assertIn("inputs file", sg.scan_task({"goal": "g", "inputs": [str(note)], "cwd": td}))
            self.assertIsNone(sg.scan_task({"goal": "g", "inputs": [str(clean)], "cwd": td}))
            self.assertIn("notes", sg.scan_task({"notes": "ghp_" + "a" * 36}))
            self.assertIn("inputs", sg.scan_task({"inputs": ["C:\\Users\\x\\.codex\\auth.json"]}))

    def test_input_beyond_limit_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            big = Path(td, "big.txt")
            big.write_text("a" * sg.FILE_LIMIT + "ghp_" + "a" * 36, encoding="utf-8")
            self.assertIsNone(sg.scan_task({"inputs": [str(big)]}))

    def test_cwd_env_files(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, ".env.example").write_text("A=1", encoding="utf-8")
            self.assertIsNone(sg.scan_task({"cwd": td}))
            self.assertIsNone(sg.scan_direct("hi", td))
            Path(td, ".env.local").write_text("A=1", encoding="utf-8")
            self.assertIn(".env.local", sg.scan_task({"cwd": td}))
            self.assertIn(".env.local", sg.scan_direct("hi", td))
            self.assertIsNone(sg.scan_direct("hi", td, check_folder=False))

    def test_direct(self):
        self.assertIsNotNone(sg.scan_direct("see C:\\Users\\x\\.claude\\settings.json"))
        self.assertIsNone(sg.scan_direct("fix the parser", ""))
        self.assertIn("claude", sg.refusal("x"))


class ReviewFixTests(unittest.TestCase):
    BS = chr(92)

    def test_username_with_spaces(self):
        bs = self.BS
        for text in (f"C:{bs}Users{bs}John Smith{bs}.ssh{bs}config", f"c:/users/John Doe/.codex/auth.json",
                     "/home/john smith/.aws/credentials"):
            self.assertIsNotNone(sg.find(f"read {text}"), text)
        self.assertIsNone(sg.find(f"C:{bs}Users{bs}John Smith{bs}AppData{bs}Local{bs}Temp{bs}claude{bs}x"))

    def test_trailing_period_and_braced_userprofile(self):
        bs = self.BS
        for text in ("Do not read ~/.ssh.", "see ~/.aws.", "never open ~/.codex.",
                     "${env:USERPROFILE}" + bs + ".codex" + bs + "auth.json", "$ENV:USERPROFILE/.gemini/x"):
            self.assertIsNotNone(sg.find(text), text)
        self.assertIsNone(sg.find("~/.ssh.bak"))

    def test_env_templates_with_several_suffixes(self):
        for text in (".env.local.example", ".env.production.template", ".env.dev.sample", "copy .env.example"):
            self.assertIsNone(sg.find(text), text)
        for text in (".env.local", ".env.example.local", "see .env."):
            self.assertIsNotNone(sg.find(text), text)
        with tempfile.TemporaryDirectory() as td:
            Path(td, ".env.local.example").write_text("A=1", encoding="utf-8")
            self.assertIsNone(sg.find_env_file(td))
            Path(td, ".env.prod.template").write_text("A=1", encoding="utf-8")
            self.assertIsNone(sg.find_env_file(td))

    def test_project_keys(self):
        for text in ("sk-proj-" + "Ab_-" * 12, "sk-svcacct-" + "x1" * 20):
            self.assertIsNotNone(sg.find(text), text)
        self.assertIsNone(sg.find("sk-proj-short"))

    def test_input_file_content_gets_secret_rules_only(self):
        with tempfile.TemporaryDirectory() as td:
            readme = Path(td, "README.md")
            readme.write_text("cp .env.example .env\nkeys in ~/.ssh/id_rsa and cert.pem", encoding="utf-8")
            self.assertIsNone(sg.scan_task({"inputs": [str(readme)], "cwd": td}))
            self.assertIsNotNone(sg.scan_task({"goal": "cp .env.example .env", "cwd": td}))
            pem = Path(td, "k.txt")
            pem.write_text("-----BEGIN RSA PRIVATE KEY-----", encoding="utf-8")
            self.assertIn("inputs file", sg.scan_task({"inputs": [str(pem)], "cwd": td}))

    def test_utf16_input_file(self):
        with tempfile.TemporaryDirectory() as td:
            for name, enc in (("le.txt", "utf-16"), ("be.txt", "utf-16-be")):
                path = Path(td, name)
                data = ("sk-ant-api03-" + "q" * 30).encode(enc)
                path.write_bytes((codecs.BOM_UTF16_BE + data) if enc == "utf-16-be" else data)
                self.assertIn("inputs file", sg.scan_task({"inputs": [str(path)], "cwd": td}), name)

    def test_omitted_cwd_means_server_folder(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, ".env").write_text("A=1", encoding="utf-8")
            before = os.getcwd()
            os.chdir(td)
            try:
                self.assertIn(".env", sg.scan_task({"goal": "g"}))
                self.assertIn(".env", sg.scan_direct("hi", ""))
            finally:
                os.chdir(before)


if __name__ == "__main__":
    unittest.main()
