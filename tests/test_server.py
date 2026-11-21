from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import threading
import sys
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from datetime import datetime
from contextlib import nullcontext

import server
from unittest.mock import patch, Mock

_REAL_ENSURE_OLLAMA = server._ensure_ollama
_REAL_CODEX_MCP_NAMES = server._codex_mcp_names
_REAL_AGY_QUOTA = server._agy_quota
_TEST_ROOT = None
_TEST_PATCHES = []


def setUpModule():
    global _TEST_ROOT
    _TEST_ROOT = tempfile.TemporaryDirectory()
    root = Path(_TEST_ROOT.name)
    config = root / "config.json"
    config.write_text(json.dumps({"worker_notes_file": str(root / "notes.md"),
                                  "claude_config_dir": str(root / "claude")}), encoding="utf-8")
    _TEST_PATCHES.extend([
        patch.object(server, "CURRENT_DEPTH", 0),
        patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(root / "data")}),
        patch.object(server, "CONFIG_PATH", config),
        patch.object(server, "_ensure_ollama", return_value={"ok": True}),
        patch.object(server, "AI_CODING_ROOT", root),
        patch.object(server, "_codex_mcp_names", return_value=[]),
        patch.object(server, "_agy_quota", return_value=None),
        patch.object(server, "_budget_readers", return_value={}),
        patch.object(server, "_ollama_status", return_value=(False, [])),
    ])
    for item in _TEST_PATCHES:
        item.start()


def tearDownModule():
    for item in reversed(_TEST_PATCHES):
        item.stop()
    _TEST_ROOT.cleanup()


class InMemoryHTTPServer:
    def __init__(self, address, handler):
        self.server_address = ("127.0.0.1", 12345)
        self.handler = handler
        self.patcher = patch.object(server.urllib.request, "urlopen", self.urlopen)
        self.patcher.start()

    def urlopen(self, request, timeout=None):
        instance = object.__new__(self.handler)
        instance.path = request.full_url.split(":12345")[-1]
        body = request.data or b""
        instance.headers = {"content-length": str(len(body))}
        instance.rfile = io.BytesIO(body)
        instance.wfile = io.BytesIO()
        instance.send_response = lambda *a: None
        instance.send_header = lambda *a: None
        instance.end_headers = lambda: None
        if request.get_method() == "POST":
            instance.do_POST()
        else:
            instance.do_GET()
        instance.wfile.seek(0)
        return instance.wfile

    def serve_forever(self):
        pass

    def shutdown(self):
        pass

    def server_close(self):
        self.patcher.stop()


class FakeOllamaHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        if self.path == "/api/tags":
            self._send({"models": [{"name": "test-worker:9b"}]})
            return
        if self.path == "/api/version":
            self._send({"version": "0.40.11"})
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path == "/api/chat":
            prompt = body["messages"][-1]["content"]
            self._send(
                {
                    "model": body["model"],
                    "message": {"role": "assistant", "content": f"ok:{prompt}"},
                    "prompt_eval_count": 10,
                    "eval_count": 5,
                    "eval_duration": 100_000_000,
                    "done_reason": "stop",
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def _send(self, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class AgentBridgeTests(unittest.TestCase):
    def test_mcp_server_is_real_runtime(self):
        self.assertNotEqual(server.FastMCP.__module__, "server")

    def test_recursion_depth_guard_blocks_when_exceeded(self):
        old_depth, old_max = server.CURRENT_DEPTH, server.MAX_DEPTH
        server.CURRENT_DEPTH = 2
        server.MAX_DEPTH = 2
        try:
            err = server._check_depth()
            self.assertIsNotNone(err)
            self.assertEqual(err["error"], "RECURSION_LIMIT_REACHED")
        finally:
            server.CURRENT_DEPTH = old_depth
            server.MAX_DEPTH = old_max

    def test_claude_worker_env_uses_separate_profile(self):
        old = os.environ.get("AGENT_BRIDGE_CLAUDE_CONFIG_DIR")
        try:
            os.environ["AGENT_BRIDGE_CLAUDE_CONFIG_DIR"] = r"C:\profiles\.claude-pro"
            extra, remove = server._claude_worker_env()
            self.assertEqual(extra["CLAUDE_CONFIG_DIR"], r"C:\profiles\.claude-pro")
            self.assertIn("ANTHROPIC", remove)
            self.assertIn("CLAUDE", remove)
        finally:
            if old is None:
                os.environ.pop("AGENT_BRIDGE_CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["AGENT_BRIDGE_CLAUDE_CONFIG_DIR"] = old

    def test_claude_worker_env_strips_parent_auth(self):
        run = server._run_subprocess
        async def child(cmd, cwd, prompt, timeout, **kwargs):
            script = "import os,json; print(json.dumps({'result': json.dumps(dict(os.environ))}))"
            return await run([sys.executable, "-c", script], cwd, prompt, timeout, **kwargs)
        parent = {"ANTHROPIC_BASE_URL": "parent", "CLAUDE_CODE_OAUTH_TOKEN": "parent",
                  "USE_LOCAL_OAUTH_TOKEN": "parent", "USE_STAGING_OAUTH_TOKEN": "parent",
                  "CUSTOM_SECRET": "parent", "CLAUDE_CODE_GIT_BASH_PATH": "keep"}
        config = {"claude_allow_orchestrator_account": True,
                  "strip_env_prefixes": ["USE_LOCAL_OAUTH", "USE_STAGING_OAUTH", "CUSTOM_"]}
        with patch.dict(os.environ, parent), patch.object(server, "_load_config", return_value=config), patch.object(server, "_resolve_claude", return_value="unused"), patch.object(server, "_run_subprocess", child):
            result = asyncio.run(server._run_claude("environment probe"))
        self.assertTrue(result["ok"], result)
        env = json.loads(result["output"])
        for key in parent:
            if key != "CLAUDE_CODE_GIT_BASH_PATH":
                self.assertNotIn(key, env)
        self.assertEqual(env["CLAUDE_CODE_GIT_BASH_PATH"], "keep")

    def test_parse_claude_and_agy_and_opencode_outputs(self):
        c = server._parse_claude_output(
            {"ok": True, "returncode": 0, "stdout": json.dumps({"result": "CLAUDE_DONE", "is_error": False}), "stderr": "", "duration_seconds": 1.2}
        )
        self.assertTrue(c["ok"])
        self.assertEqual(c["output"], "CLAUDE_DONE")

        c_auth = server._parse_claude_output(
            {"ok": False, "returncode": 1, "stdout": "Not logged in ÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬Ãƒâ€¦Ã‚Â¡ÃƒÆ’Ã†â€™ÃƒÂ¢Ã¢â€šÂ¬Ã…Â¡ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â· Please run /login", "stderr": "", "duration_seconds": 0.3}
        )
        self.assertFalse(c_auth["ok"])
        self.assertEqual(c_auth["error"], "WORKER_ERROR")

        a = server._parse_agy_output(
            {"ok": True, "returncode": 0, "stdout": json.dumps({"status": "SUCCESS", "response": "AGY_DONE", "conversation_id": "id1"}), "stderr": "", "duration_seconds": 2.0}
        )
        self.assertTrue(a["ok"])
        self.assertEqual(a["output"], "AGY_DONE")

        oc_lines = "\n".join([
            json.dumps({"type": "text", "sessionID": "s1", "part": {"text": "hello "}}),
            json.dumps({"type": "text", "sessionID": "s1", "part": {"text": "world"}}),
        ])
        oc = server._parse_opencode_output({"ok": True, "returncode": 0, "stdout": oc_lines, "stderr": "", "duration_seconds": 3.0})
        self.assertTrue(oc["ok"])
        self.assertEqual(oc["output"], "hello world")

        oc_err = server._parse_opencode_output(
            {
                "ok": False,
                "returncode": 1,
                "stdout": json.dumps({"type": "error", "sessionID": "s2", "error": {"type": "provider.no-route", "message": "Model unavailable: ollama/gpt-oss:20b"}}),
                "stderr": "",
                "duration_seconds": 1.0,
            }
        )
        self.assertFalse(oc_err["ok"])
        self.assertEqual(oc_err["error"], "WORKER_ERROR")
        self.assertIn("Model unavailable", oc_err["detail"])

    def test_local_agent_and_parallel_dispatch_against_fake_ollama(self):
        httpd = InMemoryHTTPServer(("127.0.0.1", 0), FakeOllamaHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        old_root = server.OLLAMA_API_ROOT
        server.OLLAMA_API_ROOT = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            out = json.loads(
                asyncio.run(
                    server.run_parallel_agents(
                        [
                            {"id": "p1", "agent": "local", "prompt": "alpha", "model": "test-worker:9b"},
                            {"id": "p2", "agent": "local", "prompt": "beta", "model": "test-worker:9b"},
                        ]
                    )
                )
            )
            self.assertEqual(out["count"], 2)
            self.assertTrue(out["results"][0]["ok"])
            self.assertEqual(out["results"][0]["output"], "ok:alpha")
            self.assertEqual(out["results"][1]["output"], "ok:beta")
            self.assertEqual(out["results"][0]["meta"]["tokens_per_sec"], 50.0)
        finally:
            server.OLLAMA_API_ROOT = old_root
            httpd.shutdown()
            httpd.server_close()

    def test_invalid_cwd_rejected_cleanly(self):
        out = json.loads(asyncio.run(server.delegate_codex("hi", cwd=r"Z:\__definitely_does_not_exist_12345__")))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "INVALID_CWD")

    def test_gptoss_defaults_to_low_think_and_surfaces_empty_token_limit(self):
        seen_payloads = []

        class CapturingHandler(FakeOllamaHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen_payloads.append(body)
                if body["options"].get("num_predict") == 64:
                    self._send(
                        {
                            "model": body["model"],
                            "message": {"role": "assistant", "content": "", "thinking": "cut off"},
                            "prompt_eval_count": 10,
                            "eval_count": 64,
                            "eval_duration": 100_000_000,
                            "done_reason": "length",
                        }
                    )
                    return
                self._send(
                    {
                        "model": body["model"],
                        "message": {"role": "assistant", "content": "OK"},
                        "prompt_eval_count": 10,
                        "eval_count": 5,
                        "eval_duration": 100_000_000,
                        "done_reason": "stop",
                    }
                )

        httpd = InMemoryHTTPServer(("127.0.0.1", 0), CapturingHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        old_root = server.OLLAMA_API_ROOT
        server.OLLAMA_API_ROOT = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            ok_res = server._ollama_chat_sync("gpt-oss:20b", "hi", "", 0.2, 512, 30, None)
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["output"], "OK")
            self.assertEqual(seen_payloads[-1]["think"], "low")

            err_res = server._ollama_chat_sync("gpt-oss:20b", "hi", "", 0.2, 64, 30, False)
            self.assertFalse(err_res["ok"])
            self.assertEqual(err_res["error"], "EMPTY_OUTPUT_TOKEN_LIMIT")
            self.assertEqual(seen_payloads[-1]["think"], "low")
        finally:
            server.OLLAMA_API_ROOT = old_root
            httpd.shutdown()
            httpd.server_close()

    def test_codex_worker_disables_subagents(self):
        captured = {}

        async def fake_run(cmd, *args, **kwargs):
            captured["cmd"] = cmd
            return {"ok": True, "returncode": 0, "stdout": "OK", "stderr": "", "duration_seconds": 0.1}

        saved = (server._resolve_codex_cmd, server._run_subprocess)
        server._resolve_codex_cmd = lambda: ["codex"]
        server._run_subprocess = fake_run
        try:
            with tempfile.TemporaryDirectory() as td:
                out = asyncio.run(server._run_codex("hi", cwd=td))
            self.assertTrue(out["ok"])
            cmd = captured["cmd"]
            for flag in ("agents.enabled=false", "features.multi_agent=false", "features.multi_agent_v2=false",
                         "features.network_proxy=false"):
                self.assertIn(flag, cmd)
                self.assertEqual(cmd[cmd.index(flag) - 1], "-c")
        finally:
            server._resolve_codex_cmd, server._run_subprocess = saved

    def test_local_workspace_prompt_includes_worker_rules(self):
        captured = {}

        async def fake_run(cmd, *args, **kwargs):
            captured["cmd"] = cmd
            line = json.dumps({"type": "text", "sessionID": "s1", "part": {"text": "done"}})
            return {"ok": True, "returncode": 0, "stdout": line, "stderr": "", "duration_seconds": 0.1}

        saved = (server._resolve_opencode, server._run_subprocess, server._ensure_ollama, server.CONFIG_PATH)
        with tempfile.TemporaryDirectory() as td:
            rules = Path(td) / "rules.md"
            rules.write_text("RULES-CANARY-42", encoding="utf-8")
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"local_worker_rules_file": str(rules)}), encoding="utf-8")
            server._resolve_opencode = lambda: "opencode-cli.exe"
            server._run_subprocess = fake_run
            server._ensure_ollama = lambda: {"ok": True}
            server.CONFIG_PATH = cfg
            try:
                out = asyncio.run(server._run_local("do it", cwd=td, model="test-worker:9b", mode="workspace"))
                self.assertTrue(out["ok"])
                prompt_arg = captured["cmd"][-1]
                self.assertTrue(prompt_arg.startswith(server.DELEGATION_GUARD_HEADER))
                self.assertIn("RULES-CANARY-42", prompt_arg)
                self.assertTrue(prompt_arg.endswith("do it"))
            finally:
                server._resolve_opencode, server._run_subprocess, server._ensure_ollama, server.CONFIG_PATH = saved


class FoundationTests(unittest.TestCase):
    def test_prompt_file_and_validation(self):
        async def fake(**kwargs):
            return {"ok": True, "output": kwargs["prompt"]}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_run_codex", fake):
            file = Path(td) / "prompt.txt"
            file.write_text("file\x00text", encoding="utf-8")
            result = asyncio.run(server._delegate("codex", "hello", {"cwd": td, "prompt_file": str(file)}))
            self.assertEqual(result["output"], "hello\n\nfiletext")
            self.assertRegex(result["id"], r"^[0-9a-f]{10}$")
            for path in (str(Path(td) / "missing"), "relative.txt"):
                self.assertEqual(asyncio.run(server._delegate("codex", "", {"cwd": td, "prompt_file": path}))["error"], "PROMPT_FILE_INVALID")
            file.write_bytes(b"x" * 200001)
            self.assertEqual(asyncio.run(server._delegate("codex", "", {"cwd": td, "prompt_file": str(file)}))["error"], "PROMPT_FILE_INVALID")

    def test_parallel_defaults_invalid_values_and_isolation(self):
        seen = []
        async def fake(**kwargs):
            if kwargs["prompt"] == "raise":
                raise RuntimeError("canary")
            seen.append(kwargs)
            return {"ok": True, "output": "OK"}
        with patch.object(server, "_run_codex", fake):
            results = json.loads(asyncio.run(server.run_parallel_agents([
                {"agent": "codex", "prompt": "raise"},
                {"agent": "codex", "prompt": "good", "timeout_seconds": None, "odd": 1},
                {"agent": "codex", "prompt": "bad", "timeout_seconds": "10m"}, 42,
            ])))["results"]
        self.assertEqual([r["error"] for r in results], ["INTERNAL_ERROR", None, "INVALID_TASK", "INVALID_TASK"])
        self.assertEqual(seen[0]["timeout_seconds"], 360)
        self.assertIn("ignored unknown keys", results[1]["warnings"][0])

    def test_read_write_empty_and_mode_policy(self):
        async def fake(**kwargs):
            return {"ok": True, "output": ""}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_run_codex", fake):
            self.assertEqual(asyncio.run(server._delegate("codex", "x", {}))["error"], "EMPTY_OUTPUT")
            result = asyncio.run(server._delegate("codex", "x", {"mode": "workspace-write", "cwd": td}))
            self.assertTrue(result["ok"])
            self.assertTrue(any("EMPTY_OUTPUT" in w for w in result["warnings"]))
        self.assertEqual(asyncio.run(server._delegate("claude", "x", {"mode": "bypassPermissions"}))["error"], "MODE_NOT_ALLOWED")

    def test_multiline_json_after_banner(self):
        self.assertEqual(server._extract_last_json_object('banner\n{\n "result": {"x": 2}\n}'), {"result": {"x": 2}})

    def test_child_env_is_pure(self):
        with patch.dict(os.environ, {"CLAUDE_TOKEN": "secret", "ANTHROPIC_KEY": "secret"}):
            env = server._child_env({"SAFE": "yes"}, ("CLAUDE", "ANTHROPIC"))
            self.assertNotIn("CLAUDE_TOKEN", env)
            self.assertNotIn("ANTHROPIC_KEY", env)
            self.assertEqual(os.environ["CLAUDE_TOKEN"], "secret")
            self.assertEqual(env["SAFE"], "yes")

    def test_process_returns_before_inherited_stream_closes(self):
        child = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(1.5)']); print('DONE', flush=True)"
        started = time.monotonic()
        result = asyncio.run(server._run_subprocess([sys.executable, "-c", child], str(server.PROJECT_DIR), "", 1))
        self.assertTrue(result["ok"], result)
        self.assertIn("DONE", result["stdout"])
        self.assertLess(time.monotonic() - started, 3.5)

    def test_process_timeout_has_partial_output(self):
        result = asyncio.run(server._run_subprocess(
            [sys.executable, "-c", "import time; print('partial', flush=True); time.sleep(30)"],
            str(server.PROJECT_DIR), "", 0.2))
        self.assertEqual(result["error"], "TIMEOUT")
        self.assertIn("partial", result["stdout"])

    def test_cancelling_process_kills_child(self):
        async def check():
            real_spawn = asyncio.create_subprocess_exec
            spawned = []
            async def capture(*args, **kwargs):
                process = await real_spawn(*args, **kwargs)
                spawned.append(process)
                return process
            with patch.object(server.asyncio, "create_subprocess_exec", capture):
                task = asyncio.create_task(server._run_subprocess(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    str(server.PROJECT_DIR), "", 60))
                while not spawned:
                    await asyncio.sleep(0.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(spawned[0].wait(), 3)
                self.assertIsNotNone(spawned[0].returncode)
        asyncio.run(check())


class WorkerTests(unittest.TestCase):
    def test_claude_modes_sessions_budget_allowed_commands(self):
        captured = []
        async def fake(cmd, *args, **kwargs):
            captured.append((cmd, kwargs))
            return {"ok": True, "returncode": 0, "stdout": '{"result":"OK","is_error":false}', "stderr": ""}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_resolve_claude", return_value="claude"), patch.object(server, "_run_subprocess", fake):
            for mode, expected in (("read", "dontAsk"), ("plan", "dontAsk"), ("edit", "acceptEdits"), ("acceptEdits", "acceptEdits"), ("auto", "auto"), ("default", "manual")):
                result = asyncio.run(server._run_claude("hi", td, permission_mode=mode, max_budget_usd=1.2, allowed_commands="dotnet test,git diff"))
                self.assertTrue(result["ok"], result)
                cmd, env = captured[-1]
                self.assertEqual(cmd[cmd.index("--permission-mode") + 1], expected)
                self.assertIn("--tools", cmd)
                self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "user")
                self.assertIn("Bash(dotnet test *)", cmd[cmd.index("--allowedTools") + 1])
                self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "1.2")
                self.assertIn("--session-id", cmd)
                self.assertEqual(result["session_id"], cmd[cmd.index("--session-id") + 1])
                self.assertEqual(env["env_extra"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")
                self.assertNotEqual(cmd[-2], "--tools")
            result = asyncio.run(server._run_claude("hi", td, resume_session_id="prior"))
            self.assertIn("--resume", captured[-1][0])
            self.assertNotIn("--session-id", captured[-1][0])
            self.assertEqual(result["session_id"], "prior")

    def test_claude_missing_profile_and_timeout_session(self):
        with patch.object(server, "_claude_profile_dir", return_value=""), patch.object(server, "_load_config", return_value={}):
            result = asyncio.run(server._run_claude("hi"))
            self.assertEqual(result["error"], "WORKER_PROFILE_MISSING")
            self.assertTrue(result["session_id"])
        async def timeout(*a, **kw):
            return {"ok": False, "error": "TIMEOUT", "stdout": "", "stderr": ""}
        with patch.object(server, "_resolve_claude", return_value="claude"), patch.object(server, "_run_subprocess", timeout):
            result = asyncio.run(server._run_claude("hi"))
            self.assertEqual(result["error"], "TIMEOUT")
            self.assertTrue(result["session_id"])

    def test_claude_parsing_classes_and_metadata(self):
        def parse(payload, ok=False):
            return server._parse_claude_output({"ok": ok, "returncode": 0 if ok else 1, "stdout": json.dumps(payload), "stderr": ""})
        self.assertTrue(parse({"result": 'quoted Not logged in', "is_error": False}, True)["ok"])
        for payload, error in [
            ({"subtype": "error_max_budget_usd", "result": None}, "BUDGET_EXHAUSTED"),
            ({"subtype": "error_max_turns"}, "MAX_TURNS"),
            ({"api_error_status": 429}, "QUOTA_EXHAUSTED"),
            ({"api_error_status": 403}, "AUTH_REQUIRED"),
            ({"is_error": True, "result": "usage limit reached"}, "QUOTA_EXHAUSTED"),
            ({"is_error": True, "result": "Please run /login"}, "AUTH_REQUIRED")]:
            result = parse(payload)
            self.assertEqual(result["error"], error)
        result = parse({"is_error": False, "result": None, "session_id": "s", "num_turns": 2,
                        "total_cost_usd": 0.25, "modelUsage": {"haiku": {"inputTokens": 4, "outputTokens": 2}},
                        "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "python test"}}],
                        "subagent_stats": {"spawned": 1}}, True)
        self.assertEqual(result["output"], "")
        self.assertEqual(result["models_used"], ["haiku"])
        self.assertEqual(result["usage"], {"input": 4, "output": 2, "cost_usd": 0.25})
        self.assertEqual(len(result["warnings"]), 2)
        self.assertEqual(result["meta"]["permission_denials"], 1)

    def test_config_can_allow_bypass(self):
        async def fake(**kw):
            return {"ok": True, "output": "OK"}
        config = {"allowed_modes": {"claude": ["bypassPermissions"]}, "claude_allow_orchestrator_account": True}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_load_config", return_value=config), patch.object(server, "_run_claude", fake):
            result = asyncio.run(server._delegate("claude", "hi", {"mode": "bypassPermissions", "cwd": td}))
            self.assertTrue(result["ok"])

    def test_parallel_claude_parameter_aliases_reach_command(self):
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": '{"result":"OK"}'}
        with patch.object(server, "_resolve_claude", return_value="claude"), patch.object(server, "_run_subprocess", fake):
            result = json.loads(asyncio.run(server.run_parallel_agents([
                {"agent": "claude", "prompt": "hi", "permission_mode": "plan", "reasoning_effort": "low"}])))
        self.assertTrue(result["results"][0]["ok"])
        self.assertIn("dontAsk", captured[0])
        self.assertEqual(captured[0][captured[0].index("--effort") + 1], "low")

    def test_codex_events_flags_mcp_effort_and_error_items(self):
        captured = []
        events = [
            {"type": "item.completed", "item": {"type": "error", "message": "harmless notice"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "ANSWER"}},
            {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3, "cached_input_tokens": 2, "cache_write_input_tokens": 1}},
            {"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 1}},
        ]
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": "\n".join(map(json.dumps, events)), "stderr": ""}
        with patch.object(server, "_resolve_codex_cmd", return_value=["codex"]), patch.object(server, "_run_subprocess", fake), patch.object(server, "_codex_mcp_names", return_value=["x", "y", "agent-bridge", "local-llm"]):
            result = asyncio.run(server._run_codex("hi", mcp_servers="x,agent-bridge,local-llm"))
            self.assertEqual(result["output"], "ANSWER")
            self.assertEqual(result["usage"], {"input": 9, "output": 4, "cache_read": 2, "cache_write": 1})
            self.assertEqual(result["meta"]["effort"], "medium")
            cmd = captured[-1]
            self.assertIn("--json", cmd)
            self.assertEqual(cmd[cmd.index("--disable") + 1], "plugins")
            self.assertNotIn("mcp_servers.x.enabled=false", cmd)
            for name in ("y", "agent-bridge", "local-llm"):
                self.assertIn(f"mcp_servers.{name}.enabled=false", cmd)
            asyncio.run(server._run_codex("hi"))
            self.assertIn("mcp_servers.x.enabled=false", captured[-1])

    def test_antigravity_envelope_settings_and_resume(self):
        captured = {}
        async def fake(cmd, *a, **kw):
            captured["cmd"] = cmd
            return {"ok": True, "returncode": 0, "stdout": json.dumps({
                "status": "SUCCESS", "response": "OK", "conversation_id": "c1",
                "usage": {"input_tokens": 3, "output_tokens": 2, "cache_read_tokens": 1},
                "denied_actions": ["edit"], "finished_reason": "print_timeout"}),
                "stderr": "warning: notice\n[agy] info"}
        with patch.object(server, "_resolve_agy", return_value="agy"), patch.object(server, "_run_subprocess", fake), patch.object(server, "_load_config", return_value={"antigravity_models": ["a", "b"]}), patch.object(server, "_load_cooldowns", return_value={"antigravity:a": {"until": time.time()+30}}):
            result = asyncio.run(server._run_antigravity("hi", resume_session_id="prior"))
        self.assertEqual(captured["cmd"][captured["cmd"].index("--model") + 1], "b")
        self.assertIn("mcp(agent-bridge/*)", captured["cmd"][captured["cmd"].index("--settings") + 1])
        self.assertIn("--conversation", captured["cmd"])
        self.assertEqual(result["session_id"], "c1")
        self.assertEqual(result["usage"], {"input": 3, "output": 2, "cache_read": 1})
        self.assertEqual(len(result["warnings"]), 4)
        raw = server._parse_agy_output({"ok": True, "stdout": '{"answer": 42}'})
        self.assertEqual(raw["output"], '{"answer": 42}')

    def test_antigravity_empty_modes(self):
        async def fake(**kw):
            return {"ok": True, "output": ""}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_run_antigravity", fake):
            read = asyncio.run(server._delegate("agy", "x", {"mode": "plan", "cwd": td}))
            edit = asyncio.run(server._delegate("agy", "x", {"mode": "accept-edits", "cwd": td}))
        self.assertEqual(read["error"], "EMPTY_OUTPUT")
        self.assertTrue(edit["ok"])
        self.assertTrue(any("EMPTY_OUTPUT" in w for w in edit["warnings"]))

    def test_local_modes_permissions_context_defaults_and_limits(self):
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append((cmd, kw))
            return {"ok": True, "returncode": 0, "stdout": '{"type":"text","part":{"text":"OK"}}', "stderr": ""}
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"OLLAMA_CONTEXT_LENGTH": "12345"}), patch.object(server, "_resolve_opencode", return_value="opencode-cli.exe"), patch.object(server, "_run_subprocess", fake), patch.object(server, "_load_config", return_value={"default_local_workspace_model": "workspace-model", "ollama_context_length": 12345}):
            self.assertEqual(asyncio.run(server._run_local("hi", cwd=td, mode=" Workspace "))["error"], "INVALID_ARGUMENT")
            for mode, effect in (("Workspace", "deny"), ("workspace-write", "allow")):
                result = asyncio.run(server._run_local("hi", cwd=td, mode=mode, max_tokens=777))
                self.assertTrue(result["ok"])
                cmd, kwargs = captured[-1]
                config = json.loads(kwargs["env_extra"]["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(config["providers"]["ollama"]["models"]["workspace-model"]["limit"], {"context": 12345, "output": 777})
                permissions = config["agents"]["bridgeworker"]["permissions"]
                self.assertEqual(next(p["effect"] for p in permissions if p["action"] == "shell"), effect)
                self.assertIn("OPENCODE_", kwargs["env_remove_prefixes"])
            self.assertEqual(asyncio.run(server._run_local("x", mode="typo"))["error"], "INVALID_MODE")
            self.assertEqual(asyncio.run(server._run_local("x" * 24001, mode="workspace"))["error"], "PROMPT_TOO_LONG")
        with patch.object(server, "_ensure_ollama", return_value={"ok": False, "error": "offline"}):
            self.assertEqual(asyncio.run(server._run_local("x"))["error"], "OLLAMA_UNAVAILABLE")

    def test_local_legacy_permissions_and_tool_event_count(self):
        captured = {}
        async def fake(cmd, *a, **kw):
            captured.update(kw)
            return {"ok": True, "returncode": 0, "stdout": '{"type":"tool_use"}\n{"type":"text","part":{"text":"OK"}}',
                    "stderr": "auto-rejecting command"}
        with patch.object(server, "_resolve_opencode", return_value="opencode.exe"), patch.object(server, "_run_subprocess", fake):
            result = asyncio.run(server._run_local("hi", mode="workspace"))
        config = json.loads(captured["env_extra"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(config["permission"]["bash"], "deny")
        self.assertEqual(result["meta"]["tool_calls"], 1)
        self.assertTrue(result["warnings"])

    def test_reset_time_formats(self):
        now = time.time()
        self.assertAlmostEqual(server._reset_time("Resets in 92h43m9s", now) - now, 92*3600+43*60+9)
        self.assertEqual(datetime.fromtimestamp(server._reset_time("try again at Nov 18th, 2026 1:26 AM.")).hour, 1)
        self.assertGreater(server._reset_time("try again at 10:56 AM.", now), now)


class WriterTests(unittest.TestCase):
    def test_write_cwd_restrictions_and_fallback(self):
        for agent, mode in (("codex", "workspace-write"), ("claude", "edit"), ("local", "workspace-write")):
            self.assertEqual(asyncio.run(server._delegate(agent, "hi", {"mode": mode}))["error"], "CWD_REQUIRED")
            self.assertEqual(asyncio.run(server._delegate(agent, "hi", {"mode": mode, "cwd": str(Path.home())}))["error"], "CWD_NOT_ALLOWED")
        with patch.object(server.Path, "cwd", side_effect=OSError("gone")):
            self.assertIsNone(server._validate_cwd("")[1])

    def test_same_nested_lock_busy_and_waiting_serializes(self):
        async def scenario(root):
            entered, release = asyncio.Event(), asyncio.Event()
            active, peak = 0, 0
            async def fake(**kw):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                entered.set()
                await release.wait()
                active -= 1
                return {"ok": True, "output": "OK"}
            with patch.object(server, "_run_codex", fake), patch.object(server, "_run_antigravity", fake):
                owner = asyncio.create_task(server._delegate("codex", "one", {"mode": "workspace-write", "cwd": root}))
                await entered.wait()
                for path in (root, str(Path(root) / "nested")):
                    busy = await server._delegate("antigravity", "two", {"mode": "accept-edits", "cwd": path})
                    self.assertEqual(busy["error"], "CWD_BUSY")
                    self.assertIn("codex run", busy["detail"])
                waiter = asyncio.create_task(server._delegate("antigravity", "three",
                    {"mode": "accept-edits", "cwd": root, "timeout_seconds": 3}, wait_for_lock=True))
                await asyncio.sleep(0.05)
                release.set()
                first, second = await asyncio.gather(owner, waiter)
                self.assertTrue(first["ok"])
                self.assertTrue(second["ok"])
                self.assertGreaterEqual(second["waited_seconds"], 0.5)
                self.assertEqual(peak, 1)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "nested").mkdir()
            asyncio.run(scenario(td))

    def test_unrelated_writers_overlap_and_cancel_releases_lock(self):
        async def scenario(first, second):
            both, release = asyncio.Event(), asyncio.Event()
            active = 0
            async def fake(**kw):
                nonlocal active
                active += 1
                if active == 2:
                    both.set()
                try:
                    await release.wait()
                    return {"ok": True, "output": "OK"}
                finally:
                    active -= 1
            with patch.object(server, "_run_codex", fake):
                tasks = [asyncio.create_task(server._delegate("codex", "hi", {"mode": "workspace-write", "cwd": path})) for path in (first, second)]
                await asyncio.wait_for(both.wait(), 2)
                tasks[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await tasks[0]
                release.set()
                self.assertTrue((await tasks[1])["ok"])
                self.assertFalse(list((server._data_dir() / "locks").glob("*.json")))
        with tempfile.TemporaryDirectory() as td:
            first, second = Path(td) / "a", Path(td) / "b"
            first.mkdir(); second.mkdir()
            asyncio.run(scenario(str(first), str(second)))

    def test_stale_writer_lock_removed(self):
        with tempfile.TemporaryDirectory() as td:
            record = {"path": server._normal_path(td), "id": "dead", "agent": "codex", "pid": 999999999, "started": time.time()}
            locks = server._data_dir() / "locks"
            locks.mkdir(exist_ok=True)
            stale = locks / "stale.json"
            stale.write_text(json.dumps(record), encoding="utf-8")
            prepared = server._prepare("codex", "hi", {"cwd": td, "mode": "workspace-write"})
            lock, owner = server._try_writer_lock(prepared)
            self.assertIsNone(owner)
            self.assertFalse(stale.exists())
            lock.unlink()

    def test_scan_diff_changes_and_timeout_warning(self):
        async def scenario(td):
            async def fake(**kw):
                (Path(td) / "new.txt").write_text("partial", encoding="utf-8")
                return {"ok": False, "error": "TIMEOUT", "output": "", "_started": True}
            with patch.object(server, "_run_codex", fake):
                result = await server._delegate("codex", "write", {"mode": "workspace-write", "cwd": td})
            self.assertEqual(result["files_changed"]["method"], "scan")
            self.assertEqual(result["files_changed"]["files"], ["new.txt"])
            self.assertTrue(any("partial edits" in warning for warning in result["warnings"]))
        with tempfile.TemporaryDirectory() as td:
            asyncio.run(scenario(td))

    def test_agy_plan_changes_are_reported(self):
        with tempfile.TemporaryDirectory() as td:
            async def fake(**kw):
                (Path(td) / "unexpected.txt").write_text("oops", encoding="utf-8")
                return {"ok": True, "output": "OK"}
            with patch.object(server, "_run_antigravity", fake):
                result = asyncio.run(server._delegate("agy", "hi", {"cwd": td}))
            self.assertEqual(result["files_changed"]["count"], 1)
            self.assertIn("UNEXPECTED_FILE_CHANGES", result["warnings"][0])

    @unittest.skipUnless(server.shutil.which("git"), "git unavailable")
    def test_git_snapshot_dirty_files_and_commits(self):
        with tempfile.TemporaryDirectory() as td:
            def git(*args):
                return server.subprocess.run(["git", "-C", td, *args], capture_output=True,
                    creationflags=server.subprocess_create_no_window(), check=True)
            git("init")
            before = asyncio.run(server._snapshot_tree(td))
            self.assertEqual(before["method"], "git")
            (Path(td) / "file.txt").write_text("new", encoding="utf-8")
            after = asyncio.run(server._snapshot_tree(td))
            self.assertEqual(server._diff_snapshots(before, after)["files"], ["file.txt"])
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "test", "--no-verify")
            committed = asyncio.run(server._snapshot_tree(td))
            self.assertTrue(server._diff_snapshots(before, committed)["commits"])

    def test_claude_cap_is_per_loop_and_never_overlaps(self):
        async def scenario():
            active, peak = 0, 0
            async def fake(**kw):
                nonlocal active, peak
                active += 1; peak = max(peak, active)
                await asyncio.sleep(0.02)
                active -= 1
                return {"ok": True, "output": "OK"}
            with patch.object(server, "_run_claude", fake), patch.object(server, "_load_config", return_value={"max_parallel": {"claude": 1}, "claude_allow_orchestrator_account": True}):
                results = await asyncio.gather(*(server._delegate("claude", "hi", {}) for _ in range(3)))
            self.assertTrue(all(r["ok"] for r in results))
            self.assertEqual(peak, 1)
        asyncio.run(scenario())
        asyncio.run(scenario())

    def test_output_file_and_detail_caps(self):
        async def fake(**kw):
            return {"ok": False, "error": "WORKER_ERROR", "output": "x" * 50000, "detail": "y" * 2000 + "TAIL"}
        with patch.object(server, "_run_codex", fake):
            result = asyncio.run(server._delegate("codex", "secret prompt", {}))
        self.assertTrue(result["output_truncated"])
        self.assertLess(len(result["output"]), 16500)
        self.assertEqual(Path(result["output_file"]).read_text(encoding="utf-8"), "x" * 50000)
        self.assertEqual(len(result["detail"]), 1500)
        self.assertTrue(result["detail"].endswith("TAIL"))


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        config = root / "config.json"
        self.notes = root / "notes.md"
        config.write_text(json.dumps({"worker_notes_file": str(self.notes),
                                     "claude_config_dir": str(root / "claude")}), encoding="utf-8")
        self.config = config
        for item in (patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(root / "data")}),
                     patch.object(server, "CONFIG_PATH", config)):
            item.start()
            self.addCleanup(item.stop)

    def test_log_outcomes_stats_and_refused_counts(self):
        async def fake(**kw):
            return {"ok": True, "output": "answer", "usage": {"cost_usd": 0.12}}
        async def empty(**kw):
            return {"ok": True, "output": ""}
        with patch.object(server, "_run_codex", fake):
            good = asyncio.run(server._delegate("codex", "PRIVATE-CANARY", {}))
        with patch.object(server, "_run_codex", empty):
            asyncio.run(server._delegate("codex", "hi", {}))
        asyncio.run(server._delegate("codex", "", {}))
        self.assertTrue(json.loads(asyncio.run(server.record_outcome(good["id"], "accepted", "n" * 500)))["known_id"])
        self.assertFalse(json.loads(asyncio.run(server.record_outcome("unknown", "fixed")))["known_id"])
        self.assertEqual(json.loads(asyncio.run(server.record_outcome(good["id"], "bad")))["error"], "INVALID_VERDICT")
        log = (server._data_dir() / "delegations.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE-CANARY", log)
        entries = [json.loads(line) for line in log.splitlines()]
        first = entries[0]
        self.assertEqual(first["prompt_chars"], len("PRIVATE-CANARY"))
        self.assertEqual(first["prompt_sha"], server.hashlib.sha256(b"PRIVATE-CANARY").hexdigest()[:12])
        self.assertEqual(len(next(e["note"] for e in entries if e.get("verdict") == "accepted")), 300)
        stats = json.loads(asyncio.run(server.bridge_stats()))["agents"]["codex"]
        self.assertEqual((stats["runs"], stats["ok"], stats["empty"], stats["refused"]), (2, 1, 1, 1))
        self.assertEqual(stats["ok_rate"], 0.5)
        self.assertEqual(stats["outcomes"]["accepted"], 1)
        self.assertEqual(stats["cost_usd"], 0.12)
        self.assertEqual(stats["errors"]["EMPTY_OUTPUT"], 1)

    def test_logging_never_changes_result_and_rotation(self):
        async def fake(**kw):
            return {"ok": True, "output": "OK"}
        with patch.object(server, "_run_codex", fake), patch.object(server, "_append_log", side_effect=OSError("blocked")):
            result = asyncio.run(server._delegate("codex", "hi", {}))
        self.assertTrue(result["ok"])
        path = server._data_dir() / "delegations.jsonl"
        path.write_text("x" * (5*1024*1024 + 1), encoding="utf-8")
        server._append_log({"t": server._utc_now(), "type": "test"})
        self.assertTrue(path.with_name("delegations.1.jsonl").is_file())

    def test_cooldown_blocks_clears_and_success_removes(self):
        calls = []
        async def limited(**kw):
            calls.append(kw)
            return {"ok": False, "error": "QUOTA_EXHAUSTED", "detail": "usage limit reached"}
        with patch.object(server, "_run_codex", limited):
            first = asyncio.run(server._delegate("codex", "hi", {}))
            second = asyncio.run(server._delegate("codex", "hi", {}))
        self.assertEqual(first["error"], "QUOTA_EXHAUSTED")
        self.assertEqual(second["error"], "COOLDOWN")
        self.assertEqual(len(calls), 1)
        self.assertIn("set_cooldown('codex', 0)", second["detail"])
        asyncio.run(server.set_cooldown("codex", 0))
        self.assertNotIn("codex", server._load_cooldowns())
        asyncio.run(server.set_cooldown("codex", 30, "owner saw limit"))
        self.assertAlmostEqual(server._load_cooldowns()["codex"]["until"] - time.time(), 1800, delta=2)
        prepared = {"agent": "codex", "model": ""}
        server._update_cooldown(prepared, {"ok": True})
        self.assertNotIn("codex", server._load_cooldowns())
        asyncio.run(server.set_cooldown("claude", 20))
        asyncio.run(server.set_cooldown("all", 0))
        self.assertEqual(server._load_cooldowns(), {})

    def test_antigravity_model_cooldown_and_no_implicit_default(self):
        async def quota(**kw):
            return {"ok": False, "error": "QUOTA_EXHAUSTED",
                    "detail": "Individual quota reached. Resets in 92h43m9s."}
        with patch.object(server, "_run_antigravity", quota):
            result = asyncio.run(server._delegate("agy", "hi", {"model": "gemini-one"}))
            self.assertEqual(result["error"], "QUOTA_EXHAUSTED")
            data = server._load_cooldowns()
            self.assertAlmostEqual(data["antigravity:gemini-one"]["until"] - time.time(), 92*3600+43*60+9, delta=2)
            asyncio.run(server._delegate("agy", "hi", {}))
        self.assertNotIn("antigravity:default", server._load_cooldowns())
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["antigravity_models"] = ["gemini-one", "gemini-two"]
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        prepared = server._prepare("agy", "hi", {})
        self.assertEqual(prepared["selected_model"], "gemini-two")

    def test_job_validation_wait_compact_and_disk_recovery(self):
        async def fake(**kw):
            await asyncio.sleep(0.03)
            return {"ok": True, "output": "FINISHED"}
        async def scenario():
            invalid = json.loads(await server.start_agent_job("codex", "", timeout_seconds=10))
            self.assertEqual(invalid["error"], "EMPTY_PROMPT")
            self.assertNotIn("job_id", invalid)
            with patch.object(server, "_run_codex", fake):
                started = json.loads(await server.start_agent_job("codex", "private prompt"))
                job_id = started["job_id"]
                record = json.loads(server._job_path(job_id).read_text(encoding="utf-8"))
                self.assertNotIn("private prompt", json.dumps(record))
                self.assertEqual(record["prompt_chars"], 14)
                checked = json.loads(await server.check_agent_job(job_id, wait_seconds=2, full=False))
            self.assertEqual(checked["status"], "done")
            self.assertEqual(checked["result"], {"ok": True, "error": None, "output_chars": 8})
            full = json.loads(await server.check_agent_job(job_id))
            self.assertEqual(full["result"]["id"], job_id)
            job = server._JOBS.pop(job_id)
            try:
                recovered = json.loads(await server.check_agent_job(job_id))
                self.assertEqual(recovered["result"]["output"], "FINISHED")
            finally:
                server._JOBS[job_id] = job
        asyncio.run(scenario())

    def test_job_exception_cancel_and_foreign_running(self):
        async def broken(*a, **kw):
            raise RuntimeError("runner canary")
        async def slow(**kw):
            await asyncio.sleep(100)
            return {"ok": True, "output": "late"}
        async def scenario():
            with patch.object(server, "_execute", broken):
                job_id = json.loads(await server.start_agent_job("codex", "x"))["job_id"]
                result = json.loads(await server.check_agent_job(job_id, 1))
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["result"]["error"], "INTERNAL_ERROR")
            with patch.object(server, "_run_codex", slow):
                job_id = json.loads(await server.start_agent_job("codex", "x"))["job_id"]
                await asyncio.sleep(0.01)
                running = json.loads(await server.check_agent_job(job_id, 0.01))
                self.assertEqual(running["status"], "running")
                self.assertFalse(server._JOB_TASKS[job_id].cancelled())
                result = json.loads(await server.cancel_agent_job(job_id))
                self.assertEqual(result["status"], "cancelled")
                self.assertEqual(result["result"]["error"], "CANCELLED")
                # Also cancel before the runner gets a chance to enter its try block.
                job_id = json.loads(await server.start_agent_job("codex", "x"))["job_id"]
                self.assertEqual(json.loads(await server.cancel_agent_job(job_id))["status"], "cancelled")
            self.assertEqual(json.loads(await server.check_agent_job("../bad"))["error"], "UNKNOWN_JOB_ID")
            path = server._job_path("foreign")
            server._atomic_json(path, {"job_id": "foreign", "agent": "codex", "status": "running", "started_at": time.time(), "server_pid": -1})
            self.assertEqual(json.loads(await server.check_agent_job("foreign"))["status"], "lost")
            listing = json.loads(await server.list_agent_jobs())
            self.assertTrue(all("elapsed_seconds" in job for job in listing["jobs"]))
        asyncio.run(scenario())

    def test_notes_newest_first_status_and_limits(self):
        self.notes.write_text("# Notes\n\n## codex\n- 2026-01-01 old\n\n## general\n- 2026-01-01 other\n", encoding="utf-8")
        self.assertEqual(json.loads(asyncio.run(server.add_worker_note("codex", "first")))["count"], 2)
        asyncio.run(server.add_worker_note("codex", "second"))
        asyncio.run(server.add_worker_note("local", "new heading"))
        status = json.loads(asyncio.run(server.bridge_status()))
        self.assertTrue(status["notes"]["codex"][0].endswith("second"))
        self.assertTrue(status["notes"]["codex"][1].endswith("first"))
        self.assertIn("local", status["notes"])
        self.assertEqual(status["version"], "0.4.0")
        self.assertNotIn("data_dir", status)
        verbose = json.loads(asyncio.run(server.bridge_status(True)))
        self.assertIn("allowed_modes", verbose)
        self.assertIn("data_dir", verbose)
        self.assertEqual(json.loads(asyncio.run(server.add_worker_note("bad", "x")))["error"], "UNKNOWN_AGENT")
        for n in range(10):
            asyncio.run(server.add_worker_note("claude", str(n) + "x"*500))
        notes = server._read_notes()
        self.assertLessEqual(sum(len(note) for values in notes.values() for note in values), 2000)
        self.assertLessEqual(len(notes.get("claude", [])), 5)

    def test_invalid_config_is_reported(self):
        self.config.write_text("{broken", encoding="utf-8")
        status = json.loads(asyncio.run(server.bridge_status()))
        self.assertIn("config_error", status)
        self.assertEqual(status["workers"]["claude"]["profile"], "missing")


class IntegrationAndEdgeTests(unittest.TestCase):
    def test_stdio_round_trip_text_only_and_schemas(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def round_trip():
            root = Path(_TEST_ROOT.name)
            env = dict(os.environ)
            env.update({
                "AGENT_BRIDGE_CONFIG_PATH": str(server.CONFIG_PATH),
                "AGENT_BRIDGE_DATA_DIR": str(root / "stdio-data"),
                "AI_CODING_ROOT": str(root),
                "OLLAMA_BASE_URL": "invalid://no-network",
                "PATH": "", "APPDATA": str(root), "LOCALAPPDATA": str(root),
                "AGY_BIN": "", "AGENT_BRIDGE_DEPTH": "0",
            })
            params = StdioServerParameters(command=sys.executable, args=[str(server.PROJECT_DIR / "server.py")], env=env, cwd=str(server.PROJECT_DIR))
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    result = await session.call_tool("bridge_status", {})
                    self.assertEqual(len(result.content), 1)
                    self.assertEqual(result.content[0].type, "text")
                    self.assertIsNone(getattr(result, "structured_content", getattr(result, "structuredContent", None)))
                    payload = json.loads(result.content[0].text)
                    for field in ("version", "workers", "cooldowns", "notes"):
                        self.assertIn(field, payload)
                    self.assertEqual(payload["version"], "0.4.0")
                    tools = (await session.list_tools()).tools
                    self.assertTrue(all(getattr(tool, "output_schema", getattr(tool, "outputSchema", None)) is None for tool in tools))
                    self.assertIn("cancel_agent_job", [tool.name for tool in tools])
                    invalid = await session.call_tool("delegate_codex", {"prompt": ""})
                    self.assertIsNone(getattr(invalid, "structured_content", getattr(invalid, "structuredContent", None)))
                    self.assertEqual(json.loads(invalid.content[0].text)["error"], "EMPTY_PROMPT")
            starts = [json.loads(line) for line in (root / "stdio-data" / "delegations.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(starts[0]["type"], "server_start")
            self.assertEqual(starts[0]["version"], "0.4.0")
            # Start against the current project config, without reading its notes or probing workers.
            params.env["AGENT_BRIDGE_CONFIG_PATH"] = str(server.PROJECT_DIR / "config.json")
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    initialized = await session.initialize()
                    self.assertTrue(initialized)
                    self.assertTrue((await session.list_tools()).tools)
        asyncio.run(round_trip())

    def test_current_project_config_and_version_import(self):
        env = dict(os.environ)
        env["AGENT_BRIDGE_CONFIG_PATH"] = str(server.PROJECT_DIR / "config.json")
        result = server.subprocess.run([sys.executable, "-c", "import server; assert isinstance(server._load_config(), dict); assert not server._CONFIG_ERROR; print(server.BRIDGE_VERSION)"],
            cwd=server.PROJECT_DIR, env=env, capture_output=True, text=True,
            creationflags=server.subprocess_create_no_window(), timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0.4.0")

    def test_all_tool_docstrings_at_most_five_lines(self):
        names = ("bridge_status", "delegate_codex", "delegate_claude", "delegate_antigravity",
                 "delegate_local_agent", "run_parallel_agents", "start_agent_job", "check_agent_job",
                 "cancel_agent_job", "list_agent_jobs", "bridge_stats", "record_outcome",
                 "set_cooldown", "add_worker_note", "bridge_budget")
        for name in names:
            doc = server.inspect.getdoc(getattr(server, name))
            self.assertTrue(doc)
            self.assertLessEqual(len(doc.splitlines()), 5, name)

    def test_resolver_overrides_are_honored_without_starting_anything(self):
        with tempfile.TemporaryDirectory() as td:
            file = Path(td) / "fake.exe"
            file.write_text("fake", encoding="utf-8")
            for key, resolver in (("CLAUDE_BIN", server._resolve_claude), ("AGY_BIN", server._resolve_agy),
                                  ("OPENCODE_BIN", server._resolve_opencode), ("OPENCODE_V2_BIN", server._resolve_opencode_v2)):
                with patch.dict(os.environ, {key: str(file)}):
                    self.assertEqual(resolver(), str(file))
            with patch.dict(os.environ, {"CODEX_BIN": str(file)}):
                self.assertEqual(server._resolve_codex_cmd(), [str(file)])

    def test_codex_discovery_json_cache_and_toml_fallback(self):
        with patch.object(server, "_CODEX_MCP_CACHE", None), patch.object(server, "_resolve_codex_cmd", return_value=["codex"]), patch.object(server.subprocess, "run", return_value=Mock(returncode=0, stdout='[{"name":"one"},{"name":"two"}]')) as run:
            self.assertEqual(_REAL_CODEX_MCP_NAMES(), ["one", "two"])
            self.assertEqual(_REAL_CODEX_MCP_NAMES(), ["one", "two"])
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-5:], ["--disable", "plugins", "mcp", "list", "--json"])
            self.assertEqual(run.call_args.kwargs["timeout"], 15)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "config.toml").write_text('[mcp_servers.first]\n[mcp_servers."second"]\n[mcp_servers.first.env]\n', encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": td}), patch.object(server, "_CODEX_MCP_CACHE", None), patch.object(server, "_resolve_codex_cmd", return_value=None):
                self.assertEqual(_REAL_CODEX_MCP_NAMES(), ["first", "second"])

    def test_quota_lookup_is_cached_and_never_raises(self):
        envelope = {"command": {"data": {"groups": [{"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": "soon"}]}]}}}
        with patch.object(server, "_AGY_QUOTA_CACHE", (0, None)), patch.object(server, "_resolve_agy", return_value="agy"), patch.object(server.subprocess, "run", return_value=Mock(returncode=0, stdout=json.dumps(envelope))) as run:
            self.assertEqual(_REAL_AGY_QUOTA(), [{"group": "Gemini", "window": "5h", "remaining_pct": 50.0, "resets": "soon"}])
            _REAL_AGY_QUOTA()
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["stdin"], server.subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["timeout"], 20)
        with patch.object(server, "_AGY_QUOTA_CACHE", (0, None)), patch.object(server, "_resolve_agy", side_effect=OSError("missing")):
            self.assertIsNone(_REAL_AGY_QUOTA())

    def test_ensure_helper_signature_backwards_compatibility(self):
        import types
        modern_calls, legacy_calls = [], []
        def modern(base_url, context_length, wait_seconds=15, takeover="old"):
            modern_calls.append((wait_seconds, takeover))
            return {"ok": True}
        def legacy(base_url, context_length):
            legacy_calls.append(context_length)
            return {"ok": True}
        module = types.ModuleType("ensure_ollama")
        with tempfile.TemporaryDirectory() as td:
            helpers = Path(td) / "helpers"
            helpers.mkdir()
            (helpers / "ensure_ollama.py").write_text("# fake import supplied in sys.modules", encoding="utf-8")
            for fn in (modern, legacy):
                module.ensure_ollama_running = fn
                old_path = list(sys.path)
                try:
                    with patch.object(server, "AI_CODING_ROOT", Path(td)), patch.dict(sys.modules, {"ensure_ollama": module}), patch.object(server, "_load_config", return_value={"ollama_start_wait_seconds": 81, "ollama_takeover": "never"}):
                        self.assertTrue(_REAL_ENSURE_OLLAMA()["ok"])
                finally:
                    sys.path[:] = old_path
        self.assertEqual(modern_calls, [(81, "never")])
        self.assertEqual(len(legacy_calls), 1)

    def test_claude_same_account_warning_and_session_on_spawn_failure(self):
        async def fake(*a, **kw):
            return {"ok": False, "error": "SPAWN_FAILED", "detail": "missing"}
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".claude.json").write_text('{"oauthAccount":{"accountUuid":"same"}}', encoding="utf-8")
            with patch.dict(os.environ, {"AGENT_BRIDGE_CLAUDE_CONFIG_DIR": td, "CLAUDE_CODE_ACCOUNT_UUID": "same"}), patch.object(server, "_resolve_claude", return_value="claude"), patch.object(server, "_run_subprocess", fake):
                result = asyncio.run(server._run_claude("hi"))
                self.assertEqual(result["error"], "SPAWN_FAILED")
                self.assertTrue(result["session_id"])
                self.assertTrue(any("orchestrator's own account" in w for w in result["warnings"]))
                status = json.loads(asyncio.run(server.bridge_status()))
                self.assertTrue(status["workers"]["claude"]["same_account"])

    def test_codex_output_file_precedence_and_timeout_detail(self):
        events = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "last message"}})
        async def file_reply(cmd, *a, **kw):
            Path(cmd[cmd.index("-o") + 1]).write_text("FILE ANSWER", encoding="utf-8")
            return {"ok": True, "returncode": 0, "stdout": events}
        async def timeout(cmd, *a, **kw):
            return {"ok": False, "error": "TIMEOUT", "stdout": events, "stderr": "partial"}
        with patch.object(server, "_resolve_codex_cmd", return_value=["codex"]):
            with patch.object(server, "_run_subprocess", file_reply):
                self.assertEqual(asyncio.run(server._run_codex("hi"))["output"], "FILE ANSWER")
            with patch.object(server, "_run_subprocess", timeout):
                result = asyncio.run(server._run_codex("hi"))
                self.assertEqual(result["detail"], "last message")
                self.assertEqual(result["error"], "TIMEOUT")

    def test_parallel_unexpected_dispatch_exception_isolated(self):
        async def dispatch(task, default_timeout=300):
            if task["id"] == "broken":
                raise RuntimeError("outer failure")
            return {"ok": True, "id": "0123456789", "task": task["id"]}
        with patch.object(server, "_dispatch_task", dispatch):
            results = json.loads(asyncio.run(server.run_parallel_agents([
                {"id": "broken", "agent": "codex"}, {"id": "good", "agent": "local"}])))["results"]
        self.assertEqual(results[0]["error"], "INTERNAL_ERROR")
        self.assertEqual(results[0]["task"], "broken")
        self.assertTrue(results[1]["ok"])

    def test_scan_skips_generated_directories_and_diff_limits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "node_modules").mkdir()
            (root / "node_modules" / "ignored.txt").write_text("ignored", encoding="utf-8")
            before = asyncio.run(server._snapshot_tree(td))
            for index in range(35):
                (root / f"{index:02}.txt").write_text(str(index), encoding="utf-8")
            after = asyncio.run(server._snapshot_tree(td))
            changes = server._diff_snapshots(before, after)
            self.assertEqual(changes["count"], 35)
            self.assertEqual(len(changes["files"]), 30)
            self.assertEqual(changes["more"], 5)
            self.assertNotIn("node_modules/ignored.txt", after["files"])

    def test_cleanup_retention_runs_once(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}), patch.object(server, "_CLEANED_DATA", False):
            outputs = Path(td) / "outputs"; jobs = Path(td) / "jobs"
            outputs.mkdir(); jobs.mkdir()
            old = outputs / "old.txt"; recent = outputs / "new.txt"; job = jobs / "old.json"
            for path in (old, recent, job):
                path.write_text("data", encoding="utf-8")
            old_time = time.time() - 15*86400
            os.utime(old, (old_time, old_time)); os.utime(job, (old_time, old_time))
            server._cleanup_data()
            self.assertFalse(old.exists())
            self.assertFalse(job.exists())
            self.assertTrue(recent.exists())
            os.utime(recent, (old_time, old_time))
            server._cleanup_data()
            self.assertTrue(recent.exists())

    def test_taskkill_failure_falls_back_to_process_kill(self):
        process = Mock(pid=123, returncode=None)
        with patch.object(server.os, "name", "nt"), patch.object(server.subprocess, "run", return_value=Mock(returncode=1)):
            server._kill_tree_sync(process)
        process.kill.assert_called_once()

    def test_job_runner_exception_outside_delegate_still_finishes(self):
        async def broken(*a, **kw):
            raise RuntimeError("outside")
        async def scenario():
            with patch.object(server, "_delegate", broken):
                job_id = json.loads(await server.start_agent_job("codex", "hi"))["job_id"]
                result = json.loads(await server.check_agent_job(job_id, 1))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["result"]["error"], "INTERNAL_ERROR")
        asyncio.run(scenario())


class FinalContractTests(unittest.TestCase):
    def test_claude_validation_and_process_sessions_share_one_identity(self):
        invalid = asyncio.run(server._delegate("claude", "", {}))
        self.assertEqual(invalid["error"], "EMPTY_PROMPT")
        self.assertTrue(invalid["session_id"])
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": '{"result":"OK"}'}
        with patch.object(server, "_resolve_claude", return_value="claude"), patch.object(server, "_run_subprocess", fake):
            result = asyncio.run(server._delegate("claude", "hi", {}))
        self.assertEqual(result["session_id"], captured[0][captured[0].index("--session-id") + 1])

    def test_verbose_worker_fields_are_filtered(self):
        async def fake(**kw):
            return {"ok": True, "output": "OK", "usage": {"input": 3, "iterations": [{"secret": "verbose"}]},
                    "meta": {"effort": "medium", "raw": {"verbose": "structure"}}, "raw_json": "never"}
        with patch.object(server, "_run_codex", fake):
            result = asyncio.run(server._delegate("codex", "hi", {}))
        self.assertEqual(result["usage"], {"input": 3})
        self.assertEqual(result["meta"], {"effort": "medium"})
        self.assertNotIn("raw_json", result)

    def test_sensitive_write_cwd_and_read_warning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sensitive = root / ".codex" / "nested"
            sensitive.mkdir(parents=True)
            with patch.object(server.Path, "home", return_value=root):
                self.assertEqual(server._prepare("codex", "hi", {"cwd": str(sensitive), "mode": "workspace-write"})["error"], "CWD_NOT_ALLOWED")
                prepared = server._prepare("codex", "hi", {"cwd": str(root)})
                self.assertTrue(any("home folder" in warning for warning in prepared["warnings"]))

    def test_lock_wait_timeout_reports_waited_time(self):
        with tempfile.TemporaryDirectory() as td:
            prepared = server._prepare("codex", "hi", {"cwd": td, "mode": "workspace-write"})
            lock, _ = server._try_writer_lock(prepared)
            try:
                result = asyncio.run(server._delegate("antigravity", "hi",
                    {"cwd": td, "mode": "accept-edits", "timeout_seconds": 1}, wait_for_lock=True))
                self.assertEqual(result["error"], "CWD_BUSY")
                self.assertGreaterEqual(result["waited_seconds"], 0.5)
            finally:
                lock.unlink()

    def test_auth_and_expired_cooldowns_and_codex_reset_text(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            async def auth(**kw):
                return {"ok": False, "error": "AUTH_REQUIRED", "detail": "codex login"}
            with patch.object(server, "_run_codex", auth):
                self.assertEqual(asyncio.run(server._delegate("codex", "hi", {}))["error"], "AUTH_REQUIRED")
            value = server._load_cooldowns()["codex"]
            self.assertAlmostEqual(value["until"] - time.time(), 10*60, delta=2)
            server._atomic_json(Path(td) / "cooldowns.json", {"codex": {**value, "until": time.time()-1}})
            self.assertEqual(server._load_cooldowns(), {})
            clock = (datetime.now() + server.timedelta(hours=1)).strftime("%I:%M %p")
            async def quota(cmd, *a, **kw):
                return {"ok": False, "returncode": 1, "stdout": "",
                        "stderr": f"You’ve hit your usage limit. try again at {clock}."}
            with patch.object(server, "_resolve_codex_cmd", return_value=["codex"]), patch.object(server, "_run_subprocess", quota):
                result = asyncio.run(server._delegate("codex", "hi", {}))
            self.assertEqual(result["error"], "QUOTA_EXHAUSTED")
            self.assertAlmostEqual(server._load_cooldowns()["codex"]["until"] - time.time(), 3600, delta=61)

    def test_snapshot_large_scan_is_skipped_without_writing_files(self):
        class Entry:
            def __init__(self, root, index):
                self.path = str(Path(root) / str(index))
                self.name = str(index)
            def is_dir(self, follow_symlinks=False): return False
            def is_file(self, follow_symlinks=False): return True
            def stat(self, follow_symlinks=False): return Mock(st_mtime_ns=1, st_size=1)
        class Entries:
            def __enter__(self): return iter(Entry(str(server.PROJECT_DIR), i) for i in range(20001))
            def __exit__(self, *args): return False
        with patch.object(server.subprocess, "run", side_effect=OSError("no git")), patch.object(server.os, "scandir", return_value=Entries()):
            snapshot = asyncio.run(server._snapshot_tree(str(server.PROJECT_DIR)))
        self.assertEqual(snapshot["method"], "skipped")
        self.assertEqual(snapshot["files"], {})


class Fix021Tests(unittest.TestCase):
    def test_answer_and_command_mentions_never_cool_down_workers(self):
        for phrase in ("rate limit", "usage limit", "unauthorized"):
            for agent in ("codex", "claude", "antigravity"):
                with self.subTest(agent=agent, phrase=phrase), tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
                    if agent == "codex":
                        stdout = "\n".join(json.dumps(event) for event in [
                            {"type": "item.completed", "item": {"type": "agent_message", "text": phrase}},
                            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": phrase}}])
                    elif agent == "claude":
                        stdout = json.dumps({"result": phrase, "is_error": False})
                    else:
                        stdout = json.dumps({"status": "ERROR", "response": phrase})
                    async def fake(*a, **kw):
                        return {"ok": False, "returncode": 1, "stdout": stdout, "stderr": ""}
                    with patch.object(server, "_run_subprocess", fake), patch.object(server, "_resolve_codex_cmd", return_value=["unused"]), patch.object(server, "_resolve_claude", return_value="unused"), patch.object(server, "_resolve_agy", return_value="unused"):
                        result = asyncio.run(server._delegate(agent, "test", {"model": "test-model"}))
                    self.assertEqual(result["error"], "WORKER_ERROR", result)
                    self.assertFalse((Path(td) / "cooldowns.json").exists())

    def test_error_channels_classify_and_write_cooldowns(self):
        cases = []
        for phrase, expected in (("rate limit", "QUOTA_EXHAUSTED"), ("usage limit", "QUOTA_EXHAUSTED"), ("unauthorized", "AUTH_REQUIRED")):
            for kind in ("error", "turn.failed", "item.completed"):
                event = {"type": kind, "message": phrase}
                if kind == "turn.failed":
                    event = {"type": kind, "error": {"message": phrase}}
                if kind == "item.completed":
                    event = {"type": kind, "item": {"type": "error", "message": phrase}}
                cases.append(("codex", json.dumps(event), "", expected))
            cases += [("claude", json.dumps({"result": phrase, "is_error": True}), "", expected),
                      ("antigravity", json.dumps({"error": phrase, "status": "ERROR"}), "", expected),
                      ("antigravity", json.dumps({"status": phrase}), "", expected)]
            for agent in ("codex", "claude", "antigravity"):
                cases.append((agent, "", phrase, expected))
        for status, expected in ((429, "QUOTA_EXHAUSTED"), (401, "AUTH_REQUIRED"), (403, "AUTH_REQUIRED")):
            cases.append(("claude", json.dumps({"api_error_status": status}), "", expected))
        for agent, stdout, stderr, expected in cases:
            with self.subTest(agent=agent, stdout=stdout, stderr=stderr), tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
                async def fake(*a, **kw):
                    return {"ok": False, "returncode": 1, "stdout": stdout, "stderr": stderr}
                with patch.object(server, "_run_subprocess", fake), patch.object(server, "_resolve_codex_cmd", return_value=["unused"]), patch.object(server, "_resolve_claude", return_value="unused"), patch.object(server, "_resolve_agy", return_value="unused"):
                    result = asyncio.run(server._delegate(agent, "test", {"model": "test-model"}))
                self.assertEqual(result["error"], expected, result)
                key = "antigravity:test-model" if agent == "antigravity" else agent
                self.assertEqual(server._load_cooldowns()[key]["reason"], expected)

    def test_cooldown_defaults_overrides_and_error_only_reset(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}), patch.object(server, "_load_config", return_value={}):
            prepared = {"agent": "codex"}
            for error, seconds in (("QUOTA_EXHAUSTED", 1800), ("AUTH_REQUIRED", 600)):
                server._update_cooldown(prepared, {"ok": False, "error": error})
                self.assertAlmostEqual(server._load_cooldowns()["codex"]["until"] - time.time(), seconds, delta=2)
            with patch.object(server, "_load_config", return_value={"cooldown_minutes": {"quota": 7, "auth": 3}}):
                for error, seconds in (("QUOTA_EXHAUSTED", 420), ("AUTH_REQUIRED", 180)):
                    server._update_cooldown(prepared, {"ok": False, "error": error})
                    self.assertAlmostEqual(server._load_cooldowns()["codex"]["until"] - time.time(), seconds, delta=2)
            async def fake(*a, **kw):
                return {"ok": False, "returncode": 1, "stdout": json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Resets in 12h"}}), "stderr": "rate limit"}
            with patch.object(server, "_run_subprocess", fake), patch.object(server, "_resolve_codex_cmd", return_value=["unused"]):
                result = asyncio.run(server._run_codex("hi"))
            server._update_cooldown(prepared, result)
            self.assertAlmostEqual(server._load_cooldowns()["codex"]["until"] - time.time(), 1800, delta=2)

    def test_guard_contends_across_processes_and_survives_owner_death(self):
        script = "import server,sys,time;\nwith server._disk_guard('contended'):\n print(time.monotonic(),flush=True)\n sys.stdin.readline()\nprint('released',flush=True)"
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, AGENT_BRIDGE_DATA_DIR=td)
            def spawn():
                return server.subprocess.Popen([sys.executable, "-c", script], cwd=server.PROJECT_DIR,
                    stdin=server.subprocess.PIPE, stdout=server.subprocess.PIPE, stderr=server.subprocess.PIPE,
                    text=True, env=env, creationflags=server.subprocess_create_no_window())
            for kill_holder in (False, True):
                first = spawn()
                second = None
                try:
                    self.assertGreater(float(first.stdout.readline().strip()), 0)
                    second = spawn()
                    time.sleep(0.2)
                    # Try a third handle with a short deadline while the first holds the guard.
                    with self.assertRaisesRegex(TimeoutError, "state file busy"):
                        with server._file_lock(Path(td) / ".contended.guard", time.monotonic()+0.1, "contended"):
                            self.fail("two holders acquired the same guard")
                    released_at = time.monotonic()
                    if kill_holder:
                        first.kill()
                    else:
                        first.stdin.write("release\n"); first.stdin.flush()
                    first.wait(timeout=5)
                    self.assertGreaterEqual(float(second.stdout.readline().strip()), released_at)
                    second.stdin.write("release\n"); second.stdin.flush()
                    second.wait(timeout=5)
                    self.assertEqual(second.returncode, 0, second.stderr.read())
                    self.assertTrue((Path(td) / ".contended.guard").exists())
                finally:
                    for proc in (first, second):
                        if proc is not None:
                            if proc.poll() is None:
                                proc.kill()
                            proc.communicate(timeout=5)

    def test_writer_gate_deadline_preserves_gate(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            prepared = server._prepare("codex", "hi", {"cwd": td, "mode": "workspace-write"})
            from contextlib import contextmanager
            @contextmanager
            def busy(*a):
                raise TimeoutError("state file busy: writers")
                yield
            with patch.object(server, "_file_lock", busy):
                lock, owner = server._try_writer_lock(prepared)
            self.assertIsNone(lock)
            self.assertEqual(owner["agent"], "another")

    def test_atomic_replace_retries_permission_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            replace = os.replace
            attempts = []
            def flaky(src, dst):
                attempts.append(1)
                if len(attempts) <= 2:
                    raise PermissionError("busy")
                return replace(src, dst)
            with patch.object(server.os, "replace", side_effect=flaky):
                server._atomic_json(path, {"saved": True})
            self.assertEqual(len(attempts), 3)
            self.assertEqual(json.loads(path.read_text()), {"saved": True})
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_state_reads_retry_permission_error(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            cooldown = Path(td) / "cooldowns.json"
            job = server._job_path("retryjob")
            server._atomic_json(cooldown, {"codex": {"until": time.time()+60}})
            server._atomic_json(job, {"job_id": "retryjob", "status": "done"})
            read = Path.read_text
            for target, operation in ((cooldown, server._load_cooldowns), (job, lambda: server._find_job("retryjob"))):
                attempts = []
                def flaky(path, *a, **kw):
                    if path == target:
                        attempts.append(1)
                        if len(attempts) <= 2:
                            raise PermissionError("busy")
                    return read(path, *a, **kw)
                with patch.object(Path, "read_text", flaky):
                    self.assertTrue(operation())
                self.assertEqual(len(attempts), 3)

    def test_failed_state_write_reports_once(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}), patch.object(server.os, "replace", side_effect=PermissionError("busy")), patch.object(server.time, "sleep"), patch.object(server.time, "monotonic", side_effect=[0, 2]), patch.object(server.sys, "stderr", new_callable=io.StringIO) as stderr:
            server._save_job({"job_id": "writefail"})
            self.assertEqual(len(stderr.getvalue().splitlines()), 1)
            self.assertIn("state write failed", stderr.getvalue())

    def test_shell_sensitive_arguments_refused_before_spawn(self):
        for field in ("model", "effort", "reasoning_effort", "mode", "permission_mode", "sandbox", "resume_session_id"):
            for agent in ("codex", "claude", "antigravity", "local"):
                with self.subTest(field=field, agent=agent), patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                    result = asyncio.run(server._delegate(agent, "hi", {field: 'bad"&echo injected'}))
                    self.assertEqual(result["error"], "INVALID_ARGUMENT", result)
                    spawn.assert_not_called()
        for value in ("a"*120, "provider/model:tag@v1.2-3"):
            prepared = server._prepare("codex", "hi", {"model": value})
            self.assertNotIn("error", prepared)
        for value in ("a"*121, "-option", "white space", "é", "trailing\n"):
            self.assertEqual(server._prepare("codex", "hi", {"model": value})["error"], "INVALID_ARGUMENT")

    def test_direct_worker_paths_also_validate_arguments(self):
        runners = ((server._run_codex, "sandbox"), (server._run_claude, "permission_mode"),
                   (server._run_antigravity, "mode"), (server._run_local, "mode"))
        for runner, mode_field in runners:
            for field in ("model", mode_field):
                with self.subTest(runner=runner.__name__, field=field), patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                    result = asyncio.run(runner("hi", **{field: 'bad"&echo injected'}))
                    self.assertEqual(result["error"], "INVALID_ARGUMENT")
                    spawn.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows job-object process-tree contract")
    def test_timeout_and_cancel_kill_grandchildren(self):
        async def scenario(cancel):
            with tempfile.TemporaryDirectory() as td:
                pidfile = Path(td) / "pids.json"
                script = ("import subprocess,sys,time,os,json; "
                          "p=subprocess.Popen([sys._base_executable,'-c','import time; time.sleep(60)']); "
                          f"open({str(pidfile)!r},'w').write(json.dumps([os.getpid(),p.pid])); "
                          "time.sleep(60)")
                task = asyncio.create_task(server._run_subprocess([sys.executable, "-c", script], td, "", 2))
                pids = []
                try:
                    deadline = time.monotonic()+5
                    while not pidfile.exists():
                        self.assertLess(time.monotonic(), deadline)
                        await asyncio.sleep(0.02)
                    pids = json.loads(pidfile.read_text())
                    if cancel:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        self.assertEqual((await task)["error"], "TIMEOUT")
                    deadline = time.monotonic()+3
                    while any(server._pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    self.assertTrue(all(not server._pid_alive(pid) for pid in pids), pids)
                finally:
                    if not task.done():
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
                    for pid in pids:
                        if server._pid_alive(pid):
                            server.subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, creationflags=server.subprocess_create_no_window(), timeout=5)
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                asyncio.run(scenario(cancel))

    @unittest.skipUnless(os.name == "nt", "Windows job-object process-tree contract")
    def test_normal_exit_warns_and_preserves_grandchild(self):
        script = ("import subprocess,sys; p=subprocess.Popen([sys._base_executable,'-c','import time; time.sleep(60)']); "
                  "print(p.pid,flush=True)")
        pid = None
        try:
            result = asyncio.run(server._run_subprocess([sys.executable, "-c", script], str(server.PROJECT_DIR), "", 5))
            self.assertTrue(result["ok"], result)
            pid = int(result["stdout"].strip())
            self.assertTrue(server._pid_alive(pid))
            self.assertTrue(any(server.re.fullmatch(r"LEFTOVER_PROCESSES: [1-9][0-9]* still running after the worker exited", warning) for warning in result["warnings"]), result)
            parsed = server._parse_claude_output(result)
            self.assertIn(result["warnings"][0], parsed["warnings"])
        finally:
            if pid and server._pid_alive(pid):
                server.subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, creationflags=server.subprocess_create_no_window(), timeout=5)

    def test_job_termination_precedes_fallback_and_exited_pid_is_untouched(self):
        calls = []
        kernel = Mock()
        kernel.TerminateJobObject.side_effect = lambda *a: calls.append("job")
        process = Mock(pid=123, returncode=None)
        def fallback(*a, **kw):
            calls.append("taskkill")
            return Mock(returncode=1)
        with patch.object(server.os, "name", "nt"), patch.object(server.subprocess, "run", side_effect=fallback):
            server._kill_tree_sync(process, (kernel, 456))
        self.assertEqual(calls, ["job", "taskkill"])
        process.kill.assert_called_once()
        process.returncode = 0
        with patch.object(server.os, "name", "nt"), patch.object(server.subprocess, "run") as taskkill:
            server._kill_tree_sync(process, (kernel, 456))
        taskkill.assert_not_called()
        kernel.TerminateJobObject.assert_called_with(456, 1)

    def test_fast_cancel_keeps_gpu_locked_until_request_finishes(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def slow(*a):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                release.wait(5)
            return {"ok": True, "output": "done"}
        async def scenario():
            first = asyncio.create_task(server._run_local("first"))
            second = None
            try:
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                first.cancel()
                first.cancel()  # repeated cancellation must not release the GPU either
                second = asyncio.create_task(server._run_local("second"))
                await asyncio.sleep(0.1)
                self.assertFalse(first.done())
                self.assertEqual(len(calls), 1)
                self.assertTrue(server._gpu_lock().locked())
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertTrue((await second)["ok"])
                self.assertEqual(len(calls), 2)
            finally:
                release.set()
                await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        with patch.object(server, "_ollama_chat_sync", slow):
            asyncio.run(scenario())

    def test_notes_cap_omits_whole_notes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "notes.md"
            notes = ["2026-11-18 " + c*390 for c in "abcde"]
            path.write_text("## general\n" + "\n".join("- "+n for n in notes) + "\n## codex\n- 2026-11-18 short\n", encoding="utf-8")
            with patch.object(server, "_notes_path", return_value=path):
                result = json.loads(asyncio.run(server.bridge_status()))["notes"]
            self.assertEqual(result["general"], notes[:4])
            self.assertEqual(result["codex"], ["2026-11-18 short"])

    def test_stdin_prompt_reaches_child_and_eof(self):
        script = "import sys,json; text=sys.stdin.read(); print(json.dumps([text,sys.stdin.read()]))"
        result = asyncio.run(server._run_subprocess([sys.executable, "-c", script], str(server.PROJECT_DIR), "non-empty prompt", 5))
        self.assertTrue(result["ok"], result)
        self.assertEqual(json.loads(result["stdout"]), ["non-empty prompt", ""])

    def test_child_exits_without_reading_large_prompt(self):
        result = asyncio.run(server._run_subprocess([sys.executable, "-c", "print('OK')"], str(server.PROJECT_DIR), "x"*1_000_000, 5))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["stdout"].strip(), "OK")

    def test_files_changed_modify_delete_rename_and_preexisting_dirty(self):
        for method in ("scan", "git"):
            if method == "git" and not server.shutil.which("git"):
                self.skipTest("git is unavailable")
            with self.subTest(method=method), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                def git(*args):
                    proc = server.subprocess.run(["git", "-C", td, *args], capture_output=True, creationflags=server.subprocess_create_no_window(), timeout=10)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                for name in ("modified", "deleted", "renamed", "dirty", "untouched-dirty"):
                    (root / name).write_text("initial", encoding="utf-8")
                if method == "git":
                    git("init")
                    git("add", ".")
                    git("-c", "user.name=Bridge Test", "-c", "user.email=test@example.invalid", "commit", "-m", "initial")
                (root / "dirty").write_text("dirty before", encoding="utf-8")
                (root / "untouched-dirty").write_text("preexisting only", encoding="utf-8")
                before = asyncio.run(server._snapshot_tree(td))
                self.assertEqual(before["method"], method)
                (root / "modified").write_text("modified after run", encoding="utf-8")
                (root / "deleted").unlink()
                (root / "renamed").rename(root / "newname")
                (root / "dirty").write_text("dirty after run with new contents", encoding="utf-8")
                if method == "git":
                    git("add", "-A")  # exercise porcelain's rename/source pair
                after = asyncio.run(server._snapshot_tree(td))
                diff = server._diff_snapshots(before, after)
                self.assertEqual(set(diff["files"]), {"modified", "deleted", "renamed", "newname", "dirty"})
                self.assertEqual(diff["count"], 5)

    def test_no_changes_and_created_commit_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            async def unchanged(**kw):
                return {"ok": True, "output": "done"}
            with patch.object(server, "_run_codex", unchanged):
                result = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "mode": "workspace-write"}))
            self.assertTrue(any(w.startswith("NO_FILE_CHANGES:") for w in result["warnings"]))
            if not server.shutil.which("git"):
                self.skipTest("git is unavailable")
            def git(*args):
                proc = server.subprocess.run(["git", "-C", td, *args], capture_output=True, creationflags=server.subprocess_create_no_window(), timeout=10)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            git("init")
            git("-c", "user.name=Bridge Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "initial")
            async def commit(**kw):
                git("-c", "user.name=Bridge Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "worker commit")
                return {"ok": True, "output": "done"}
            with patch.object(server, "_run_codex", commit):
                result = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "mode": "workspace-write"}))
            self.assertTrue(result["files_changed"]["commits"])
            self.assertIn("worker created commits", result["warnings"])
            self.assertFalse(any(w.startswith("NO_FILE_CHANGES:") for w in result["warnings"]))

    def test_stats_reads_rotated_current_and_filters_day_window(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            def entry(days, id, ok):
                return {"t": datetime.fromtimestamp(time.time()-days*86400, server.timezone.utc).isoformat(),
                        "agent": "codex", "id": id, "ok": ok, "duration_seconds": 2,
                        "error": None if ok else "WORKER_ERROR"}
            rotated = [entry(30, "old", True), entry(2, "rotated", True)]
            current = [entry(1, "current", False), entry(20, "outside", False)]
            for name, entries in (("delegations.1.jsonl", rotated), ("delegations.jsonl", current)):
                (Path(td) / name).write_text("\n".join(map(json.dumps, entries))+"\n", encoding="utf-8")
            stats = json.loads(asyncio.run(server.bridge_stats(7)))["agents"]["codex"]
            self.assertEqual(stats["runs"], 2)
            self.assertEqual(stats["ok"], 1)
            self.assertEqual(stats["errors"], {"WORKER_ERROR": 1})


class Fix022Tests(unittest.TestCase):
    def codex_result(self, events, returncode=0):
        async def fake(*args, **kwargs):
            return {"ok": returncode == 0, "returncode": returncode,
                    "stdout": "\n".join(map(json.dumps, events)), "stderr": ""}
        with patch.object(server, "_run_subprocess", fake), patch.object(server, "_resolve_codex_cmd", return_value=["unused"]):
            return asyncio.run(server._delegate("codex", "test", {}))

    def test_codex_nonfatal_errors_do_not_create_cooldowns(self):
        for kind in ("error", "item.completed"):
            for message, expected in (("[features].multi_agent is deprecated. It still controls the V1 fallback.", []),
                                      ("Reconnecting... rate limit", ["Reconnecting... rate limit"])):
                event = {"type": "error", "message": message} if kind == "error" else {
                    "type": "item.completed", "item": {"type": "error", "message": message}}
                with self.subTest(kind=kind, message=message), tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
                    result = self.codex_result([event, {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}])
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result.get("warnings", []), expected)
                    self.assertIsNone(result.get("error"))
                    self.assertEqual(server._load_cooldowns(), {})

    def test_codex_turn_failed_classifies_and_cools_down_even_exit_zero(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            result = self.codex_result([
                {"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}},
                {"type": "turn.failed", "error": {"message": "usage limit reached"}}])
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "QUOTA_EXHAUSTED")
            self.assertEqual(server._load_cooldowns()["codex"]["reason"], "QUOTA_EXHAUSTED")

    def test_codex_empty_answer_with_error_fails(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            result = self.codex_result([{"type": "item.completed", "item": {"type": "error", "message": "worker unavailable"}}])
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "WORKER_ERROR")
            self.assertEqual(result["detail"], "worker unavailable")

    def test_successful_error_warnings_are_bounded_and_unique(self):
        messages = ["is deprecated: ignore", "a" * 350, "a" * 350] + [f"warning {i}" for i in range(8)]
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            result = self.codex_result([{"type": "error", "message": m} for m in messages] + [
                {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}])
        self.assertTrue(result["ok"])
        self.assertEqual(result["warnings"], ["a" * 300] + [f"warning {i}" for i in range(4)])

    def test_opencode_errors_are_warnings_only_with_success_and_text(self):
        for code, text in ((0, "done"), (0, ""), (1, "done")):
            with self.subTest(code=code, text=text):
                events = [{"type": "error", "error": {"message": "Reconnecting... rate limit"}}] * 2
                events.append({"type": "text", "part": {"text": text}})
                result = server._parse_opencode_output({"ok": code == 0, "returncode": code,
                    "stdout": "\n".join(map(json.dumps, events)), "stderr": ""})
                self.assertEqual(result["ok"], code == 0 and bool(text))
                if result["ok"]:
                    self.assertEqual(result["warnings"], ["Reconnecting... rate limit"])
                    self.assertIsNone(result["error"])
                else:
                    self.assertEqual(result["error"], "QUOTA_EXHAUSTED")

    def test_unopenable_writer_gate_and_locks_directory_refuse(self):
        for block_directory in (False, True):
            with self.subTest(block_directory=block_directory), tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
                locks = Path(td) / "locks"
                if block_directory:
                    locks.write_text("cannot be a directory")
                else:
                    (locks / ".acquire").mkdir(parents=True)
                prepared = {"cwd": td, "id": "test", "agent": "codex", "params": {"timeout_seconds": 30}}
                with patch.object(server, "_invoke_worker") as worker:
                    lock, result = asyncio.run(server._acquire_writer(prepared, True))
                self.assertIsNone(lock)
                self.assertEqual(result["error"], "LOCK_UNAVAILABLE")
                self.assertTrue(result["detail"])
                self.assertIn(result["error"], server.REFUSAL_ERRORS)
                worker.assert_not_called()

    def test_cooldown_readers_recover_after_permission_retry(self):
        operations = [server._load_cooldowns, lambda: server._antigravity_model(""),
                      lambda: server._cooldown_refusal({"agent": "codex"}),
                      lambda: json.loads(asyncio.run(server.bridge_status()))["cooldowns"]]
        for operation, expected in zip(operations, ({}, "test-model", None, {})):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}), patch.object(server, "_load_config", return_value={"antigravity_models": ["test-model"]}), patch.object(Path, "read_text", side_effect=PermissionError("unreadable")) as read, patch.object(server.sys, "stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(operation(), expected)
                self.assertGreaterEqual(read.call_count, 2)
                self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                self.assertIn("unreadable", stderr.getvalue())

    def test_cooldown_writers_preserve_unreadable_file(self):
        operations = [lambda: server._update_cooldown({"agent": "codex"}, {"ok": True}),
                      lambda: server._update_cooldown({"agent": "codex"}, {"ok": False, "error": "QUOTA_EXHAUSTED"}),
                      lambda: json.loads(asyncio.run(server.set_cooldown("codex", 30))),
                      lambda: json.loads(asyncio.run(server.set_cooldown("all", 0)))]
        for operation in operations:
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
                path = Path(td) / "cooldowns.json"
                path.write_text('{"existing": "preserve these bytes"}', encoding="utf-8")
                before = path.read_bytes()
                with patch.object(server, "_disk_guard", return_value=nullcontext()), patch.object(Path, "read_text", side_effect=PermissionError("unreadable")) as read, patch.object(server, "_atomic_json") as write, patch.object(server.sys, "stderr", new_callable=io.StringIO) as stderr:
                    result = operation()
                    write.assert_not_called()
                    self.assertGreaterEqual(read.call_count, 2)
                    self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                    self.assertIn("unreadable", stderr.getvalue())
                    if result is not None:
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["error"], "STATE_WRITE_FAILED")
                self.assertEqual(path.read_bytes(), before)

    def test_file_lock_cleanup_preserves_return_and_original_exception(self):
        module = __import__("msvcrt" if os.name == "nt" else "fcntl")
        method = "locking" if os.name == "nt" else "flock"
        for fail_body in (False, True):
            with self.subTest(fail_body=fail_body):
                handle = Mock()
                handle.close.side_effect = OSError("close failed")
                original = ValueError("original body error")
                def operation():
                    with server._file_lock(Path("unused"), time.monotonic() + 1, "test"):
                        if fail_body:
                            raise original
                        return "saved result"
                with patch.object(Path, "open", return_value=handle), patch.object(module, method, side_effect=[None, OSError("unlock failed")]):
                    if fail_body:
                        with self.assertRaises(ValueError) as caught:
                            operation()
                        self.assertIs(caught.exception, original)
                    else:
                        self.assertEqual(operation(), "saved result")
                handle.close.assert_called_once()

    def test_non_contention_lock_error_is_not_busy_timeout(self):
        module = __import__("msvcrt" if os.name == "nt" else "fcntl")
        method = "locking" if os.name == "nt" else "flock"
        with patch.object(Path, "open", return_value=Mock()), patch.object(module, method, side_effect=OSError(server.errno.EIO, "lock I/O failure")):
            with self.assertRaises(OSError) as caught:
                with server._file_lock(Path("unused"), time.monotonic() + 10, "test"):
                    self.fail("must not acquire")
        self.assertEqual(caught.exception.errno, server.errno.EIO)

    def test_job_failures_preserve_finished_subprocess_result(self):
        for failed_call in ("assign", "count", "close"):
            with self.subTest(failed_call=failed_call):
                kernel = Mock()
                if failed_call == "close":
                    kernel.CloseHandle.side_effect = OSError("close failed")
                with patch.object(server, "_assign_windows_job", side_effect=RuntimeError("assignment failed") if failed_call == "assign" else None, return_value=(kernel, 123)), patch.object(server, "_job_process_count", side_effect=OSError("query failed") if failed_call == "count" else None, return_value=0):
                    result = asyncio.run(server._run_subprocess([sys.executable, "-c", "print('done')"], str(server.PROJECT_DIR), "", 10))
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["stdout"].strip(), "done")
                self.assertEqual(result["warnings"], [])


class TeamTests(unittest.TestCase):
    def test_codex_flags_header_model_and_completed_calls(self):
        events = [{"type": event, "item": {"type": "collab_tool_call"}}
                  for event in ("item.started", "item.completed", "item.completed")]
        events.append({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
        response = {"ok": True, "stdout": "\n".join(map(json.dumps, events))}
        cfg = {"codex_default_model": "solo", "codex_extra_config": ["extra.flag=true"]}
        with patch.object(server, "_load_config", return_value=cfg), \
             patch.object(server, "_resolve_codex_cmd", return_value=["fake"]), \
             patch.object(server, "_run_subprocess", return_value=response) as run:
            for team, model, expected in [(True, "", "gpt-6.2-astra"), (True, "custom", "custom"),
                                          (False, "", "solo")]:
                with self.subTest(team=team, model=model):
                    result = json.loads(asyncio.run(server.delegate_codex("task", model=model, team=team)))
                    self.assertTrue(result["ok"], result)
                    cmd, _, stdin, _ = run.await_args.args
                    self.assertEqual(cmd[cmd.index("-m") + 1], expected)
                    flags = [cmd[i+1] for i, arg in enumerate(cmd) if arg == "-c"]
                    for flag in ("agents.enabled=false", "features.multi_agent=false", "features.multi_agent_v2=false"):
                        self.assertEqual(flag in flags, not team)
                    if team:
                        for flag in ("agents.enabled=true", "features.multi_agent_v2=true"):
                            self.assertLess(flags.index(flag), flags.index("extra.flag=true"))
                        self.assertTrue(stdin.startswith("[Team lead]"))
                        self.assertIn("use gpt-6.2-sol for them", stdin)
                        self.assertTrue(result["meta"]["team"])
                        self.assertEqual(result["meta"]["subagent_calls"], 2)
                    else:
                        self.assertEqual(stdin, server.DELEGATION_GUARD_HEADER + "\n\ntask")
                        self.assertNotIn("team", result["meta"])

    def test_antigravity_team_model_header_and_cooldown(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}), \
             patch.object(server, "_resolve_agy", return_value="fake"), \
             patch.object(server, "_run_subprocess", return_value={"ok": False, "stderr": "rate limit"}) as run:
            result = json.loads(asyncio.run(server.delegate_antigravity("task", cwd=td, team=True)))
            cmd, _, stdin, _ = run.await_args.args
            self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-argon-high")
            self.assertTrue(stdin.startswith("[Team lead]"))
            self.assertIn("use gemini-4-hydrogen-high for them", stdin)
            self.assertTrue(result["meta"]["team"])
            self.assertIn("antigravity:gemini-4-argon-high", server._load_cooldowns())
            refused = json.loads(asyncio.run(server.delegate_antigravity("task", cwd=td, team=True)))
            self.assertEqual(refused["error"], "COOLDOWN")
            run.assert_awaited_once()

    def test_unsupported_teams_refused_before_dispatch(self):
        tasks = [dict(agent=agent, prompt="task", team=True) for agent in ("claude", "local", "unknown")]
        with patch.object(server, "_execute") as execute:
            results = json.loads(asyncio.run(server.run_parallel_agents(tasks)))["results"]
            for result in results:
                self.assertEqual(result["error"], "INVALID_ARGUMENT")
                self.assertEqual(result["detail"], "team mode exists only for codex and antigravity")
            execute.assert_not_awaited()

    def test_parallel_job_and_status_use_team_config(self):
        cfg = {"codex_team_model": "head", "codex_team_worker_model": "worker"}
        async def scenario():
            task = dict(agent="codex", prompt="task", team=True)
            parallel = json.loads(await server.run_parallel_agents([task]))
            job = json.loads(await server.start_agent_job(**task))
            checked = json.loads(await server.check_agent_job(job["job_id"], wait_seconds=2))
            for result in (parallel["results"][0], checked["result"]):
                self.assertTrue(result["ok"], result)
                self.assertTrue(result["meta"]["team"])
            status = json.loads(await server.bridge_status())
            self.assertEqual(status["team"]["codex"], {"head": "head", "worker": "worker"})
            self.assertEqual(status["team"]["antigravity"],
                             {"head": "gemini-4-argon-high", "worker": "gemini-4-hydrogen-high"})
        with patch.object(server, "_load_config", return_value=cfg), \
             patch.object(server, "_resolve_codex_cmd", return_value=["fake"]), \
             patch.object(server, "_run_subprocess", return_value={"ok": True, "stdout": "done"}) as run:
            asyncio.run(scenario())
            self.assertEqual(run.await_count, 2)
            for call in run.await_args_list:
                cmd, _, stdin, _ = call.args
                self.assertEqual(cmd[cmd.index("-m") + 1], "head")
                self.assertIn("use worker for them", stdin)


class BudgetWiringTests(unittest.TestCase):
    TIERS = {"top": "gemini-4-argon-high", "strong": "gemini-4-neon-high", "standard": "gemini-4-hydrogen-high"}

    def setUp(self):
        import budget
        self.budget = budget
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.config_path = self.root / "config.json"
        self.write_config({})
        for item in (patch.object(server, "CONFIG_PATH", self.config_path),
                     patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.data)})):
            item.start()
            self.addCleanup(item.stop)

    def write_config(self, extra):
        cfg = {"worker_notes_file": str(self.root / "notes.md"), "claude_config_dir": str(self.root / "claude"), **extra}
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def codex_buckets(self, used5h=10, used_week=20, allowed=True, hours5=3, days=3):
        now = time.time()
        return self.budget.parse_codex({"rateLimits": {
            "primary": {"usedPercent": used5h, "windowDurationMins": 300, "resetsAt": now + hours5 * 3600},
            "secondary": {"usedPercent": used_week, "windowDurationMins": 10080, "resetsAt": now + days * 86400}},
            "ordinaryUsageAllowed": allowed})

    def agy_buckets(self, gemini=0.5, argon=0.5, third=0.5):
        reset = datetime.fromtimestamp(time.time() + 3 * 86400, server.timezone.utc).isoformat()

        def group(name, left):
            return {"name": name, "buckets": [
                {"id": name, "window": "weekly", "remaining_fraction": left, "reset_time": reset}]}
        return self.budget.parse_antigravity({"command": {"data": {"groups": [
            group("Gemini Models", gemini), group("Gemini 4 Argon", argon), group("Claude and GPT models", third)]}}})

    def write_state(self, age=0, **entries):
        now = time.time() - age
        self.data.mkdir(parents=True, exist_ok=True)
        state = {name: {"ok": True, "buckets": buckets, "read_at": now, "checked_at": now}
                 for name, buckets in entries.items()}
        (self.data / "budget_state.json").write_text(json.dumps(state), encoding="utf-8")

    def fake_reader(self, calls, buckets):
        def read():
            calls.append(1)
            return {"ok": True, "buckets": buckets, "read_at": time.time()}
        return read

    # -- the tool
    def test_bridge_budget_shape_cache_and_refresh(self):
        calls = []
        readers = {"codex": self.fake_reader(calls, self.codex_buckets()),
                   "antigravity": self.fake_reader(calls, self.agy_buckets())}
        with patch.object(server, "_budget_readers", return_value=readers):
            report = json.loads(asyncio.run(server.bridge_budget()))
            self.assertEqual(len(calls), 2)
            self.assertEqual(set(report), {"at", "order", "departments"})
            self.assertEqual(set(report["departments"]), {"codex", "antigravity", "claude"})
            self.assertEqual(report["departments"]["claude"]["level"], "unknown")
            self.assertNotEqual(report["departments"]["codex"]["level"], "unknown")
            self.assertEqual(set(report["departments"]["codex"]), {"level", "until", "why", "buckets"})
            self.assertIn("pick", report["departments"]["antigravity"])
            self.assertEqual(sorted(report["order"]), ["antigravity", "claude", "codex"])
            asyncio.run(server.bridge_budget())
            self.assertEqual(len(calls), 2)  # cache hit
            asyncio.run(server.bridge_budget(refresh=True))
            self.assertEqual(len(calls), 4)
        self.assertTrue((self.data / "budget_state.json").is_file())
        self.assertTrue((self.data / "quota_history.jsonl").is_file())

    def test_bridge_budget_own_usage(self):
        soon = datetime.fromtimestamp(time.time() + 3600, server.timezone.utc).isoformat()
        later = datetime.fromtimestamp(time.time() + 86400, server.timezone.utc).isoformat()
        own = json.dumps([{"label": "5-hour limit", "percentUsed": 46, "resetsAt": soon},
                          {"label": "Weekly · all models", "percentUsed": 20, "resetsAt": later},
                          {"label": "Weekly · Fable", "percentUsed": 39, "resetsAt": later}])
        with patch.object(server, "_budget_readers", return_value={}):
            report = json.loads(asyncio.run(server.bridge_budget(own_usage=own)))
            self.assertIn("max", report["departments"])
            self.assertEqual(set(report["departments"]["max"]["models"]), {"fable"})
            self.assertNotIn("max", json.loads(asyncio.run(server.bridge_budget()))["departments"])
            for bad in ("not json", '{"a": 1}', "[1, 2]", '[{"label": "x"}]'):
                result = json.loads(asyncio.run(server.bridge_budget(own_usage=bad)))
                self.assertEqual((result["ok"], result["error"]), (False, "INVALID_ARGUMENT"), bad)

    def test_bridge_status_budget_block(self):
        self.write_state(codex=self.codex_buckets(), antigravity=self.agy_buckets())
        status = json.loads(asyncio.run(server.bridge_status()))
        self.assertNotIn("antigravity_quota", status)
        levels = status["budget"]["levels"]
        self.assertEqual(levels["claude"], "unknown")
        self.assertIn(levels["codex"], {"normal", "spend", "save"})
        self.assertEqual(set(status["budget"]["antigravity"]["groups"]), {"gemini", "argon", "third_party"})
        self.assertIn("single", status["budget"]["antigravity"]["pick"])
        self.assertEqual(status["version"], "0.4.0")

    # -- antigravity picks
    def prepare_agy(self, **params):
        return server._prepare("antigravity", "hi", params)

    def test_picks_argon_save_gives_neon_head(self):
        self.write_config({"antigravity_tiers": self.TIERS})
        self.write_state(antigravity=self.agy_buckets(argon=0.1))
        prepared = self.prepare_agy(team=True)
        self.assertNotIn("error", prepared)
        self.assertEqual(prepared["model"], "gemini-4-neon-high")
        self.assertEqual(prepared["selected_model"], "gemini-4-neon-high")
        self.assertEqual(prepared["team_worker"], "gemini-4-hydrogen-high")
        self.assertEqual(server._cooldown_key(prepared), "antigravity:gemini-4-neon-high")
        self.assertEqual(self.prepare_agy()["model"], "gemini-4-hydrogen-high")
        self.assertEqual(self.prepare_agy(team=True, model="explicit-model")["model"], "explicit-model")

    def test_head_is_same_in_command_cooldown_key_and_header(self):
        self.write_config({"antigravity_tiers": self.TIERS})
        self.write_state(antigravity=self.agy_buckets(argon=0.1))
        seen = {}

        async def fake_run(cmd, cwd, stdin, timeout, **kw):
            seen.update(cmd=cmd, stdin=stdin)
            return {"ok": True, "returncode": 0, "stdout": json.dumps({"response": "done"}), "stderr": ""}
        prepared = self.prepare_agy(team=True, cwd=str(self.root))
        with patch.object(server, "_resolve_agy", return_value="agy"), patch.object(server, "_run_subprocess", fake_run):
            asyncio.run(server._invoke_worker(prepared))
        self.assertEqual(seen["cmd"][seen["cmd"].index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(server._cooldown_key(prepared), "antigravity:gemini-4-neon-high")
        self.assertIn("[Team lead]", seen["stdin"])
        self.assertIn("use gemini-4-hydrogen-high for them", seen["stdin"])

    def test_picks_without_strong_model_and_without_state(self):
        self.write_config({"antigravity_tiers": {**self.TIERS, "strong": ""}})
        self.write_state(antigravity=self.agy_buckets(argon=0.1))
        self.assertEqual(self.prepare_agy(team=True)["model"], "gemini-4-argon-high")
        (self.data / "budget_state.json").unlink()
        old = self.prepare_agy(team=True)
        self.assertEqual((old["model"], old["team_worker"]), ("gemini-4-argon-high", "gemini-4-hydrogen-high"))
        self.assertEqual(self.prepare_agy()["model"], "")

    def test_gemini_blocked_uses_argon_and_all_blocked_refuses(self):
        self.write_state(antigravity=self.agy_buckets(gemini=0.0))
        prepared = self.prepare_agy()
        self.assertNotIn("error", prepared)
        self.assertEqual(prepared["model"], "gemini-4-argon-high")
        self.write_state(antigravity=self.agy_buckets(gemini=0.0, argon=0.0, third=0.0))
        with patch.object(server, "_run_subprocess") as run:
            refused = self.prepare_agy()
            run.assert_not_called()
        self.assertEqual(refused["error"], "COOLDOWN")

    # -- refusal and warning
    def test_blocked_department_is_refused_without_a_process(self):
        self.write_state(codex=self.codex_buckets(used5h=100, allowed=False))
        with patch.object(server, "_run_subprocess") as run, patch.object(server, "_run_codex") as run_codex:
            result = asyncio.run(server._delegate("codex", "hi", {}))
            run.assert_not_called()
            run_codex.assert_not_called()
        self.assertEqual(result["error"], "COOLDOWN")
        self.assertIn("budget is used up until", result["detail"])
        self.assertIn("5h 0% left", result["detail"])
        self.assertEqual(server._load_cooldowns(), {})
        self.assertFalse((self.data / "cooldowns.json").exists())

    def test_save_adds_exactly_one_warning(self):
        self.write_state(codex=self.codex_buckets(used5h=90))
        prepared = server._prepare("codex", "hi", {})
        self.assertNotIn("error", prepared)
        self.assertEqual(len([w for w in prepared["warnings"] if w.startswith("BUDGET:")]), 1)

        async def fake(**kw):
            return {"ok": True, "output": "fine"}
        with patch.object(server, "_run_codex", fake):
            result = asyncio.run(server._delegate("codex", "hi", {}))
        self.assertTrue(result["ok"])
        self.assertEqual(len([w for w in result["warnings"] if w.startswith("BUDGET:")]), 1)

    def test_unknown_and_stale_never_block(self):
        self.assertNotIn("error", server._prepare("codex", "hi", {}))  # no state file
        self.write_state(age=2000, codex=self.codex_buckets(used5h=100, allowed=False))
        prepared = server._prepare("codex", "hi", {})
        self.assertNotIn("error", prepared)
        self.assertFalse([w for w in prepared["warnings"] if w.startswith("BUDGET:")])
        (self.data / "budget_state.json").write_text(json.dumps(
            {"codex": {"ok": False, "error": "boom", "checked_at": time.time()}}), encoding="utf-8")
        self.assertNotIn("error", server._prepare("codex", "hi", {}))
        (self.data / "budget_state.json").write_text("{ not json", encoding="utf-8")
        self.assertNotIn("error", server._prepare("codex", "hi", {}))

    # -- background refresh
    def test_refresh_scheduled_after_delegation_and_failure_is_harmless(self):
        async def fake(**kw):
            return {"ok": True, "output": "fine"}

        async def scenario():
            result = await server._delegate("codex", "hi", {})
            await asyncio.gather(*list(server._BUDGET_TASKS))
            return result
        with patch.object(server, "_run_codex", fake), patch.object(self.budget, "refresh") as refresh:
            result = asyncio.run(scenario())
            self.assertEqual(result["output"], "fine")
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.kwargs["only"], ["codex"])
            self.assertTrue(refresh.call_args.kwargs["force"])
        with patch.object(server, "_run_codex", fake), \
                patch.object(self.budget, "refresh", side_effect=RuntimeError("boom")):
            failed = asyncio.run(scenario())
        self.assertTrue(failed["ok"])
        self.assertEqual(failed["output"], "fine")
        self.assertNotIn("warnings", failed)

    def test_refusal_does_not_schedule_refresh(self):
        self.write_state(codex=self.codex_buckets(used5h=100, allowed=False))

        async def scenario():
            await server._delegate("codex", "hi", {})
            await asyncio.gather(*list(server._BUDGET_TASKS))
        with patch.object(self.budget, "refresh") as refresh:
            asyncio.run(scenario())
            refresh.assert_not_called()

    # -- the bridge's own data folder
    def test_data_folder_left_out_of_snapshot(self):
        project = self.root / "project"
        project.mkdir()
        self.data = project / "data"
        with patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.data)}):
            for use_git in (False, True):
                if use_git:
                    server.subprocess.run(["git", "-C", str(project), "init"], capture_output=True,
                                          creationflags=server.subprocess_create_no_window(), timeout=10)
                before = server._snapshot_tree_sync(str(project))
                self.assertEqual(before["method"], "git" if use_git else "scan")
                (project / f"out{use_git}.txt").write_text("x", encoding="utf-8")
                (self.data / "jobs").mkdir(parents=True, exist_ok=True)
                (self.data / "budget_state.json").write_text(f"{{}}{use_git}", encoding="utf-8")
                (self.data / "jobs" / f"j{use_git}.json").write_text("{}", encoding="utf-8")
                after = server._snapshot_tree_sync(str(project))
                self.assertEqual(server._diff_snapshots(before, after)["files"], [f"out{use_git}.txt"])


class OpenSourceHardeningTests(unittest.TestCase):
    def test_home_dir_prefers_agent_bridge_home_env(self):
        with tempfile.TemporaryDirectory() as td:
            first = str(Path(td) / "agent-bridge-home")
            second = str(Path(td) / "ai-coding-root")
            third = str(Path(td) / "config-home")
            with patch.dict(os.environ, {"AGENT_BRIDGE_HOME": first, "AI_CODING_ROOT": second}), \
                 patch.object(server, "_load_config", return_value={"home_dir": third}):
                self.assertEqual(server._home_dir(), Path(first))
            env_without_primary = {k: v for k, v in os.environ.items() if k != "AGENT_BRIDGE_HOME"}
            env_without_primary["AI_CODING_ROOT"] = second
            with patch.dict(os.environ, env_without_primary, clear=True), \
                 patch.object(server, "_load_config", return_value={"home_dir": third}):
                self.assertEqual(server._home_dir(), Path(second))
            env_without_both = {k: v for k, v in os.environ.items() if k not in {"AGENT_BRIDGE_HOME", "AI_CODING_ROOT"}}
            with patch.dict(os.environ, env_without_both, clear=True), \
                 patch.object(server, "_load_config", return_value={"home_dir": third}):
                self.assertEqual(server._home_dir(), Path(third))

    def test_home_dir_falls_back_to_module_directory(self):
        env_clean = {k: v for k, v in os.environ.items() if k not in {"AGENT_BRIDGE_HOME", "AI_CODING_ROOT"}}
        with patch.dict(os.environ, env_clean, clear=True), \
             patch.object(server, "_load_config", return_value={}):
            self.assertEqual(server._home_dir(), server.PROJECT_DIR)
            self.assertEqual(server._home_dir(), Path(server.__file__).resolve().parent)

    def test_home_dir_relative_config_is_resolved_against_project_dir(self):
        env_clean = {k: v for k, v in os.environ.items() if k not in {"AGENT_BRIDGE_HOME", "AI_CODING_ROOT"}}
        with patch.dict(os.environ, env_clean, clear=True), \
             patch.object(server, "_load_config", return_value={"home_dir": "relative-home/sub"}):
            self.assertEqual(server._home_dir(), server.PROJECT_DIR / "relative-home" / "sub")
        with patch.dict(os.environ, env_clean, clear=True), \
             patch.object(server, "_load_config", return_value={"home_dir": 12345}):
            self.assertEqual(server._home_dir(), server.PROJECT_DIR)

    def test_relative_data_dir_is_resolved_against_project_dir(self):
        with tempfile.TemporaryDirectory() as td:
            fake_project = Path(td) / "project_root"
            other_cwd = Path(td) / "other_cwd"
            fake_project.mkdir()
            other_cwd.mkdir()
            env_without_data = {k: v for k, v in os.environ.items() if k != "AGENT_BRIDGE_DATA_DIR"}
            with patch.object(server, "PROJECT_DIR", fake_project), \
                 patch.dict(os.environ, env_without_data, clear=True), \
                 patch.object(server, "_load_config", return_value={"data_dir": "rel_cfg_data"}):
                prev_cwd = os.getcwd()
                os.chdir(other_cwd)
                try:
                    self.assertEqual(server._data_dir(), fake_project / "rel_cfg_data")
                finally:
                    os.chdir(prev_cwd)
            with patch.object(server, "PROJECT_DIR", fake_project), \
                 patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": "rel_env_data"}), \
                 patch.object(server, "_load_config", return_value={"data_dir": "rel_cfg_data"}):
                prev_cwd = os.getcwd()
                os.chdir(other_cwd)
                try:
                    self.assertEqual(server._data_dir(), fake_project / "rel_env_data")
                finally:
                    os.chdir(prev_cwd)

    def test_opencode_path_config_wins(self):
        with tempfile.TemporaryDirectory() as td:
            custom_bin = Path(td) / "custom-opencode.exe"
            custom_bin.write_text("binary", encoding="utf-8")
            version_bin = Path(td) / "ai.opencode.desktop" / "cli" / "9.9.9-x64" / "opencode-cli.exe"
            version_bin.parent.mkdir(parents=True)
            version_bin.write_text("binary", encoding="utf-8")
            with patch.dict(os.environ, {"APPDATA": td, "OPENCODE_BIN": "", "OPENCODE_V2_BIN": ""}), \
                 patch.object(server, "_load_config", return_value={"opencode_path": str(custom_bin)}):
                self.assertEqual(server._resolve_opencode(), str(custom_bin))
                self.assertEqual(server._resolve_opencode_v2(), str(custom_bin))

    def test_opencode_env_override_beats_config(self):
        with tempfile.TemporaryDirectory() as td:
            env_bin = Path(td) / "env-opencode.exe"
            env_v2_bin = Path(td) / "env-opencode-cli.exe"
            cfg_bin = Path(td) / "cfg-opencode.exe"
            for p in (env_bin, env_v2_bin, cfg_bin):
                p.write_text("binary", encoding="utf-8")
            with patch.dict(os.environ, {"OPENCODE_BIN": str(env_bin), "OPENCODE_V2_BIN": str(env_v2_bin)}), \
                 patch.object(server, "_load_config", return_value={"opencode_path": str(cfg_bin)}):
                self.assertEqual(server._resolve_opencode(), str(env_bin))
                self.assertEqual(server._resolve_opencode_v2(), str(env_v2_bin))
            with patch.dict(os.environ, {"OPENCODE_BIN": "", "OPENCODE_V2_BIN": str(env_v2_bin)}), \
                 patch.object(server, "_load_config", return_value={"opencode_path": str(cfg_bin)}):
                self.assertEqual(server._resolve_opencode(), str(env_v2_bin))

    def test_opencode_picks_newest_version_folder(self):
        with tempfile.TemporaryDirectory() as td:
            cli_root = Path(td) / "ai.opencode.desktop" / "cli"
            for ver in ("2.1.3-x64", "2.10.0-x64", "2.2.0-x64"):
                exe = cli_root / ver / "opencode-cli.exe"
                exe.parent.mkdir(parents=True)
                exe.write_text("binary", encoding="utf-8")
            expected = str(cli_root / "2.10.0-x64" / "opencode-cli.exe")
            with patch.dict(os.environ, {"APPDATA": td, "OPENCODE_BIN": "", "OPENCODE_V2_BIN": ""}), \
                 patch.object(server, "_load_config", return_value={}):
                self.assertEqual(server._resolve_opencode_v2(), expected)
                self.assertEqual(server._resolve_opencode(), expected)
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"APPDATA": td, "OPENCODE_BIN": "", "OPENCODE_V2_BIN": ""}), \
                 patch.object(server, "_load_config", return_value={}), \
                 patch.object(server.shutil, "which", side_effect=lambda name: "/usr/bin/opencode" if name == "opencode" else None):
                self.assertEqual(server._resolve_opencode(), "/usr/bin/opencode")

    def test_allowed_commands_rejects_flag_injection(self):
        raw = "git diff,--dangerously-skip-permissions"
        with self.assertRaises(ValueError):
            server._validate_allowed_commands(raw)
        with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
            res = asyncio.run(server._delegate("claude", "hi", {"allowed_commands": raw}))
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "INVALID_ARGUMENT")
            direct = asyncio.run(server._run_claude("hi", allowed_commands=raw))
            self.assertFalse(direct["ok"])
            self.assertEqual(direct["error"], "INVALID_ARGUMENT")
            spawn.assert_not_called()

    def test_allowed_commands_rejects_shell_metacharacters(self):
        raw = "git diff; rm -rf ."
        with self.assertRaises(ValueError):
            server._validate_allowed_commands(raw)
        for bad in (
            raw,
            'git commit -m "msg"',
            "git 'status'",
            "echo `id`",
            "echo $HOME",
            "git diff & whoami",
            "git log | head",
            "cat < input",
            "echo a > out",
            "git diff\nrm -rf .",
            "echo (subshell)",
            "a" * 81,
            ",".join(f"cmd{i}" for i in range(21)),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server._validate_allowed_commands(bad)
                with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                    res = asyncio.run(server._delegate("claude", "hi", {"allowed_commands": bad}))
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["error"], "INVALID_ARGUMENT")
                    spawn.assert_not_called()

    def test_allowed_commands_rejects_wildcards(self):
        for bad in ("*", "git *", "git:*"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server._validate_allowed_commands(bad)
                with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                    res = asyncio.run(server._delegate("claude", "hi", {"allowed_commands": bad}))
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["error"], "INVALID_ARGUMENT")
                    spawn.assert_not_called()

    def test_allowed_commands_rejects_control_characters(self):
        for bad in ("git\x00x", "git\tdiff"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server._validate_allowed_commands(bad)
                with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                    res = asyncio.run(server._delegate("claude", "hi", {"allowed_commands": bad}))
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["error"], "INVALID_ARGUMENT")
                    spawn.assert_not_called()

    def test_allowed_commands_rejects_leading_space_flag(self):
        raw = " --flag"
        with self.assertRaises(ValueError):
            server._validate_allowed_commands(raw)
        with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
            res = asyncio.run(server._delegate("claude", "hi", {"allowed_commands": raw}))
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "INVALID_ARGUMENT")
            spawn.assert_not_called()

    def test_allowed_commands_accepts_plain_prefixes(self):
        self.assertEqual(
            server._validate_allowed_commands("dotnet test, git diff"),
            ["dotnet test", "git diff"],
        )

    def test_allowed_commands_builds_expected_allowed_tools(self):
        captured = []

        async def fake(cmd, *args, **kwargs):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": '{"result":"OK","is_error":false}', "stderr": ""}

        with tempfile.TemporaryDirectory() as td, \
             patch.object(server, "_resolve_claude", return_value="claude"), \
             patch.object(server, "_run_subprocess", fake):
            res_edit = asyncio.run(server._run_claude("hi", td, permission_mode="edit", allowed_commands="dotnet test, git diff"))
            self.assertTrue(res_edit["ok"], res_edit)
            cmd_edit = captured[-1]
            tools_edit = cmd_edit[cmd_edit.index("--allowedTools") + 1].split(",")
            self.assertEqual(
                tools_edit,
                ["Bash(dotnet test)", "Bash(dotnet test *)", "Bash(git diff)", "Bash(git diff *)"],
            )
            res_read = asyncio.run(server._run_claude("hi", td, permission_mode="read", allowed_commands="dotnet test, git diff"))
            self.assertTrue(res_read["ok"], res_read)
            cmd_read = captured[-1]
            tools_read = cmd_read[cmd_read.index("--allowedTools") + 1].split(",")
            bash_tools = [t for t in tools_read if t.startswith("Bash(")]
            self.assertEqual(
                bash_tools,
                ["Bash(dotnet test)", "Bash(dotnet test *)", "Bash(git diff)", "Bash(git diff *)"],
            )

    def test_prompt_file_outside_allowed_roots_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            cwd_dir = Path(td) / "cwd"
            tmp_dir = Path(td) / "tmp"
            outside_dir = Path(td) / "outside"
            for d in (cwd_dir, tmp_dir, outside_dir):
                d.mkdir()
            outside_file = outside_dir / "prompt.txt"
            outside_file.write_text("outside content", encoding="utf-8")
            with patch.object(server.tempfile, "gettempdir", return_value=str(tmp_dir)), \
                 patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                res = asyncio.run(server._delegate("codex", "hi", {"cwd": str(cwd_dir), "prompt_file": str(outside_file)}))
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                spawn.assert_not_called()

    def test_prompt_file_inside_cwd_is_accepted(self):
        async def fake(**kwargs):
            return {"ok": True, "output": kwargs["prompt"]}

        with tempfile.TemporaryDirectory() as td:
            cwd_dir = Path(td) / "cwd"
            tmp_dir = Path(td) / "tmp"
            (cwd_dir / "nested").mkdir(parents=True)
            tmp_dir.mkdir()
            prompt_path = cwd_dir / "nested" / "prompt.txt"
            prompt_path.write_text("inside cwd text", encoding="utf-8")
            with patch.object(server.tempfile, "gettempdir", return_value=str(tmp_dir)), \
                 patch.object(server, "_run_codex", fake):
                res = asyncio.run(server._delegate("codex", "hello", {"cwd": str(cwd_dir), "prompt_file": str(prompt_path)}))
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["output"], "hello\n\ninside cwd text")

    def test_prompt_file_in_configured_root_is_accepted(self):
        async def fake(**kwargs):
            return {"ok": True, "output": kwargs["prompt"]}

        with tempfile.TemporaryDirectory() as td:
            cwd_dir = Path(td) / "cwd"
            tmp_dir = Path(td) / "tmp"
            cfg_root = Path(td) / "shared_prompts"
            for d in (cwd_dir, tmp_dir, cfg_root):
                d.mkdir()
            prompt_path = cfg_root / "prompt.txt"
            prompt_path.write_text("configured root text", encoding="utf-8")
            with patch.object(server.tempfile, "gettempdir", return_value=str(tmp_dir)), \
                 patch.object(server, "_load_config", return_value={"prompt_file_roots": [str(cfg_root)]}), \
                 patch.object(server, "_run_codex", fake):
                res = asyncio.run(server._delegate("codex", "hello", {"cwd": str(cwd_dir), "prompt_file": str(prompt_path)}))
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["output"], "hello\n\nconfigured root text")

    def test_prompt_file_in_credential_folder_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            for folder in (
                ".claude", ".claude-pro", ".codex", ".gemini", ".ssh",
                ".antigravity", ".aws", ".azure", ".gnupg", ".kube", ".docker",
            ):
                with self.subTest(folder=folder):
                    cred_dir = Path(td) / folder
                    cred_dir.mkdir(exist_ok=True)
                    secret_file = cred_dir / "prompt.txt"
                    secret_file.write_text("secret", encoding="utf-8")
                    with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                        res = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "prompt_file": str(secret_file)}))
                        self.assertFalse(res["ok"])
                        self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                        self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                        spawn.assert_not_called()

    def test_prompt_file_env_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            for name in (".env", ".env.local", ".env.production", ".envrc", ".npmrc", ".netrc", "_netrc", ".pypirc", ".git-credentials"):
                with self.subTest(name=name):
                    env_file = Path(td) / name
                    env_file.write_text("API_KEY=secret", encoding="utf-8")
                    with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                        res = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "prompt_file": str(env_file)}))
                        self.assertFalse(res["ok"])
                        self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                        self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                        spawn.assert_not_called()

    def test_prompt_file_cwd_drive_root_is_not_a_root(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td) / "tmp"
            tmp_dir.mkdir()
            prompt_path = Path(td) / "prompt.txt"
            prompt_path.write_text("hello", encoding="utf-8")
            drive_root = str(Path(prompt_path.anchor))
            with patch.object(server.tempfile, "gettempdir", return_value=str(tmp_dir)), \
                 patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                res = asyncio.run(server._delegate("codex", "hi", {"cwd": drive_root, "prompt_file": str(prompt_path)}))
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                spawn.assert_not_called()

    def test_prompt_file_cwd_home_is_not_a_root(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "users" / "alice"
            work_dir = fake_home / "work"
            tmp_dir = Path(td) / "tmp"
            work_dir.mkdir(parents=True)
            tmp_dir.mkdir()
            prompt_path = work_dir / "prompt.txt"
            prompt_path.write_text("hello", encoding="utf-8")
            for bad_cwd in (fake_home, fake_home.parent):
                with self.subTest(bad_cwd=bad_cwd), \
                     patch.object(server.Path, "home", return_value=fake_home), \
                     patch.object(server.tempfile, "gettempdir", return_value=str(tmp_dir)), \
                     patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                    res = asyncio.run(server._delegate("codex", "hi", {"cwd": str(bad_cwd), "prompt_file": str(prompt_path)}))
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                    self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                    spawn.assert_not_called()

    def test_prompt_file_claude_json_next_to_forbidden_dir_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            secret = Path(td) / ".claude.json"
            secret.write_text('{"oauthAccount":{}}', encoding="utf-8")
            with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                res = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "prompt_file": str(secret)}))
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                spawn.assert_not_called()

    def test_prompt_file_dotenv_suffix_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            prod_env = Path(td) / "prod.env"
            prod_env.write_text("SECRET=1", encoding="utf-8")
            with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                res = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "prompt_file": str(prod_env)}))
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res["detail"], "prompt_file is outside the allowed folders")
                spawn.assert_not_called()

    def test_prompt_file_temp_root_is_only_agent_bridge_subfolder(self):
        async def fake(**kwargs):
            return {"ok": True, "output": kwargs["prompt"]}

        with tempfile.TemporaryDirectory() as td:
            plain_temp_file = Path(td) / "other_app.txt"
            plain_temp_file.write_text("plain temp", encoding="utf-8")
            bridge_temp_dir = Path(td) / "agent-bridge"
            bridge_temp_dir.mkdir()
            bridge_temp_file = bridge_temp_dir / "allowed.txt"
            bridge_temp_file.write_text("bridge temp", encoding="utf-8")
            with patch.object(server.tempfile, "gettempdir", return_value=td), \
                 patch.object(server, "_run_codex", fake):
                rejected = asyncio.run(server._delegate("codex", "hi", {"prompt_file": str(plain_temp_file)}))
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(rejected["detail"], "prompt_file is outside the allowed folders")
                accepted = asyncio.run(server._delegate("codex", "hi", {"prompt_file": str(bridge_temp_file)}))
                self.assertTrue(accepted["ok"], accepted)
                self.assertEqual(accepted["output"], "hi\n\nbridge temp")

    def test_prompt_file_invalid_utf8_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad_utf8 = Path(td) / "binary.txt"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            with patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                res = asyncio.run(server._delegate("codex", "hi", {"cwd": td, "prompt_file": str(bad_utf8)}))
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res["detail"], "prompt_file must be valid UTF-8")
                spawn.assert_not_called()

    def test_prompt_file_outside_roots_error_does_not_reveal_existence(self):
        with tempfile.TemporaryDirectory() as td:
            cwd_dir = Path(td) / "cwd"
            tmp_dir = Path(td) / "tmp"
            outside_dir = Path(td) / "outside"
            for d in (cwd_dir, tmp_dir, outside_dir):
                d.mkdir()
            existing = outside_dir / "exists.txt"
            existing.write_text("secret", encoding="utf-8")
            missing = outside_dir / "does_not_exist.txt"
            with patch.object(server.tempfile, "gettempdir", return_value=str(tmp_dir)), \
                 patch.object(server.asyncio, "create_subprocess_exec") as spawn:
                res_existing = asyncio.run(server._delegate("codex", "hi", {"cwd": str(cwd_dir), "prompt_file": str(existing)}))
                res_missing = asyncio.run(server._delegate("codex", "hi", {"cwd": str(cwd_dir), "prompt_file": str(missing)}))
                self.assertEqual(res_existing["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res_missing["error"], "PROMPT_FILE_INVALID")
                self.assertEqual(res_existing["detail"], "prompt_file is outside the allowed folders")
                self.assertEqual(res_existing["detail"], res_missing["detail"])
                spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
