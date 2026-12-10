from __future__ import annotations

import subprocess
import asyncio
import errno
import inspect
import io
import json
import os
import tempfile
import types
import threading
import sys
import time
import unittest
from pathlib import Path
from datetime import datetime
from contextlib import nullcontext

import jobstore
import server
from unittest.mock import AsyncMock, patch, Mock

_REAL_CODEX_MCP_NAMES = server._codex_mcp_names
_REAL_AGY_QUOTA = server._agy_quota
_REAL_AGY_MODELS = server._agy_models
_REAL_AGY_PRIVATE_PATHS = server._agy_private_paths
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
        patch.object(server, "AI_CODING_ROOT", root),
        patch.object(server, "_codex_mcp_names", return_value=[]),
        patch.object(server, "_agy_quota", return_value=None),
        patch.object(server, "_agy_models", return_value=None),
        patch.object(server, "_agy_private_paths", return_value=[]),
        patch.object(server, "_budget_readers", return_value={}),
    ])
    for item in _TEST_PATCHES:
        item.start()


def tearDownModule():
    for item in reversed(_TEST_PATCHES):
        item.stop()
    _TEST_ROOT.cleanup()


class RemovedLocalDepartmentTests(unittest.TestCase):
    def test_local_agent_is_unknown(self):
        for agent in ("local", "ollama", "opencode"):
            for params in ({}, {"team": True}):
                with self.subTest(agent=agent, params=params):
                    result = server._prepare(agent, "hello", params)
                    self.assertEqual(result.get("error"), "UNKNOWN_AGENT")

    def test_status_has_no_local_worker(self):
        with tempfile.TemporaryDirectory() as td:
            notes = Path(td) / "notes.md"
            notes.write_text(
                "## local\n- 2026-12-01 legacy note\n\n"
                "## codex\n- 2026-12-01 current note\n",
                encoding="utf-8",
            )
            with patch.object(server, "_notes_path", return_value=notes):
                status = json.loads(asyncio.run(server.bridge_status(verbose=True)))
        self.assertEqual(set(status["workers"]), {"codex", "antigravity", "claude"})
        self.assertNotIn("ollama", status)
        self.assertEqual(status["notes"], {"codex": ["2026-12-01 current note"]})

    def test_add_worker_note_rejects_local(self):
        with tempfile.TemporaryDirectory() as td:
            notes = Path(td) / "notes.md"
            with patch.object(server, "_notes_path", return_value=notes):
                result = json.loads(asyncio.run(server.add_worker_note("local", "retired")))
            self.assertEqual(result.get("error"), "UNKNOWN_AGENT")
            self.assertEqual(set(result["allowed"]), {"codex", "antigravity", "claude", "general"})
            self.assertFalse(notes.exists())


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

    def test_parse_claude_and_agy_outputs(self):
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


    def test_invalid_cwd_rejected_cleanly(self):
        out = json.loads(asyncio.run(server.delegate_codex("hi", cwd=r"Z:\__definitely_does_not_exist_12345__")))
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "INVALID_CWD")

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

class FoundationTests(unittest.TestCase):
    def test_prompt_file_and_validation(self):
        async def fake(**kwargs):
            return {"ok": True, "output": kwargs["prompt"]}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_run_codex", fake):
            file = Path(td) / "prompt.txt"
            file.write_text("file\x00text", encoding="utf-8")
            result = asyncio.run(server._delegate("codex", "hello", {"prompt_file": str(file)}))
            self.assertEqual(result["output"], "hello\n\nfiletext")
            self.assertRegex(result["id"], r"^[0-9a-f]{10}$")
            for path in (str(Path(td) / "missing"), "relative.txt"):
                self.assertEqual(asyncio.run(server._delegate("codex", "", {"prompt_file": path}))["error"], "PROMPT_FILE_INVALID")
            file.write_bytes(b"x" * 200001)
            self.assertEqual(asyncio.run(server._delegate("codex", "", {"prompt_file": str(file)}))["error"], "PROMPT_FILE_INVALID")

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
            str(server.PROJECT_DIR), "", 3.0))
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

    def _stream(self, *events):
        return "\n".join(json.dumps(event) for event in events) + "\n"

    def test_claude_stream_json_parses_result_event(self):
        stdout = self._stream(
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking"},
                                                          {"type": "tool_use", "name": "Bash", "input": {}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "final text",
             "session_id": "s1", "total_cost_usd": 0.5, "num_turns": 3,
             "modelUsage": {"haiku": {"inputTokens": 4, "outputTokens": 2}},
             "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm x"}}]})
        result = server._parse_claude_output({"ok": True, "returncode": 0, "stdout": stdout, "stderr": ""})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["output"], "final text")
        self.assertEqual(result["session_id"], "s1")
        self.assertEqual(result["models_used"], ["haiku"])
        self.assertEqual(result["usage"], {"input": 4, "output": 2, "cost_usd": 0.5})
        self.assertEqual(result["meta"]["num_turns"], 3)
        self.assertEqual(result["meta"]["permission_denials"], 1)
        error = server._parse_claude_output({"ok": False, "returncode": 1, "stderr": "", "stdout": self._stream(
            {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": None})})
        self.assertEqual(error["error"], "MAX_TURNS")

    def test_claude_json_format_still_parses(self):
        stdout = json.dumps({"type": "result", "result": "old", "is_error": False, "session_id": "o"})
        result = server._parse_claude_output({"ok": True, "returncode": 0, "stdout": stdout, "stderr": ""})
        self.assertEqual((result["ok"], result["output"], result["session_id"]), (True, "old", "o"))
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": '{"result":"OK"}', "stderr": ""}
        config = {"claude_output_format": "json", "claude_config_dir": "~/x"}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_resolve_claude", return_value="claude"), \
                patch.object(server, "_load_config", return_value=config), patch.object(server, "_run_subprocess", fake):
            self.assertTrue(asyncio.run(server._run_claude("hi", td))["ok"])
        self.assertEqual(captured[0][captured[0].index("--output-format") + 1], "json")
        self.assertNotIn("--verbose", captured[0])

    def test_claude_stream_timeout_keeps_partial_text(self):
        stdout = self._stream(
            {"type": "system", "subtype": "init", "session_id": "s2"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "part one"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "part two"}]}})
        result = server._parse_claude_output(
            {"ok": False, "error": "TIMEOUT", "stdout": stdout + '{"type":"assis', "stderr": ""})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "TIMEOUT")
        self.assertIn("part one", result["output"])
        self.assertIn("part two", result["output"])
        self.assertTrue(any(w.startswith("PARTIAL_OUTPUT") for w in result["warnings"]), result["warnings"])
        self.assertEqual(result["session_id"], "s2")

    def test_claude_cmd_has_verbose_with_stream_json(self):
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": '{"type":"result","result":"OK"}', "stderr": ""}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_resolve_claude", return_value="claude"), \
                patch.object(server, "_run_subprocess", fake):
            asyncio.run(server._run_claude("hi", td))
        cmd = captured[0]
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", cmd)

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

    def test_reset_time_formats(self):
        now = time.time()
        self.assertAlmostEqual(server._reset_time("Resets in 92h43m9s", now) - now, 92*3600+43*60+9)
        self.assertEqual(datetime.fromtimestamp(server._reset_time("try again at Nov 18th, 2026 1:26 AM.")).hour, 1)
        self.assertGreater(server._reset_time("try again at 10:56 AM.", now), now)


class PrivateDataGuardTests(unittest.TestCase):
    PROMPT = "summarise C:\\Users\\x\\.claude\\settings.json"

    def test_direct_calls_to_codex_and_antigravity_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            for agent in ("codex", "antigravity", "agy"):
                prepared = server._prepare(agent, self.PROMPT, {"cwd": td})
                self.assertEqual(prepared["error"], "PRIVATE_DATA", agent)
                self.assertIn("claude", prepared["detail"])
                self.assertIn("Antigravity", prepared["detail"])
            prepared = server._prepare("claude", self.PROMPT, {"cwd": td})
            self.assertNotEqual(prepared.get("error"), "PRIVATE_DATA")

    def test_omitted_cwd_checks_the_servers_own_folder(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, ".env").write_text("A=1", encoding="utf-8")
            before = os.getcwd()
            os.chdir(td)
            try:
                self.assertEqual(server._prepare("codex", "summarize src", {})["error"], "PRIVATE_DATA")
                self.assertNotEqual(server._prepare("claude", "summarize src", {}).get("error"), "PRIVATE_DATA")
            finally:
                os.chdir(before)

    def test_prompt_file_cwd_and_tools(self):
        with tempfile.TemporaryDirectory() as td:
            file = Path(td, "p.txt")
            file.write_text("key sk-ant-api03-" + "a" * 30, encoding="utf-8")
            prepared = server._prepare("codex", "hi", {"cwd": td, "prompt_file": str(file)})
            self.assertEqual(prepared["error"], "PRIVATE_DATA")
            Path(td, ".env").write_text("A=1", encoding="utf-8")
            self.assertEqual(server._prepare("codex", "hi", {"cwd": td})["error"], "PRIVATE_DATA")
            self.assertNotEqual(server._prepare("claude", "hi", {"cwd": td}).get("error"), "PRIVATE_DATA")
            for call in (server.delegate_codex(self.PROMPT, cwd=td), server.delegate_antigravity(self.PROMPT, cwd=td),
                         server.start_agent_job("codex", self.PROMPT, cwd=td),
                         server.start_agent_job("antigravity", self.PROMPT, cwd=td)):
                self.assertEqual(json.loads(asyncio.run(call))["error"], "PRIVATE_DATA")
            results = json.loads(asyncio.run(server.run_parallel_agents([
                {"agent": "codex", "prompt": self.PROMPT, "cwd": td},
                {"agent": "antigravity", "prompt": self.PROMPT, "cwd": td}])))
            self.assertEqual([r["error"] for r in results["results"]], ["PRIVATE_DATA"] * 2)

    def test_claude_runs_get_deny_rules_in_every_mode(self):
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": '{"result":"OK","is_error":false}', "stderr": ""}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_resolve_claude", return_value="claude"), \
                patch.object(server, "_run_subprocess", fake):
            for mode in ("read", "edit", "auto", "manual", "dontAsk"):
                asyncio.run(server._run_claude("hi", td, permission_mode=mode))
                rules = captured[-1][captured[-1].index("--disallowedTools") + 1].split(",")
                self.assertEqual(rules, list(server.CLAUDE_DENY_RULES), mode)
        self.assertEqual(len(server.CLAUDE_DENY_RULES), 8)
        for rule in ("Read(~/.claude*/.credentials.json)", "Edit(~/.codex/auth.json)",
                     "Read(~/.gemini/oauth_creds.json)", "Edit(~/.ssh/**)"):
            self.assertIn(rule, server.CLAUDE_DENY_RULES)

    def test_codex_network_flag_only_for_dispatch_writers_without_web(self):
        captured = []
        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}
        flag = ["-c", "sandbox_workspace_write.network_access=false"]
        def has(cmd):
            return any(cmd[i:i + 2] == flag for i in range(len(cmd)))
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_resolve_codex_cmd", return_value=["codex"]), \
                patch.object(server, "_run_subprocess", fake), patch.object(server, "_codex_mcp_names", return_value=[]):
            asyncio.run(server._run_codex("hi", td, sandbox="workspace-write"))
            self.assertFalse(has(captured[-1]))
            asyncio.run(server._run_codex("hi", td, sandbox="workspace-write", block_network=True))
            self.assertTrue(has(captured[-1]))
            asyncio.run(server._run_codex("hi", td, sandbox="read-only", block_network=True))
            self.assertFalse(has(captured[-1]))

    def test_dispatch_job_quota_before_uses_the_picked_models_group(self):
        report = {"departments": {"antigravity": {
            "level": "normal", "groups": {"gemini": "normal", "third_party": "blocked"},
            "model_groups": {"hydrogen": "gemini", "claude": "third_party"}, "buckets": [
                {"group": "gemini", "window_minutes": 300, "left": 0.39},
                {"group": "gemini", "window_minutes": 10080, "left": 0.27, "pace": 0.45},
                {"group": "third_party", "window_minutes": 300, "left": 0.0},
                {"group": "third_party", "window_minutes": 10080, "left": 0.9, "pace": 1.0}]}}}
        seen = []

        def capture(prepared, started, spec=None):
            seen.append(spec)
            return {"job_id": "j"}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_start_job", capture),                 patch.object(server, "_load_agy_models", AsyncMock()),                 patch.object(server, "_antigravity_model", return_value="gemini-4-hydrogen-high"),                 patch.object(server, "_budget_report", return_value=report):
            spec = {"agent": "antigravity", "mode": "plan", "model": "", "prompt": "hi", "cwd": td,
                    "plan_id": "p", "worktree": "", "needs": ["read", "web"],
                    "quota_before": {"left_5h": 0.0, "left_week": 0.27}}
            asyncio.run(server._start_dispatch_job(spec))
        self.assertEqual(seen[-1]["quota_before"], {"left_5h": 0.39, "left_week": 0.27})

    def test_dispatch_job_notes_an_unreadable_group_quota(self):
        seen = []

        def capture(prepared, started, spec=None):
            seen.append(spec)
            return {"job_id": "j"}
        with tempfile.TemporaryDirectory() as td, patch.object(server, "_start_job", capture), \
                patch.object(server, "_load_agy_models", AsyncMock()), \
                patch.object(server, "_antigravity_model", return_value="gemini-4-hydrogen-high"), \
                patch.object(server.dispatch, "quota_views", side_effect=OSError("budget state locked")):
            spec = {"agent": "antigravity", "mode": "plan", "model": "", "prompt": "hi", "cwd": td,
                    "plan_id": "p", "worktree": "", "needs": ["read", "web"],
                    "quota_before": {"left_5h": 0.5, "left_week": 0.27}}
            asyncio.run(server._start_dispatch_job(spec))
        self.assertEqual(seen[-1]["quota_before"], {"left_5h": 0.5, "left_week": 0.27})
        self.assertIn("QUOTA_BEFORE_UNREAD: OSError: budget state locked", seen[-1]["quota_before_note"])

    def test_dispatch_job_sets_network_block_from_needs(self):
        with tempfile.TemporaryDirectory() as td:
            seen = []
            def capture(prepared, started, spec=None):
                seen.append(prepared.get("codex_no_network", False))
                return {"job_id": "j"}
            for needs, expected in ((["read", "edit"], True), (["read", "edit", "web"], False)):
                spec = {"agent": "codex", "mode": "workspace-write", "prompt": "hi", "cwd": td,
                        "plan_id": "p", "worktree": "", "needs": needs}
                with patch.object(server, "_start_job", capture):
                    asyncio.run(server._start_dispatch_job(spec))
                self.assertEqual(seen[-1], expected, needs)


class WriterTests(unittest.TestCase):
    def test_write_cwd_restrictions_and_fallback(self):
        for agent, mode in (("codex", "workspace-write"), ("claude", "edit")):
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

    def test_read_only_unexpected_changes_name_files(self):
        with tempfile.TemporaryDirectory() as td:
            async def fake(**kw):
                for i in range(7):
                    (Path(td) / f"f{i}.txt").write_text("x", encoding="utf-8")
                return {"ok": True, "output": "OK"}
            with patch.object(server, "_run_antigravity", fake):
                result = asyncio.run(server._delegate("agy", "hi", {"cwd": td}))
            warning = result["warnings"][0]
            self.assertIn("f0.txt", warning)
            self.assertIn("f4.txt", warning)
            self.assertNotIn("f5.txt", warning)
            self.assertIn("another session or editor may have changed them", warning.lower())
            self.assertIn("check before blaming the worker", warning)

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
                path = jobstore.job_dir(server._data_dir(), job_id) / "job.json"
                record = json.loads(path.read_text(encoding="utf-8"))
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
            path = server._data_dir() / "jobs" / "foreign.json"
            server._atomic_json(path, {"job_id": "foreign", "agent": "codex", "status": "running", "started_at": time.time(), "server_pid": -1})
            self.assertEqual(json.loads(await server.check_agent_job("foreign"))["status"], "lost")
            listing = json.loads(await server.list_agent_jobs())
            self.assertTrue(all("elapsed_seconds" in job for job in listing["jobs"]))
        asyncio.run(scenario())

    def test_status_warns_about_orphaned_worktrees(self):
        orphan = server._data_dir() / "worktrees" / "abc" / "task" / "gone"
        orphan.mkdir(parents=True)
        (orphan / ".git").write_text("gitdir: " + str(orphan / "missing") + "\n", encoding="utf-8")
        (server._data_dir() / "worktrees" / "empty" / "task").mkdir(parents=True)
        status = json.loads(asyncio.run(server.bridge_status()))
        self.assertTrue(any(str(orphan) in w and "by hand" in w for w in status["warnings"]))
        self.assertFalse((server._data_dir() / "worktrees" / "empty").exists())
        self.assertTrue(orphan.is_dir())

    def test_notes_newest_first_status_and_limits(self):
        self.notes.write_text("# Notes\n\n## codex\n- 2026-01-01 old\n\n## general\n- 2026-01-01 other\n", encoding="utf-8")
        self.assertEqual(json.loads(asyncio.run(server.add_worker_note("codex", "first")))["count"], 2)
        asyncio.run(server.add_worker_note("codex", "second"))
        asyncio.run(server.add_worker_note("antigravity", "new heading"))
        status = json.loads(asyncio.run(server.bridge_status()))
        self.assertTrue(status["notes"]["codex"][0].endswith("second"))
        self.assertTrue(status["notes"]["codex"][1].endswith("first"))
        self.assertIn("antigravity", status["notes"])
        self.assertEqual(status["version"], server.BRIDGE_VERSION)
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


class JobFolderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / "Çelikışık data"
        self.enterContext(patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.data)}))
        self.enterContext(patch.object(server, "_JOBS", {}))
        self.enterContext(patch.object(server, "_JOB_TASKS", {}))

    def foreign_job(self, job_id, status, **owner):
        return jobstore.create_job(self.data, {
            "job_id": job_id, "agent": "codex", "status": status, "started_at": time.time(),
            **owner,
        }, "foreign prompt")

    def fake_codex(self, *code):
        self.enterContext(patch.object(server, "_resolve_codex_cmd", return_value=[
            sys.executable, "-u", "-c", "\n".join(code),
        ]))

    async def test_job_dir_has_brief_events_result(self):
        self.fake_codex(
            "import json, sys",
            "print(json.dumps({'type': 'item.completed', 'item': "
            "{'type': 'agent_message', 'text': sys.stdin.read()}}))",
            "print('stderr canary', file=sys.stderr)",
        )
        started = json.loads(await server.start_agent_job("codex", "Çelikışık prompt", team=True))
        job_id = started["job_id"]
        checked = json.loads(await server.check_agent_job(job_id, wait_seconds=10))
        folder = self.data / "jobs" / job_id
        record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        brief = (folder / "brief.md").read_bytes().decode("utf-8")
        self.assertIn("[Team lead]", brief)
        self.assertTrue(brief.endswith("Çelikışık prompt"))
        self.assertEqual(checked["status"], "done")
        self.assertEqual(checked["result"]["output"], brief)
        self.assertEqual(record["status"], "done")
        self.assertEqual(record["server_pid"], os.getpid())
        self.assertEqual(record["server_started"], jobstore.process_identity(os.getpid()))
        for key in ("mode", "model", "cwd"):
            self.assertEqual(record[key], checked["result"][key])
        self.assertEqual(record["result_summary"], {
            "ok": True, "error": None, "output_chars": len(brief), "files_changed": 0,
        })
        self.assertNotIn("result", record)
        self.assertEqual(json.loads((folder / "result.json").read_text(encoding="utf-8")), checked["result"])
        self.assertIn("item.completed", (folder / "events.log").read_text(encoding="utf-8"))
        self.assertIn("stderr canary", (folder / "stderr.log").read_text(encoding="utf-8"))

    async def test_foreign_finished_job_readable(self):
        self.foreign_job("finished", "done", server_pid=-1)
        result = {"ok": True, "error": None, "output": "foreign answer"}
        jobstore.write_result(self.data, "finished", result)
        checked = json.loads(await server.check_agent_job("finished"))
        self.assertEqual(checked["status"], "done")
        self.assertEqual(checked["result"], result)
        compact = json.loads(await server.check_agent_job("finished", full=False))
        self.assertEqual(compact["result"], {"ok": True, "error": None, "output_chars": 14})

    def writer_job(self, job_id, status="done", **fields):
        return self.foreign_job(job_id, status, **{"plan_id": "p1", "task_id": "T1", "branch": "task/p1-t1",
                                                   "base": "a" * 40, "checks": {"passed": True}, **fields})

    async def test_next_step_on_finished_writer_job(self):
        self.writer_job("w1")
        self.writer_job("w2", checks={"passed": False})
        self.foreign_job("w3", "done", plan_id="p1", task_id="T1", branch="task/p1-t1", base="abc1234")
        self.writer_job("w4", review_fixes=True)
        self.writer_job("w5", review_fixes=True, checks={"passed": False})
        for full in (True, False):
            nexts = {job_id: json.loads(await server.check_agent_job(job_id, full=full)).get("next")
                     for job_id in ("w1", "w2", "w3", "w4", "w5")}
            self.assertEqual(nexts["w1"], 'review before merge: plan_dispatch a read task with jury 2 over '
                             '"git diff aaaaaaaaaa task/p1-t1" with the spec in its inputs; send findings '
                             'back with continue_job("w1", from_review=<summary or juror job id>); then merge')
            self.assertIn('"git diff abc1234 task/p1-t1"', nexts["w3"])
            self.assertEqual(nexts["w2"], 'checks still fail: continue_job("w2", note=...) or fix a few '
                             'lines yourself; then review before merge')
            self.assertEqual(nexts["w4"], 'review fixes are in: read the diff; a problem you still see goes back '
                             'with continue_job("w4", note=<what is wrong>) before you merge; fix it yourself '
                             'only when it is a few lines; then merge')
            self.assertTrue(nexts["w5"].startswith("checks still fail"))

    async def test_parent_shows_passed_checks_of_its_fix_round(self):
        self.writer_job("p1", checks={"passed": False}, fix_job_id="p2")
        self.writer_job("p2", checks={"passed": True})
        self.writer_job("c1", checks={"passed": False}, continued_by="c2")
        self.writer_job("c2", checks={"passed": False}, continued_by="c3")
        self.writer_job("c3", checks={"passed": True})
        self.writer_job("r1", checks={"passed": False}, fix_job_id="r2")
        self.writer_job("r2", status="running", checks=None)
        for full in (True, False):
            for job_id in ("p1", "c1"):
                checked = json.loads(await server.check_agent_job(job_id, full=full))
                self.assertTrue(checked["checks"]["passed"], job_id)
                self.assertTrue(checked["next"].startswith("review before merge"), checked["next"])
            running = json.loads(await server.check_agent_job("r1", full=full))
            self.assertFalse(running["checks"]["passed"])
            self.assertEqual(running["next"], "continuation r2 is still running: wait for it")

    async def test_chain_tail_decides_checks_and_next(self):
        self.writer_job("a1", checks={"passed": True}, continued_by="a2")
        self.writer_job("a2", status="cancelled", checks=None)
        self.writer_job("b1", checks={"passed": True}, continued_by="b2")
        self.writer_job("b2", status="running", checks=None)
        self.writer_job("d1", checks={"passed": False}, fix_job_id="d2")
        self.writer_job("d2", checks={"passed": False})
        self.writer_job("e1", checks={"passed": False}, fix_job_id="e2")
        self.writer_job("e2", checks={"passed": True}, continued_by="e3")
        self.writer_job("e3", review_fixes=True)
        for full in (True, False):
            got = {j: json.loads(await server.check_agent_job(j, full=full))
                   for j in ("a1", "b1", "d1", "e1")}
            self.assertEqual(got["a1"]["successor"], {"job_id": "a2", "status": "cancelled"})
            self.assertTrue(got["a1"]["next"].startswith('continuation a2 ended cancelled: continue_job("a2"'))
            self.assertEqual(got["b1"]["next"], "continuation b2 is still running: wait for it")
            self.assertIn('continue_job("d2"', got["d1"]["next"])
            self.assertTrue(got["d1"]["next"].startswith("checks still fail"))
            self.assertTrue(got["e1"]["checks"]["passed"])
            self.assertTrue(got["e1"]["next"].startswith("review fixes are in"))
            self.assertIn('continue_job("e3"', got["e1"]["next"])

    async def test_bridge_wait_follows_continuations_and_skips_superseded_in_warnings(self):
        import bridge_wait
        self.writer_job("f1", checks={"passed": False}, fix_job_id="f2")
        self.writer_job("f2", checks={"passed": False}, continued_by="f3")
        self.writer_job("f3", checks={"passed": True})
        record, _, finished = bridge_wait._resolve(self.data, "f1")
        self.assertTrue(finished)
        self.assertEqual(bridge_wait._checks_state(record), "passed")
        for n in range(5):
            self.writer_job(f"g{n}", checks={"passed": False}, fix_job_id=f"h{n}", finished_at=n,
                            agent="codex")
            self.writer_job(f"h{n}", checks={"passed": True}, finished_at=n + 0.5, agent="codex")
        self.assertEqual(server._failed_checks_warnings(), [])

    async def test_no_next_step_for_other_jobs(self):
        self.foreign_job("r1", "done", plan_id="p1", task_id="T1", branch="")
        self.foreign_job("r2", "done", agent="x", plan_id="p1", task_id="T1", member=1)
        self.foreign_job("r3", "done", jury_summary_for="p1-T1-jury", plan_id="p1", branch="task/p1-t1")
        self.foreign_job("r4", "done")
        self.writer_job("r5", "failed")
        self.writer_job("r6", "cancelled")
        self.writer_job("r7", "running", server_pid=os.getpid(),
                        server_started=jobstore.owner_fields()["server_started"])
        for job_id in ("r1", "r2", "r3", "r4", "r5", "r6", "r7"):
            for full in (True, False):
                self.assertNotIn("next", json.loads(await server.check_agent_job(job_id, full=full)), job_id)

    def jury_files(self, group):
        inputs = jobstore.job_dir(self.data, group) / "inputs"
        inputs.mkdir(parents=True, exist_ok=True)
        for name in ("2-self.md", "1-a.md"):
            (inputs / name).write_text(name, encoding="utf-8")
        return [str((inputs / name).resolve()) for name in ("1-a.md", "2-self.md")]

    async def test_jury_member_outputs_on_summary_job(self):
        expected = self.jury_files("p1-T1-jury")
        self.foreign_job("sum1", "done", jury_summary_for="p1-T1-jury")
        for full in (True, False):
            checked = json.loads(await server.check_agent_job("sum1", full=full))
            self.assertEqual(checked["jury_member_outputs"], expected)

    async def test_jury_member_outputs_on_juror(self):
        self.foreign_job("j1", "done", plan_id="p1", task_id="T1")
        for full in (True, False):
            self.assertNotIn("jury_member_outputs", json.loads(await server.check_agent_job("j1", full=full)))
        expected = self.jury_files("p1-T1-jury")
        for full in (True, False):
            checked = json.loads(await server.check_agent_job("j1", full=full))
            self.assertEqual(checked["jury_member_outputs"], expected)

    async def test_no_jury_member_outputs_on_plain_job(self):
        self.jury_files("p1-T1-jury")
        self.foreign_job("plain", "done")
        self.foreign_job("other", "done", plan_id="p1", task_id="T2")
        for job_id in ("plain", "other"):
            self.assertNotIn("jury_member_outputs", json.loads(await server.check_agent_job(job_id)))

    async def test_foreign_dead_owner_is_lost(self):
        self.foreign_job("dead", "running", server_pid=-1, server_started="old identity")
        self.assertEqual(json.loads(await server.check_agent_job("dead"))["status"], "lost")
        self.assertEqual(json.loads(await server.peek_agent_job("dead"))["status"], "lost")
        self.assertEqual(json.loads(await server.cancel_agent_job("dead"))["status"], "lost")
        self.assertEqual(jobstore.read_job(self.data, "dead")["status"], "running")
        self.assertEqual(jobstore.running_counts(self.data), {})

    async def test_foreign_live_owner_stays_running(self):
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)",
            creationflags=server.subprocess_create_no_window(),
        )
        try:
            identity = jobstore.process_identity(child.pid)
            self.assertIsNotNone(identity)
            self.foreign_job("live", "running", server_pid=child.pid, server_started=identity)
            self.foreign_job("reused", "running", server_pid=child.pid, server_started=identity + "-old")
            with patch.object(server.asyncio, "wait", side_effect=AssertionError("cannot wait on foreign task")):
                self.assertEqual(json.loads(await server.check_agent_job("live", 240))["status"], "running")
            self.assertEqual(json.loads(await server.cancel_agent_job("live"))["status"], "running")
            self.assertEqual(json.loads(await server.check_agent_job("reused"))["status"], "lost")
            self.assertEqual(jobstore.running_counts(self.data), {"codex": 1})
        finally:
            if child.returncode is None:
                child.kill()
            await child.wait()

    async def test_peek_tool_on_running_job(self):
        self.fake_codex(
            "import json, sys, time",
            "sys.stdin.read()",
            "for text in ('first', 'second'):",
            "    print(json.dumps({'type': 'item.completed', 'item': "
            "{'type': 'agent_message', 'text': text}}))",
            "time.sleep(60)",
        )
        self.assertEqual(json.loads(await server.peek_agent_job("../bad"))["error"], "UNKNOWN_JOB_ID")
        started = json.loads(await server.start_agent_job("codex", "peek", timeout_seconds=30))
        job_id = started["job_id"]
        try:
            deadline = time.monotonic() + 8
            while True:
                preview = json.loads(await server.peek_agent_job(job_id))
                if len(preview["events"]) >= 2 or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(preview, {
                "job_id": job_id, "agent": "codex", "status": "running",
                "format": "codex-jsonl", "events": ["msg: first", "msg: second"],
            })
            self.assertEqual(json.loads(await server.peek_agent_job(job_id, 1))["events"], ["msg: second"])
        finally:
            await server.cancel_agent_job(job_id)

    async def test_peek_empty_claude_log_depends_on_output_format(self):
        from pathlib import Path
        job = {"job_id": "c1", "agent": "claude", "status": "running"}
        with tempfile.TemporaryDirectory() as td:
            events = Path(td) / "events.log"
            events.write_text("", encoding="utf-8")
            with patch.object(server, "_find_job", return_value=job), \
                    patch.object(server.jobstore, "effective_status", return_value="running"), \
                    patch.object(server.jobstore, "output_paths", return_value=(events, Path(td) / "e.log")):
                for fmt, expected in (("stream-json", ("empty", [])),
                                      ("json", ("claude-json", ["output arrives when the job ends"]))):
                    with patch.object(server, "_load_config", return_value={"claude_output_format": fmt}):
                        preview = json.loads(await server.peek_agent_job("c1"))
                    self.assertEqual((preview["format"], preview["events"]), expected)

    async def test_list_jobs_all_processes(self):
        self.foreign_job("foreign", "running", server_pid=-1)
        async def fake(**kwargs):
            return {"ok": True, "output": "done"}
        with patch.object(server, "_run_codex", fake):
            local = json.loads(await server.start_agent_job("codex", "local"))["job_id"]
            await server.check_agent_job(local, wait_seconds=2)
        default = json.loads(await server.list_agent_jobs())
        self.assertEqual([job["job_id"] for job in default["jobs"]], [local])
        combined = json.loads(await server.list_agent_jobs(all_processes=True))
        self.assertEqual(combined["count"], 2)
        self.assertEqual({job["job_id"]: job["status"] for job in combined["jobs"]},
                         {local: "done", "foreign": "lost"})
        self.assertTrue(all("result" not in job for job in combined["jobs"]))

    async def test_agy_resume_turns_append_to_events(self):
        first = agy_cut_short()
        second = agy_answer("resumed answer")
        run = server._run_subprocess
        prompts = []

        async def fake_cli(cmd, cwd, prompt, timeout, **kwargs):
            prompts.append(prompt)
            fixture = second if "--conversation" in cmd else first
            code = f"import sys; print({fixture['stdout']!r}); print({fixture['stderr']!r}, file=sys.stderr)"
            return await run([sys.executable, "-c", code], cwd, prompt, timeout, **kwargs)

        with patch.object(server, "_resolve_agy", return_value="unused"), \
             patch.object(server, "_run_subprocess", fake_cli):
            started = json.loads(await server.start_agent_job("antigravity", "agy prompt", cwd=_TEST_ROOT.name))
            job_id = started["job_id"]
            result = json.loads(await server.check_agent_job(job_id, wait_seconds=10))["result"]
        self.assertEqual(result["output"], "resumed answer")
        self.assertEqual(result["meta"]["resumed"], 1)
        folder = self.data / "jobs" / job_id
        self.assertEqual((folder / "brief.md").read_text(encoding="utf-8"), prompts[0])
        events = (folder / "events.log").read_text(encoding="utf-8")
        self.assertIn(first["stdout"], events)
        self.assertIn(second["stdout"], events)
        self.assertLess(events.index(first["stdout"]), events.index(second["stdout"]))
        self.assertIn(first["stderr"], (folder / "stderr.log").read_text(encoding="utf-8"))


class DispatchWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Bridge Çelikışık ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"codex_default_model": "test-codex", "max_parallel": {"codex": 1}}))
        self.enterContext(patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.data)}))
        self.enterContext(patch.object(server, "CONFIG_PATH", self.config))
        self.enterContext(patch.object(server, "_JOBS", {}))
        self.enterContext(patch.object(server, "_JOB_TASKS", {}))
        self.work = self.root / "work"
        self.work.mkdir()

    def brief(self, **fields):
        return {"id": "task", "goal": "Read the files.", "inputs": ["README.md"],
                "needs": ["read"], "size": "S", "done": "Report the findings.",
                "output": "Three bullets", "cwd": str(self.work), "pin": "codex", **fields}

    async def plan(self, **fields):
        return json.loads(await server.plan_dispatch([self.brief(**fields)]))

    async def test_plan_needs_cwd_for_shell_and_tests(self):
        for needs in (["read", "shell"], ["tests"], ["read", "web", "tests"]):
            plan = await self.plan(needs=needs, cwd="")
            self.assertEqual(plan["error"], "BRIEF_INCOMPLETE", needs)
            self.assertTrue(any("cwd" in text for text in plan["problems"]["task"]), plan)
        for needs in (["read"], ["read", "web"]):
            plan = await self.plan(needs=needs, cwd="")
            self.assertTrue(plan["ok"], plan)

    async def test_plan_warns_about_relative_untracked_done_path(self):
        repo = self.work
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "tracked").mkdir()
        (repo / "tracked" / "run.py").write_text("x", encoding="utf-8")
        subprocess.run(["git", "add", "tracked"], cwd=repo, check=True)
        (repo / ".venv" / "Scripts").mkdir(parents=True)
        (repo / "my venv" / "Scripts").mkdir(parents=True)
        cases = {r".venv\Scripts\python -m pytest": True, "venv/bin/python x.py": True,
                 "./venv/bin/python x.py": True, "tracked/run.py --go": False,
                 "python -m pytest": False, "pytest -q": False, str(repo / ".venv" / "python") + " -m x": False,
                 r"python .venv\Scripts\x.py": True, r"cmd /c venv\x.bat": True,
                 '"my venv/Scripts/python.exe" -m pytest': True,
                 "python -m pytest tracked/run.py": False, "python tracked/run.py": False}
        for done, warns in cases.items():
            plan = await self.plan(needs=["edit", "tests"], owned_paths=["a.py"], done=done)
            self.assertTrue(plan["ok"], plan)
            hits = [w for w in plan["warnings"] if w.startswith("done: ") and "not in git" in w]
            self.assertEqual(bool(hits), warns, (done, plan["warnings"]))
            if warns:
                self.assertIn("is relative and not in git; a bridge worktree will not have it, "
                              "use an absolute path", hits[0])

    async def test_plan_and_run_dispatch_tools_roundtrip(self):
        fake = AsyncMock(return_value={"ok": True, "output": "read the file"})
        with patch.object(server, "_run_codex", fake), patch.object(server.budget, "refresh", return_value={}) as refresh:
            plan = await self.plan()
            self.assertTrue(plan["ok"], plan)
            self.assertEqual(plan["tasks"][0]["model"], "test-codex")
            fake.assert_not_awaited()
            self.assertEqual(jobstore.list_jobs(self.data), [])
            invalid = json.loads(await server.run_dispatch(plan["plan_id"], "[]"))
            self.assertEqual(invalid["error"], "INVALID_OVERRIDES")
            started = json.loads(await server.run_dispatch(plan["plan_id"], '{"task":{"pin":"codex"}}'))
            self.assertTrue(started["ok"], started)
            job_id = started["jobs"][0]["job_id"]
            checked = json.loads(await server.check_agent_job(job_id, wait_seconds=5))
        self.assertEqual(checked["status"], "done")
        record = jobstore.read_job(self.data, job_id)
        self.assertEqual((record["plan_id"], record["task_id"], record["model"], record["effort"],
                          record["timeout_seconds"], record["team"]),
                         (plan["plan_id"], "task", "test-codex", "low", 600, False))
        self.assertIn("## Goal\nRead the files.", record["prompt"])
        self.assertIn("quota_before", record)
        self.assertEqual(fake.await_args.kwargs["model"], "test-codex")
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.kwargs, {"force": True, "only": ["codex"]})

    async def test_private_data_task_is_never_continued_on_codex(self):
        plan = await self.plan(pin="claude", needs=["read", "private_data"])
        self.assertTrue(plan["ok"], plan)
        self.config.write_text('{"claude_allow_orchestrator_account":true}', encoding="utf-8")
        with patch.object(server, "_run_claude", AsyncMock(return_value={"ok": False, "error": "WORKER_ERROR"})):
            started = json.loads(await server.run_dispatch(plan["plan_id"]))
            job_id = started["jobs"][0]["job_id"]
            await server.check_agent_job(job_id, wait_seconds=5)
        codex = Mock()
        codex.lane.department = "codex"
        with patch.object(server.dispatch, "_route_followup", return_value=(codex, {})):
            denied = json.loads(await server.continue_job(job_id, to="codex"))
        self.assertEqual(denied["error"], "PRIVATE_DATA")
        self.assertIn("private_data", denied["detail"])

    async def test_continue_note_with_private_text_is_refused_for_codex(self):
        plan = await self.plan()
        fake = AsyncMock(return_value={"ok": False, "error": "WORKER_ERROR"})
        with patch.object(server, "_run_codex", fake):
            started = json.loads(await server.run_dispatch(plan["plan_id"]))
            job_id = started["jobs"][0]["job_id"]
            await server.check_agent_job(job_id, wait_seconds=5)
            denied = json.loads(await server.continue_job(
                job_id, to="codex", note="use sk-ant-api03-" + "z" * 30))
        self.assertEqual(denied["error"], "PRIVATE_DATA")
        self.assertIn("claude", denied["detail"])

    async def test_continue_job_same_worktree_and_private_data_filter(self):
        from worktrees import ensure_repo

        (self.work / "owned.txt").write_text("before", encoding="utf-8")
        ensure_repo(self.work)
        plan = await self.plan(pin="claude", needs=["read", "edit", "private_data"],
                               done="verifier", owned_paths=["owned.txt"])
        self.assertTrue(plan["ok"], plan)
        self.config.write_text('{"auto_continue":"ask","claude_allow_orchestrator_account":true}',
                               encoding="utf-8")

        async def fail(*args, **kwargs):
            record = jobstore.list_jobs(self.data)[0]
            worktree = Path(record["worktree"])
            (worktree / "owned.txt").write_text("partial work\n", encoding="utf-8")
            (worktree / "partial.txt").write_text("new file\n", encoding="utf-8")
            events, _ = jobstore.output_paths(self.data, record["job_id"])
            events.write_text("\n".join(f"progress {i:02}" for i in range(20)), encoding="utf-8")
            return {"ok": False, "error": "WORKER_ERROR"}

        with patch.object(server, "_run_claude", side_effect=fail):
            started = json.loads(await server.run_dispatch(plan["plan_id"]))
            self.assertTrue(started["ok"], started)
            first = started["jobs"][0]
            failed = json.loads(await server.check_agent_job(first["job_id"], wait_seconds=5))
            self.assertNotIn("continue_suggested", failed)

        denied = json.loads(await server.continue_job(first["job_id"], to="codex"))
        self.assertEqual(denied["error"], "NO_LANE")
        original_dir = jobstore.job_dir(self.data, first["job_id"])
        original = (original_dir / "brief.md").read_text(encoding="utf-8")
        with patch.object(server, "_run_claude", AsyncMock(return_value={
            "ok": False, "error": "WORKER_ERROR"
        })):
            continued = json.loads(await server.continue_job(first["job_id"], note="Keep the edits."))
            self.assertTrue(continued["ok"], continued)
            job_id = continued["job_id"]
            checked = json.loads(await server.check_agent_job(job_id, wait_seconds=5))

        self.assertTrue(continued["lane"].startswith("claude/"))
        self.assertEqual(continued["branch"], first["branch"])
        self.assertEqual(checked["worktree"], first["worktree"])
        self.assertEqual(checked["continued_from"], first["job_id"])
        self.assertTrue(checked["continue_suggested"])
        self.assertEqual(jobstore.read_job(self.data, first["job_id"])["continued_by"], job_id)
        self.assertEqual(json.loads(await server.check_agent_job(first["job_id"]))["continued_by"], job_id)
        prompt = jobstore.read_job(self.data, job_id)["prompt"]
        self.assertTrue(prompt.startswith(original.rstrip()))
        self.assertIn("progress 05", prompt)
        self.assertIn("progress 19", prompt)
        self.assertNotIn("progress 04", prompt)
        self.assertIn("owned.txt", prompt)
        self.assertIn("partial.txt", prompt)
        self.assertIn("1 file changed", prompt)
        self.assertIn("1 untracked file\n", prompt)
        self.assertIn("Keep the edits.", prompt)

        inputs = jobstore.job_dir(self.data, "pR-T-jury") / "inputs"
        inputs.mkdir(parents=True)
        (inputs / "1-codex.md").write_text("report", encoding="utf-8")
        jobstore.create_job(self.data, {"job_id": "jur1", "status": "done", "plan_id": "pR",
                                        "task_id": "T", "jury_summary": "orchestrator"}, "brief")
        with patch.object(server, "_run_claude", AsyncMock(return_value={
            "ok": False, "error": "WORKER_ERROR"
        })):
            missing = json.loads(await server.continue_job(job_id, from_review="nope"))
            reviewed = json.loads(await server.continue_job(
                job_id, from_review="jur1", note="Mind the edge case."))
        self.assertEqual(missing["error"], "BRIEF_INCOMPLETE")
        self.assertTrue(reviewed["ok"], reviewed)
        review_prompt = jobstore.read_job(self.data, reviewed["job_id"])["prompt"]
        self.assertIn("- " + str((inputs / "1-codex.md").resolve()), review_prompt)
        self.assertIn("The files above hold a review of your branch: its summary, if any, and the "
                      "reviewers' reports with repros. Read the reports first. The note below, if any, "
                      "holds scope decisions", review_prompt)
        self.assertIn("every other finding in files you own is yours. Reproduce each one first, fix it "
                      "if it reproduces and breaks the spec, and add a test that fails before your fix. "
                      "End your answer with the findings you skipped and why.", review_prompt)
        self.assertIn("Mind the edge case.", review_prompt)
        self.assertTrue(jobstore.read_job(self.data, reviewed["job_id"])["review_fixes"])
        with patch.object(server, "_run_claude", AsyncMock(return_value={
            "ok": False, "error": "WORKER_ERROR"
        })):
            await server.check_agent_job(reviewed["job_id"], wait_seconds=5)
            again = json.loads(await server.continue_job(reviewed["job_id"], note="One more."))
        self.assertTrue(again["ok"], again)
        self.assertTrue(jobstore.read_job(self.data, again["job_id"])["review_fixes"])

    async def test_quota_failure_auto_continues_to_another_department(self):
        self.config.write_text('{"claude_allow_orchestrator_account":true}', encoding="utf-8")
        report = {"departments": {
            "codex": {"level": "normal", "buckets": []},
            "claude": {"level": "normal", "buckets": []},
            "antigravity": {"level": "blocked", "buckets": []},
        }}
        quota_error = AsyncMock(return_value={"ok": False, "error": "QUOTA_EXHAUSTED"})
        worker = AsyncMock(return_value={"ok": True, "output": "finished"})
        with patch.object(server, "_budget_report", return_value=report), \
             patch.object(server, "_update_cooldown"), patch.object(server, "_run_codex", quota_error), \
             patch.object(server, "_run_claude", worker):
            plan = await self.plan()
            started = json.loads(await server.run_dispatch(plan["plan_id"]))
            first = started["jobs"][0]["job_id"]
            failed = json.loads(await server.check_agent_job(first, wait_seconds=5))
            second = failed["continued_by"]
            checked = json.loads(await server.check_agent_job(second, wait_seconds=5))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(checked["status"], "done")
        self.assertEqual(checked["continued_from"], first)
        self.assertEqual(checked["agent"], "claude")
        quota_error.assert_awaited_once()
        worker.assert_awaited_once()

    async def test_own_usage_persisted_and_expires(self):
        def usage(percent):
            return json.dumps([{"label": "5-hour", "percentUsed": percent}])

        path = self.data / "own_usage.json"
        with patch.object(server.time, "time", return_value=1800000000.0):
            report = json.loads(await server.bridge_budget(own_usage=usage(10)))
            self.assertIn("max", report["departments"])
            self.assertEqual(json.loads(path.read_text())["text"], usage(10))
            planned = json.loads(await server.plan_dispatch([self.brief()], own_usage=usage(20)))
            self.assertEqual(json.loads(path.read_text())["text"], usage(20))
            await server.run_dispatch(planned["plan_id"], '{"task":"skip"}', own_usage=usage(30))
            self.assertEqual(json.loads(path.read_text()), {"text": usage(30), "at": 1800000000.0})
        for age, present in [(600, True), (601, False)]:
            with self.subTest(age=age), patch.object(server.time, "time", return_value=1800000000.0 + age):
                plan = await self.plan(pin="")
                self.assertEqual("self lane ranked last: Max level unknown; give legwork to departments or haiku/sonnet self workers, not your own model" not in plan["warnings"], present)

    async def test_running_counts_across_processes_limit_routing(self):
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(20)",
            creationflags=server.subprocess_create_no_window(),
        )
        try:
            identity = jobstore.process_identity(child.pid)
            self.assertIsNotNone(identity)
            jobstore.create_job(self.data, {"job_id": "foreign", "agent": "codex", "status": "running",
                                          "server_pid": child.pid, "server_started": identity,
                                          "started_at": time.time()}, "foreign brief")
            row, = (await self.plan())["tasks"]
            self.assertTrue(row["queued"])
        finally:
            child.kill()
            await child.wait()
        row, = (await self.plan())["tasks"]
        self.assertFalse(row["queued"])

    async def test_antigravity_department_cools_only_when_all_models_do(self):
        self.config.write_text(json.dumps({"antigravity_models": ["first", "second"]}))
        await server.set_cooldown("antigravity:first", 1)
        row, = (await self.plan(pin="antigravity"))["tasks"]
        self.assertEqual(row["model"], "second")
        await server.set_cooldown("antigravity:second", 1)
        self.assertEqual((await self.plan(pin="antigravity"))["error"], "NO_LANE")

    async def test_after_job_runs_for_dispatch_jobs_only_and_publishes_once(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def after(record, deps):
            self.assertTrue(record["result"]["ok"])
            entered.set()
            await release.wait()
            return {"checks": {"passed": False}, "fix_job_id": "fix-test"}

        worker = AsyncMock(return_value={"ok": True, "output": "worker finished"})
        with patch.object(server, "_run_codex", worker), patch.object(server.dispatch, "after_job", side_effect=after) as hook, \
             patch.object(jobstore, "update_job", wraps=jobstore.update_job) as update:
            plan = await self.plan()
            started = json.loads(await server.run_dispatch(plan["plan_id"]))
            job_id = started["jobs"][0]["job_id"]
            try:
                await asyncio.wait_for(entered.wait(), 5)
                record = jobstore.read_job(self.data, job_id)
                self.assertEqual(record["status"], "running")
                self.assertIsNone(record["finished_at"])
                update.assert_not_called()
            finally:
                release.set()
            checked = json.loads(await server.check_agent_job(job_id, wait_seconds=5))
            self.assertEqual(checked["checks"], {"passed": False})
            update.assert_called_once()
            changes = update.call_args.args[2]
            self.assertEqual((changes["status"], changes["fix_job_id"]), ("done", "fix-test"))
            self.assertIsInstance(changes["finished_at"], float)
            legacy = json.loads(await server.start_agent_job("codex", "legacy"))
            await server.check_agent_job(legacy["job_id"], wait_seconds=5)
            hook.assert_awaited_once()

    async def test_runner_settles_jury_once_the_status_is_terminal(self):
        seen = []

        async def settle(record, deps):
            seen.append(jobstore.read_job(self.data, record["job_id"])["status"])
            return {}

        worker = AsyncMock(return_value={"ok": True, "output": "worker finished"})
        with patch.object(server, "_run_codex", worker), \
                patch.object(server.dispatch, "jury_unsettled", return_value=True), \
                patch.object(server.dispatch, "settle_jury", side_effect=settle):
            plan = await self.plan()
            job_id = json.loads(await server.run_dispatch(plan["plan_id"]))["jobs"][0]["job_id"]
            await server.check_agent_job(job_id, wait_seconds=5)
            await asyncio.wait_for(server._JOB_TASKS[job_id], 5)
        self.assertEqual(seen, ["done"])
        self.assertIs(server._dispatch_deps().cancel_job, server._cancel_dispatch_job)

    async def test_in_place_writer_holds_lock_through_checks_and_fixes_once(self):
        lock_counts = []

        def done(cmd, cwd):
            lock_counts.append(len(list((self.data / "locks").glob("*.json"))))
            return server.dispatch.checks.CheckResult(False, 1, False, 0.1, "failure output")

        build_deps = server._dispatch_deps

        def deps(*args):
            wiring = build_deps(*args)
            wiring.ensure_repo = Mock(side_effect=server.dispatch.worktrees.RepoTooLarge())
            wiring.run_done = done
            return wiring

        worker = AsyncMock(return_value={"ok": True, "output": "attempt done"})
        with patch.object(server, "_run_codex", worker), patch.object(server, "_dispatch_deps", side_effect=deps):
            plan = await self.plan(needs=["edit"], owned_paths=["owned.txt"], done="python -m unittest")
            first = json.loads(await server.run_dispatch(plan["plan_id"]))["jobs"][0]["job_id"]
            finished = json.loads(await server.check_agent_job(first, wait_seconds=5))
            fix = finished["fix_job_id"]
            fixed = json.loads(await server.check_agent_job(fix, wait_seconds=5))
        self.assertFalse(fixed["checks"]["passed"])
        self.assertNotIn("fix_job_id", fixed)
        self.assertEqual(lock_counts, [1, 1])
        self.assertEqual(jobstore.read_job(self.data, fix)["fix_round"], 1)
        self.assertEqual(list((self.data / "locks").glob("*.json")), [])
        self.assertIn("## Previous attempt failed\n`python -m unittest` output:\nfailure output",
                      worker.await_args.kwargs["prompt"])

    async def test_fix_round_reuses_resumable_worker_sessions(self):
        with patch.object(server, "_start_dispatch_job", new_callable=AsyncMock) as start:
            for agent in ("claude", "antigravity", "codex"):
                record = {"agent": agent, "prompt": "Original brief", "done": "check", "review_fixes": True,
                          "worktree": str(self.work), "result": {"session_id": "abc"}}
                await server._dispatch_fix_round(record, "failed")
                params = start.await_args.args[0]
                self.assertEqual(params["worktree"], str(self.work))
                self.assertTrue(params["review_fixes"])
                self.assertEqual(params.get("resume_session_id", ""), "" if agent == "codex" else "abc")

    async def test_record_outcome_objective_fields_and_old_signature(self):
        self.assertFalse(json.loads(await server.record_outcome("j"))["ok"])
        self.assertTrue(json.loads(await server.record_outcome("j", "accepted", "old call"))["ok"])
        objective = await server.record_outcome("j", checks_passed="false", orchestrator_changed_files=0, infra_error="AUTH_REQUIRED")
        self.assertTrue(json.loads(objective)["ok"])
        old, new = server._read_logs()
        self.assertEqual((old["verdict"], old["note"]), ("accepted", "old call"))
        self.assertIs(new["checks_passed"], False)
        self.assertEqual(new["orchestrator_changed_files"], 0)
        self.assertEqual(new["infra_error"], "AUTH_REQUIRED")

    async def test_log_archive_once(self):
        self.data.mkdir()
        for name in ("delegations.jsonl", "delegations.1.jsonl"):
            (self.data / name).write_text(json.dumps({"id": name}) + "\n")
        with patch.object(server.server, "run"):
            with patch.object(server, "BRIDGE_VERSION", "0.4.1"):
                server.main()
            self.assertEqual(len(server._read_logs()), 3)
            with patch.object(server, "BRIDGE_VERSION", "0.5.0"):
                server.main()
                server.main()
        self.assertTrue((self.data / "archive" / ".moved-0.5").is_file())
        self.assertEqual(len(list((self.data / "archive").glob("delegations-pre-0.5*.jsonl"))), 2)
        self.assertEqual([entry["version"] for entry in server._read_logs()], ["0.5.0", "0.5.0"])

    async def test_failed_checks_warning_ignores_infra_errors(self):
        for i in range(5):
            jobstore.create_job(self.data, {"job_id": f"job-{i}", "agent": "codex", "plan_id": "p",
                                          "status": "done", "started_at": float(i), "finished_at": float(i + 1),
                                          "checks": {"passed": i == 0}}, "brief")
        warning = "codex: 4 of the last 5 dispatched jobs failed their checks"
        self.assertIn(warning, (await self.plan())["warnings"])
        self.assertIn(warning, json.loads(await server.bridge_status())["warnings"])
        await server.record_outcome("job-4", checks_passed="false", infra_error="TIMEOUT")
        self.assertNotIn(warning, (await self.plan())["warnings"])

    async def test_bridge_probe_marks_verified(self):
        async def fake(agent, prompt, params):
            self.assertEqual(params["timeout_seconds"], 180)
            cwd = Path(params["cwd"])
            token = (cwd / "token.txt").read_text(encoding="utf-8").strip()
            self.assertNotIn(token, prompt)
            return {"ok": True, "output": token if params["mode"] == "read-only" else "wrong token"}

        with patch.object(server, "_delegate", side_effect=fake) as run:
            result = json.loads(await server.bridge_probe("codex", "read"))
        self.assertEqual(run.await_count, 2)
        self.assertEqual([row["ok"] for row in result["results"]], [True, False])
        stored = json.loads((self.data / "capabilities_verified.json").read_text())
        self.assertTrue(stored["codex/read-only/read"]["ok"])
        self.assertFalse(stored["codex/workspace-write/read"]["ok"])
        row, = (await self.plan())["tasks"]
        self.assertNotIn("unverified: read", row["warnings"])

    async def test_bridge_probe_validates_edit_shell_tests_and_web_evidence(self):
        async def fake(agent, prompt, params):
            cwd = Path(params["cwd"])
            if prompt.startswith("Create probe.txt"):
                (cwd / "probe.txt").write_text(prompt.split()[-1], encoding="utf-8")
                output = "Wrote the file"
            elif prompt.startswith("Run python"):
                output = "42"
            elif prompt.startswith("Write probe_test.py"):
                token = prompt.split("prints ")[1].split()[0]
                (cwd / "probe_test.py").write_text(f'# {token}', encoding="utf-8")
                output = f"{token}\nRan 1 test in 0.001s\n\nOK\n"
            else:
                output = "Example Domain"
            return {"ok": True, "output": output}

        with patch.object(server, "_delegate", side_effect=fake):
            result = json.loads(await server.bridge_probe("codex", "edit,shell,tests,web"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["results"]), 5)

    async def test_bridge_playbook_returns_text_and_version(self):
        content = (server.PROJECT_DIR / "playbook.md").read_text(encoding="utf-8")
        self.assertEqual(json.loads(await server.bridge_playbook()),
                         {"version": content.splitlines()[0], "text": content})

    async def test_status_points_to_playbook(self):
        self.assertEqual(json.loads(await server.bridge_status())["playbook"], "call bridge_playbook")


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
                    self.assertEqual(payload["version"], server.BRIDGE_VERSION)
                    tools = (await session.list_tools()).tools
                    self.assertTrue(all(getattr(tool, "output_schema", getattr(tool, "outputSchema", None)) is None for tool in tools))
                    self.assertIn("cancel_agent_job", [tool.name for tool in tools])
                    self.assertNotIn("delegate_local_agent", [tool.name for tool in tools])
                    schemas = {tool.name: getattr(tool, "input_schema", getattr(tool, "inputSchema", {}))["properties"]
                               for tool in tools}
                    for tool, fields in {
                        "plan_dispatch": {"tasks", "urgent", "orchestrator", "own_usage"},
                        "run_dispatch": {"plan_id", "overrides", "own_usage"},
                        "continue_job": {"job_id", "to", "note", "from_review"},
                        "bridge_probe": {"department", "caps"},
                        "bridge_playbook": set(),
                        "record_outcome": {"delegation_id", "verdict", "note", "checks_passed",
                                           "orchestrator_changed_files", "infra_error"},
                    }.items():
                        self.assertEqual(set(schemas[tool]), fields)
                    for tool, args, expected_key in (
                        ("plan_dispatch", {"tasks": [{}]}, "error"),
                        ("run_dispatch", {"plan_id": "missing"}, "error"),
                        ("continue_job", {"job_id": "missing"}, "error"),
                        ("bridge_probe", {"department": "invalid"}, "error"),
                        ("bridge_playbook", {}, "text"),
                    ):
                        reply = await session.call_tool(tool, args)
                        self.assertFalse(getattr(reply, "is_error", getattr(reply, "isError", None)))
                        self.assertIn(expected_key, json.loads(reply.content[0].text))
                    invalid = await session.call_tool("delegate_codex", {"prompt": ""})
                    self.assertIsNone(getattr(invalid, "structured_content", getattr(invalid, "structuredContent", None)))
                    self.assertEqual(json.loads(invalid.content[0].text)["error"], "EMPTY_PROMPT")
            starts = [json.loads(line) for line in (root / "stdio-data" / "delegations.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(starts[0]["type"], "server_start")
            self.assertEqual(starts[0]["version"], server.BRIDGE_VERSION)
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
        self.assertEqual(result.stdout.strip(), "0.5.0")

    def test_all_tool_docstrings_at_most_five_lines(self):
        names = ("bridge_status", "delegate_codex", "delegate_claude", "delegate_antigravity",
                 "run_parallel_agents", "start_agent_job", "check_agent_job",
                 "cancel_agent_job", "list_agent_jobs", "bridge_stats", "record_outcome",
                 "set_cooldown", "add_worker_note", "bridge_budget", "peek_agent_job",
                 "plan_dispatch", "run_dispatch", "continue_job", "bridge_probe", "bridge_playbook")
        for name in names:
            doc = inspect.getdoc(getattr(server, name))
            self.assertTrue(doc)
            self.assertLessEqual(len(doc.splitlines()), 5, name)

    def test_resolver_overrides_are_honored_without_starting_anything(self):
        with tempfile.TemporaryDirectory() as td:
            file = Path(td) / "fake.exe"
            file.write_text("fake", encoding="utf-8")
            for key, resolver in (("CLAUDE_BIN", server._resolve_claude), ("AGY_BIN", server._resolve_agy)):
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
                {"id": "broken", "agent": "codex"}, {"id": "good", "agent": "claude"}])))["results"]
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
            job = Path(td) / "jobs" / "retryjob.json"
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
            for agent in ("codex", "claude", "antigravity"):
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
                   (server._run_antigravity, "mode"))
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
                    while True:
                        self.assertLess(time.monotonic(), deadline)
                        try:
                            pids = json.loads(pidfile.read_text())
                            break
                        except (OSError, ValueError):
                            # The file is missing, or the child has created it but not written it yet.
                            await asyncio.sleep(0.02)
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
        with patch.object(Path, "open", return_value=Mock()), patch.object(module, method, side_effect=OSError(errno.EIO, "lock I/O failure")):
            with self.assertRaises(OSError) as caught:
                with server._file_lock(Path("unused"), time.monotonic() + 10, "test"):
                    self.fail("must not acquire")
        self.assertEqual(caught.exception.errno, errno.EIO)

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
        tasks = [dict(agent=agent, prompt="task", team=True) for agent in ("claude", "unknown")]
        with patch.object(server, "_execute") as execute:
            results = json.loads(asyncio.run(server.run_parallel_agents(tasks)))["results"]
            self.assertEqual(results[0]["error"], "INVALID_ARGUMENT")
            self.assertEqual(results[0]["detail"], "team mode exists only for codex and antigravity")
            self.assertEqual(results[1]["error"], "UNKNOWN_AGENT")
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


class StaleBudgetRefreshTests(unittest.IsolatedAsyncioTestCase):
    """Stale or missing stored levels are re-read by plan_dispatch/run_dispatch; bridge_status stays fast."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Bridge Çelikışık ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"codex_default_model": "test-codex", "max_parallel": {"codex": 1}}))
        self.enterContext(patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.data)}))
        self.enterContext(patch.object(server, "CONFIG_PATH", self.config))
        self.enterContext(patch.object(server, "_JOBS", {}))
        self.enterContext(patch.object(server, "_JOB_TASKS", {}))
        self.work = self.root / "work"
        self.work.mkdir()

    def brief(self, **fields):
        return {"id": "task", "goal": "Read the files.", "inputs": ["README.md"],
                "needs": ["read"], "size": "S", "done": "Report the findings.",
                "output": "Three bullets", "cwd": str(self.work), "pin": "codex", **fields}

    async def plan(self, **fields):
        return json.loads(await server.plan_dispatch([self.brief(**fields)]))


    def write_stale(self, age=3600):
        self.data.mkdir(parents=True, exist_ok=True)
        old = time.time() - age
        entry = {"ok": True, "buckets": [], "read_at": old, "checked_at": old}
        (self.data / "budget_state.json").write_text(json.dumps({"codex": entry}), encoding="utf-8")

    def save_reader(self, calls):
        def read():
            calls.append(1)
            now = time.time()
            return {"ok": True, "read_at": now, "buckets": server.budget.parse_codex({"rateLimits": {
                "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": now + 3 * 3600},
                "secondary": {"usedPercent": 88, "windowDurationMins": 10080, "resetsAt": now + 5 * 86400}},
                "ordinaryUsageAllowed": True})}
        return read

    async def test_plan_dispatch_refreshes_stale_level(self):
        self.write_stale()
        calls = []
        with patch.object(server, "_budget_readers", return_value={"codex": self.save_reader(calls)}):
            plan = await self.plan()
            await self.plan()  # fresh now: the 120-second cache means no second read
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(len(calls), 1)
        report = server._budget_report()
        self.assertEqual(report["departments"]["codex"]["level"], "save")
        text = json.dumps(plan)
        self.assertNotIn("level unknown", text)

    def agy_payload(self):
        reset = datetime.fromtimestamp(time.time() + 3 * 86400, server.timezone.utc).isoformat()
        return server.budget.parse_antigravity({"command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "g", "window": "weekly", "remaining_fraction": 0.5, "reset_time": reset}]}]}}})

    def wait_idle(self):
        release_deadline = time.monotonic() + 5
        while server.budget._INFLIGHT and time.monotonic() < release_deadline:
            time.sleep(0.02)

    async def test_plan_dispatch_bounded_when_reader_hangs(self):
        self.write_stale()
        release = threading.Event()
        hang_calls = []

        def finish():
            release.set()
            self.wait_idle()  # the abandoned reader thread is done before the data folder goes
        self.addCleanup(finish)

        def hang():
            hang_calls.append(1)
            release.wait(10)
            return {"ok": False, "error": "late"}
        fast = lambda: {"ok": True, "buckets": self.agy_payload(), "read_at": time.time()}
        threads_before = threading.active_count()
        started = time.monotonic()
        with patch.object(server, "_budget_readers", return_value={"codex": hang, "antigravity": fast}), \
                patch.object(server, "STALE_REFRESH_BOUND", 0.3):
            plans = [await self.plan() for _ in range(4)]
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4 * 0.3 + 3)
        self.assertTrue(all(plan["ok"] for plan in plans), plans)
        self.assertEqual(len(hang_calls), 1)  # later calls skip the department whose read is still running
        self.assertLessEqual(threading.active_count() - threads_before, 4)
        report = server._budget_report()["departments"]
        self.assertEqual(report["codex"]["level"], "unknown")
        stored = json.loads((self.data / "budget_state.json").read_text(encoding="utf-8"))
        self.assertTrue(stored["antigravity"]["ok"])  # the finished sibling was saved while codex hung

    async def test_failed_reader_stays_unknown(self):
        self.write_stale()
        boom = lambda: {"ok": False, "error": "no login"}
        with patch.object(server, "_budget_readers", return_value={"codex": boom}):
            plan = await self.plan()
        self.assertTrue(plan["ok"], plan)
        dep = server._budget_report()["departments"]["codex"]
        self.assertEqual(dep["level"], "unknown")
        stored = json.loads((self.data / "budget_state.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["codex"]["error"], "no login")

    async def test_run_dispatch_refreshes_before_routing(self):
        calls = []
        readers = {"codex": self.save_reader(calls)}
        with patch.object(server, "_budget_readers", return_value=readers),                 patch.object(server, "_run_codex", AsyncMock(return_value={"ok": True, "output": "x"})):
            plan = await self.plan()
            self.assertEqual(len(calls), 1)  # missing snapshot was read by plan_dispatch
            self.write_stale()
            started = json.loads(await server.run_dispatch(plan["plan_id"]))
            self.assertEqual(len(calls), 2)  # stale again, read again
            await server.check_agent_job(started["jobs"][0]["job_id"], wait_seconds=5)

    async def test_bridge_status_notes_stale_and_schedules_one_refresh(self):
        self.write_stale()
        calls = []
        readers = {"codex": self.save_reader(calls)}
        with patch.object(server, "_budget_readers", return_value=readers),                 patch.object(server, "_STALE_TASK", None):
            started = time.monotonic()
            first = json.loads(await server.bridge_status())
            second = json.loads(await server.bridge_status())
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(first["budget"]["levels"]["codex"], "unknown")
            self.assertIn("refreshing in the background", first["budget"]["note"])
            self.assertIn(second["budget"]["levels"]["codex"], {"unknown", "save", "normal", "spend"})
            await asyncio.gather(*list(server._BUDGET_TASKS))
        self.assertEqual(len(calls), 1)

    async def test_bridge_status_without_stale_has_no_note(self):
        with patch.object(server, "_budget_readers", return_value={}):
            self.assertNotIn("note", json.loads(await server.bridge_status())["budget"])

    async def test_bridge_status_fresh_data_has_no_note_and_no_refresh(self):
        now = time.time()
        entry = {"ok": True, "buckets": self.agy_payload(), "read_at": now, "checked_at": now}
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "budget_state.json").write_text(json.dumps({"antigravity": entry}), encoding="utf-8")
        calls = []
        with patch.object(server, "_budget_readers", return_value={"antigravity": lambda: calls.append(1)}), \
                patch.object(server, "_STALE_TASK", None):
            status = json.loads(await server.bridge_status())
            await asyncio.gather(*list(server._BUDGET_TASKS))
        self.assertNotIn("note", status["budget"])
        self.assertNotEqual(status["budget"]["levels"]["antigravity"], "unknown")
        self.assertEqual(calls, [])

    def set_checked(self, age):
        path = self.data / "budget_state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        state["codex"]["checked_at"] = time.time() - age
        path.write_text(json.dumps(state), encoding="utf-8")

    async def test_failed_read_backs_off_ten_minutes(self):
        self.write_stale()
        calls = []

        def failing():
            calls.append(1)
            return {"ok": False, "error": "no login"}
        with patch.object(server, "_budget_readers", return_value={"codex": failing}), \
                patch.object(server, "_STALE_TASK", None):
            await self.plan()
            self.assertEqual(len(calls), 1)
            self.set_checked(300)  # past the 120 s cache, inside the 10 min back-off
            await self.plan()
            status = json.loads(await server.bridge_status())
            await asyncio.gather(*list(server._BUDGET_TASKS))
            self.assertEqual(len(calls), 1)
            self.assertNotIn("note", status["budget"])  # nothing is being refreshed
            self.set_checked(700)
            await self.plan()
            self.assertEqual(len(calls), 2)

    async def test_run_dispatch_routes_on_the_refreshed_level(self):
        def reader(week_used):
            def read():
                now = time.time()
                return {"ok": True, "read_at": now, "buckets": server.budget.parse_codex({"rateLimits": {
                    "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": now + 3 * 3600},
                    "secondary": {"usedPercent": week_used, "windowDurationMins": 10080,
                                  "resetsAt": now + 5 * 86400}}, "ordinaryUsageAllowed": True})}
            return read
        worker = AsyncMock(return_value={"ok": True, "output": "x"})
        with patch.object(server, "_run_codex", worker):
            with patch.object(server, "_budget_readers", return_value={"codex": reader(20)}):
                plan = await self.plan()
            self.assertTrue(plan["ok"], plan)
            self.write_stale()
            with patch.object(server, "_budget_readers", return_value={"codex": reader(99)}):
                result = json.loads(await server.run_dispatch(plan["plan_id"]))
        self.assertEqual(server._budget_report()["departments"]["codex"]["level"], "blocked")
        self.assertFalse(result.get("jobs"), result)
        worker.assert_not_awaited()


class WorkerNoteDateTests(unittest.TestCase):
    def note_lines(self, *notes):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "notes.md"
            with patch.object(server, "_notes_path", return_value=path), \
                    patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(Path(td) / "data")}):
                for note in notes:
                    asyncio.run(server.add_worker_note("codex", note))
            return path.read_text(encoding="utf-8").splitlines()

    def test_leading_date_is_not_doubled(self):
        lines = self.note_lines("2026-12-08 already dated", "  2026-12-09 padded  ")
        self.assertEqual(lines[1:3], ["- 2026-12-09 padded", "- 2026-12-08 already dated"])

    def test_other_dates_and_plain_notes_get_today(self):
        today = datetime.now().date().isoformat()
        lines = self.note_lines("2026-12-08x glued", "plain", "2026-12-08", "2026-12-08\nline two")
        self.assertEqual(lines[1:5], [f"- {today} 2026-12-08 line two", f"- {today} 2026-12-08",
                                      f"- {today} plain", f"- {today} 2026-12-08x glued"])

    def test_no_guard_file_lands_in_the_repo(self):
        before = {p.name for p in server.PROJECT_DIR.glob(".notes*")}
        self.note_lines("anything")
        self.assertEqual({p.name for p in server.PROJECT_DIR.glob(".notes*")}, before)


class ReaderRegistrationTests(unittest.TestCase):
    def readers(self, same):
        original = next(p.temp_original for p in _TEST_PATCHES if getattr(p, "attribute", "") == "_budget_readers")
        with patch.object(server, "_resolve_agy", return_value=None), \
                patch.object(server, "_resolve_codex_cmd", return_value=None), \
                patch.object(server, "_resolve_claude", return_value="claude"), \
                patch.object(server, "_claude_profile_dir", return_value="somewhere"), \
                patch.object(server, "_same_claude_account", return_value=same):
            return original()

    def test_claude_reader_skipped_for_the_orchestrators_account(self):
        self.assertIn("claude", self.readers(False))
        self.assertNotIn("claude", self.readers(True))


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

    def test_bridge_budget_own_usage_accepts_get_usage_object(self):
        later = datetime.fromtimestamp(time.time() + 86400, server.timezone.utc).isoformat()
        windows = [{"label": "Weekly · all models", "percentUsed": 20, "resetsAt": later}]
        with patch.object(server, "_budget_readers", return_value={}):
            for form in ({"plan": {"windows": windows}, "context": {"used": 1}}, {"windows": windows}):
                report = json.loads(asyncio.run(server.bridge_budget(own_usage=json.dumps(form))))
                self.assertIn("max", report["departments"], form)
            bad = json.loads(asyncio.run(server.bridge_budget(own_usage='{"plan": {"windows": 5}}')))
            self.assertEqual(bad["error"], "INVALID_ARGUMENT")

    def test_bridge_status_budget_block(self):
        self.write_state(codex=self.codex_buckets(), antigravity=self.agy_buckets())
        status = json.loads(asyncio.run(server.bridge_status()))
        self.assertNotIn("antigravity_quota", status)
        levels = status["budget"]["levels"]
        self.assertEqual(levels["claude"], "unknown")
        self.assertIn(levels["codex"], {"normal", "spend", "save"})
        self.assertEqual(set(status["budget"]["antigravity"]["groups"]), {"gemini", "argon", "third_party"})
        self.assertIn("single", status["budget"]["antigravity"]["pick"])
        self.assertEqual(status["version"], server.BRIDGE_VERSION)
        self.assertIn("save: lean lightly, short tasks and reviews still fine", status["budget"]["meaning"])
        self.assertIn("blocked: routing skips it", status["budget"]["meaning"])
        verbose = json.loads(asyncio.run(server.bridge_status(verbose=True)))
        self.assertEqual(verbose["budget"]["meaning"], status["budget"]["meaning"])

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

    def test_expired_blocked_bucket_forces_a_real_reread(self):
        self.write_state(codex=self.codex_buckets(used5h=100, allowed=False, hours5=-1))
        reads = []

        def reader():
            reads.append(1)
            return {"ok": True, "buckets": self.codex_buckets(), "read_at": time.time()}

        async def scenario():
            self.assertNotIn("error", server._prepare("codex", "hi", {}))
            await asyncio.gather(*list(server._BUDGET_TASKS))
        server._STALE_TASK = None
        with patch.object(server, "_budget_readers", return_value={"codex": reader}):
            asyncio.run(scenario())
        self.assertEqual(len(reads), 1)  # checked_at is fresh, yet the read happens

    def test_blocked_sibling_bucket_still_refuses_after_other_expired(self):
        buckets = self.codex_buckets(used5h=100, allowed=False, hours5=-1, used_week=100)
        self.write_state(codex=buckets)
        with patch.object(server, "_schedule_stale_refresh"):
            refused = server._prepare("codex", "hi", {})
        self.assertEqual(refused["error"], "COOLDOWN")

    def test_blocked_level_past_its_reset_is_stale_not_a_refusal(self):
        self.write_state(codex=self.codex_buckets(used5h=100, allowed=False, hours5=-1))
        with patch.object(server, "_schedule_stale_refresh") as schedule:
            prepared = server._prepare("codex", "hi", {})
        self.assertNotIn("error", prepared)
        schedule.assert_called_once_with(["codex"], force=True)
        self.assertNotEqual(server._budget_report()["departments"]["codex"]["level"], "blocked")

    def test_antigravity_blocked_group_past_its_reset_is_not_a_refusal(self):
        past = datetime.fromtimestamp(time.time() - 60, server.timezone.utc).isoformat()
        groups = [{"name": n, "buckets": [{"id": n, "window": "weekly", "remaining_fraction": 0.0,
                                           "reset_time": past}]}
                  for n in ("Gemini Models", "Gemini 4 Argon", "Claude and GPT models")]
        self.write_state(antigravity=self.budget.parse_antigravity({"command": {"data": {"groups": groups}}}))
        with patch.object(server, "_schedule_stale_refresh") as schedule:
            refused = self.prepare_agy()
        self.assertNotEqual(refused.get("error"), "COOLDOWN")
        schedule.assert_called_once_with(["antigravity"], force=True)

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

    def test_workspace_inside_data_folder_keeps_its_own_changes(self):
        # Dispatch worktrees live under data/worktrees. Their files are the worker's changes, not bookkeeping.
        for use_git in (False, True):
            workspace = self.data / "worktrees" / f"w{use_git}" / "task" / "t1"
            workspace.mkdir(parents=True)
            if use_git:
                server.subprocess.run(["git", "-C", str(workspace), "init"], capture_output=True,
                                      creationflags=server.subprocess_create_no_window(), timeout=10)
            before = server._snapshot_tree_sync(str(workspace))
            self.assertEqual(before["method"], "git" if use_git else "scan")
            (workspace / "sub").mkdir()
            (workspace / "sub" / "notes.txt").write_text("x", encoding="utf-8")
            after = server._snapshot_tree_sync(str(workspace))
            diff = server._diff_snapshots(before, after)
            self.assertEqual(diff["files"], ["sub/notes.txt"], f"use_git={use_git}")
            self.assertEqual(diff["count"], 1)


def agy_stream(*events):
    return "\n".join(json.dumps(event) for event in events)


def agy_init(conversation="c1"):
    return {"event": "init", "conversation_id": conversation, "init": {"model": "m"}}


def agy_result(response="", conversation="c1", denied=(), usage=None):
    return {"event": "result", "result": {
        "conversation_id": conversation, "status": "SUCCESS", "response": response, "num_turns": 1,
        "usage": usage or {"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 1},
        "denied_actions": [{"action": action, "display_name": action} for action in denied]}}


def agy_tool_error(message, index=2):
    return {"event": "step_update", "step_update": {
        "conversation_id": "c1", "step_index": index, "state": "ERROR", "step_type": "tool", "tool_name": "read_file",
        "tool_info": {"name": "read_file", "error": {"type": "TOOL_ERROR", "message": message}}}}


def agy_text(index, delta):
    return {"event": "step_update", "step_update": {"step_index": index, "state": "ACTIVE",
                                                    "step_type": "agent_response", "text_delta": delta}}


# The two denial texts agy 1.5.24 writes: a call that needs approval (the turn ends) and a call a deny rule stops.
AGY_REFUSAL = ('permission check failed for read_file "C:/x/docs/HANDOFF.md": user denied permission for '
               'read_file(C:/x/docs/HANDOFF.md)\nDo not attempt to circumvent this denial by rephrasing the command')
AGY_RULE_DENIAL = ('permission check failed for unsandboxed "Get-ChildItem": Permission denied for '
                   'unsandboxed(Get-ChildItem). Matches user-configured deny rule.')


def agy_cut_short(conversation="c1"):
    return {"ok": True, "returncode": 0, "stderr": 'jetski: no output produced - a tool required the "read_file" permission',
            "stdout": agy_stream(agy_init(conversation), agy_tool_error(AGY_REFUSAL),
                                 agy_result(conversation=conversation, denied=["read_file"]))}


def agy_answer(text, conversation="c1", usage=None):
    return {"ok": True, "returncode": 0, "stderr": "",
            "stdout": agy_stream(agy_init(conversation), agy_result(text, conversation, usage=usage))}


class AntigravityHeadlessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        data = patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.root / "data")})
        data.start()
        self.addCleanup(data.stop)

    def run_agy(self, responses, params=None, config=None):
        calls = []

        async def fake(cmd, cwd, stdin, timeout, **kw):
            calls.append({"cmd": cmd, "stdin": stdin, "timeout": timeout})
            return responses[min(len(calls), len(responses)) - 1]
        work = self.root / "work"
        work.mkdir(exist_ok=True)
        patches = [patch.object(server, "_resolve_agy", return_value="agy"), patch.object(server, "_run_subprocess", fake)]
        if config is not None:
            patches.append(patch.object(server, "_load_config", return_value=config))
        with patches[0], patches[1], (patches[2] if config is not None else nullcontext()):
            result = asyncio.run(server._delegate("agy", "make a plan", {"cwd": str(work), "model": "m1", **(params or {})}))
        return result, calls

    # -- reading agy's event stream
    def test_stream_reports_refusals_rule_denials_and_partial_text(self):
        cut = server._parse_agy_output(agy_cut_short())
        self.assertTrue(cut["ok"])
        self.assertEqual((cut["output"], cut["session_id"]), ("", "c1"))
        self.assertEqual(cut["_refused"], ["read_file(C:/x/docs/HANDOFF.md)"])
        self.assertTrue(any(w.startswith("REFUSED:") and "C:/x/docs/HANDOFF.md" in w for w in cut["warnings"]))
        self.assertTrue(any(w.startswith("jetski:") for w in cut["warnings"]))

        blocked = server._parse_agy_output({"ok": True, "returncode": 0, "stdout": agy_stream(
            agy_init(), agy_tool_error(AGY_RULE_DENIAL), agy_result("the answer"))})
        self.assertEqual((blocked["output"], blocked["_refused"]), ("the answer", []))
        self.assertTrue(any(w.startswith("BLOCKED:") and "unsandboxed(Get-ChildItem)" in w for w in blocked["warnings"]))

        timed_out = server._parse_agy_output({"ok": False, "returncode": 1, "error": "TIMEOUT", "stderr": "",
                                              "detail": "Process exceeded 300s timeout.", "stdout": agy_stream(
            agy_init("c9"), agy_text(1, "Reading the files."), agy_text(3, "Plan: "), agy_text(3, "step one"))})
        self.assertEqual((timed_out["ok"], timed_out["error"]), (False, "TIMEOUT"))
        self.assertEqual((timed_out["output"], timed_out["session_id"]), ("Plan: step one", "c9"))
        self.assertTrue(any(w.startswith("PARTIAL_OUTPUT") for w in timed_out["warnings"]))

        silent = server._parse_agy_output({"ok": True, "returncode": 0, "stderr": "", "stdout": agy_stream(agy_init())})
        self.assertEqual((silent["ok"], silent["error"]), (False, "WORKER_ERROR"))
        self.assertIn("without a result event", silent["detail"])

    # -- the fix: rules up front, one resumed turn, then a precise error
    def test_cut_short_turn_is_resumed_and_returns_the_answer(self):
        result, calls = self.run_agy([agy_cut_short(), agy_answer("PLAN", usage={"input_tokens": 5, "output_tokens": 7})])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["output"], "PLAN")
        self.assertEqual(len(calls), 2)
        first, second = calls
        self.assertNotIn("--conversation", first["cmd"])
        self.assertEqual(second["cmd"][second["cmd"].index("--conversation") + 1], "c1")
        self.assertIn("read_file(C:/x/docs/HANDOFF.md)", second["stdin"])
        self.assertIn("Do not retry them", second["stdin"])
        self.assertEqual(result["meta"]["resumed"], 1)
        self.assertEqual((result["usage"]["input"], result["usage"]["output"]), (15, 9))
        self.assertTrue(any(w.startswith("REFUSED:") for w in result["warnings"]))
        self.assertFalse([key for key in result if key.startswith("_")])
        self.assertLessEqual(second["timeout"], first["timeout"])

    # -- fix22: agy exits mid-turn without a result event: resume the conversation once
    def agy_stopped(self, conversation="c1"):
        return {"ok": True, "returncode": 0, "stderr": "", "stdout": agy_stream(
            agy_init(conversation), agy_text(4, "Checking prices..."))}

    def test_run_stopped_without_result_event_is_resumed_once(self):
        result, calls = self.run_agy([self.agy_stopped(), agy_answer("| claim | verdict |")])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["output"], "| claim | verdict |")
        self.assertEqual(len(calls), 2)
        second = calls[1]
        self.assertEqual(second["cmd"][second["cmd"].index("--conversation") + 1], "c1")
        self.assertEqual(second["stdin"], server.AGY_STOP_RESUME_NOTE)
        self.assertIn("final answer in the requested format", second["stdin"])
        self.assertIn(server.AGY_STOP_WARNING, result["warnings"])
        self.assertEqual(server.AGY_STOP_WARNING, "RESUMED: agy stopped without a result event; resumed once")
        self.assertFalse(any(w.startswith("PARTIAL_OUTPUT") for w in result["warnings"]))
        self.assertFalse([key for key in result if key.startswith("_")])

    def test_run_that_stops_again_after_resume_fails_and_says_so(self):
        result, calls = self.run_agy([self.agy_stopped(), self.agy_stopped()])
        self.assertEqual(len(calls), 2)
        self.assertEqual((result["ok"], result["error"]), (False, "WORKER_ERROR"))
        self.assertIn("resumed conversation c1 once", result["detail"])
        self.assertIn(server.AGY_STOP_WARNING, result["warnings"])

    def test_timeout_or_missing_conversation_is_not_resumed(self):
        timed_out = {"ok": False, "returncode": 1, "error": "TIMEOUT", "stderr": "",
                     "detail": "Process exceeded 300s timeout.", "stdout": agy_stream(agy_init("c9"))}
        result, calls = self.run_agy([timed_out, agy_answer("late")])
        self.assertEqual((len(calls), result["error"]), (1, "TIMEOUT"))
        no_id = {"ok": True, "returncode": 0, "stderr": "", "stdout": agy_stream(agy_text(1, "x"))}
        result, calls = self.run_agy([no_id, agy_answer("late")])
        self.assertEqual((len(calls), result["error"]), (1, "WORKER_ERROR"))
        quota = {"ok": False, "returncode": 1, "stderr": "RESOURCE_EXHAUSTED: individual quota",
                 "stdout": agy_stream(agy_init())}
        result, calls = self.run_agy([quota, agy_answer("late")])
        self.assertEqual((len(calls), result["error"]), (1, "QUOTA_EXHAUSTED"))

    def test_skipped_resume_says_why(self):
        result, calls = self.run_agy([self.agy_stopped(), agy_answer("late")], params={"timeout_seconds": 20})
        self.assertEqual((len(calls), result["error"]), (1, "WORKER_ERROR"))
        self.assertTrue(any(w.startswith("RESUME_SKIPPED:") and "s of the job's time were left" in w
                            for w in result["warnings"]), result["warnings"])
        result, _ = self.run_agy([self.agy_stopped(), agy_answer("done")])
        self.assertFalse(any(w.startswith("RESUME_SKIPPED") for w in result["warnings"]))
        # Last: a quota error puts the model on cooldown.
        quota = {"ok": False, "returncode": 1, "stderr": "RESOURCE_EXHAUSTED: individual quota",
                 "stdout": agy_stream(agy_init())}
        result, calls = self.run_agy([quota, agy_answer("late")])
        self.assertEqual(len(calls), 1)
        self.assertIn("RESUME_SKIPPED: agy stopped without a result event; not resumed because of QUOTA_EXHAUSTED",
                      result["warnings"])

    def test_resumed_run_with_no_output_fails_as_worker_error(self):
        silent = {"ok": True, "returncode": 0, "stderr": "", "stdout": ""}
        result, calls = self.run_agy([self.agy_stopped(), silent])
        self.assertEqual(len(calls), 2)
        self.assertEqual((result["ok"], result["error"]), (False, "WORKER_ERROR"))
        self.assertIn("ended the resumed turn with no answer", result["detail"])
        self.assertIn("resumed conversation c1 once", result["detail"])
        self.assertIn(server.AGY_STOP_WARNING, result["warnings"])

    def test_command_settings_and_prompt_rules(self):
        with patch.object(server, "_agy_mcp_servers", return_value=["agent-bridge", "serena", "web-fetch"]):
            _, calls = self.run_agy([agy_answer("done")])
        cmd, stdin = calls[0]["cmd"], calls[0]["stdin"]
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        rules = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]
        self.assertEqual(rules["allow"], [f"read_file({root})" for root in server._drive_roots()]
                         + ["mcp(web-fetch/*)"])
        for rule in ("command(*)", "mcp(serena/*)", "mcp(agent-bridge/*)", "mcp(local-llm/*)", "read_file(.env)"):
            self.assertIn(rule, rules["deny"])
        self.assertNotIn("mcp(web-fetch/*)", rules["deny"])
        self.assertNotIn("mcp(*)", rules["deny"])
        with patch.object(server, "_load_config", return_value={"antigravity_web_fetch_server": ""}):
            self.assertIn("mcp(*)", server._agy_settings()["permissions"]["deny"])
        self.assertIn("web-fetch/fetch_url", server.AGY_RUN_RULES["plan"])
        self.assertTrue(stdin.startswith(server.DELEGATION_GUARD_HEADER))
        self.assertIn(server.AGY_RUN_RULES["plan"], stdin)
        self.assertIn(server.AGY_RUN_RULES["accept-edits"],
                      server._worker_prompt("antigravity", "x", False, mode="accept-edits"))
        self.assertEqual(server._worker_prompt("codex", "x", False, mode="plan"), server.DELEGATION_GUARD_HEADER + "\n\nx")

    def test_delegation_header_text(self):
        header = server.DELEGATION_GUARD_HEADER
        self.assertNotIn("local-llm", header)
        self.assertIn("do NOT re-delegate via agent-bridge.", header)
        self.assertIn("Run every shell command in the foreground; never start background commands, "
                      "because the job ends with your last message.", header)

    def test_refusal_that_persists_is_a_precise_error(self):
        result, calls = self.run_agy([agy_cut_short(), agy_cut_short()])
        self.assertEqual(len(calls), 2)
        self.assertEqual((result["ok"], result["error"]), (False, "PERMISSION_DENIED"))
        self.assertIn("read_file(C:/x/docs/HANDOFF.md)", result["detail"])
        self.assertIn("headless", result["detail"])
        self.assertIn("1 resumed turn", result["detail"])
        once, calls = self.run_agy([agy_cut_short()], config={"antigravity_resume_on_refusal": 0})
        self.assertEqual(len(calls), 1)
        self.assertEqual(once["error"], "PERMISSION_DENIED")
        self.assertNotIn("resumed", once.get("meta", {}))

    def test_empty_answer_without_refusal_names_the_cause(self):
        result, calls = self.run_agy([agy_answer("")])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["error"], "EMPTY_OUTPUT")
        self.assertIn("final message was empty", result["detail"])

    def test_private_paths_are_denied(self):
        home = self.root / "home"
        for name in (".claude", ".claude-pro", ".codex", ".gemini"):
            (home / name).mkdir(parents=True)
        (home / ".claude.json").write_text("{}", encoding="utf-8")
        with patch.object(server.Path, "home", return_value=home), patch.dict(os.environ, {"APPDATA": str(home)}), \
             patch.object(server, "_agy_private_paths", _REAL_AGY_PRIVATE_PATHS):
            private = server._agy_private_paths()
            deny = server._agy_settings()["permissions"]["deny"]
        expected = {(home / name).as_posix() for name in (".claude", ".claude-pro", ".claude.json", ".codex", ".gemini")}
        self.assertEqual(set(private), expected)
        for path in expected:
            if not path.endswith(".gemini"):  # its entries are denied instead; see the brain test
                self.assertIn(f"read_file({path})", deny)
            self.assertIn(f"write_file({path})", deny)
        self.assertFalse([rule for rule in deny if ".ssh" in rule])

    def test_gemini_brain_is_readable_but_not_writable(self):
        home = self.root / "home"
        gemini = home / ".gemini"
        (gemini / "antigravity-cli" / "brain").mkdir(parents=True)
        (gemini / "antigravity-cli" / "other").mkdir()
        (gemini / "oauth_creds.json").write_text("{}", encoding="utf-8")
        (gemini / "settings.json").write_text("{}", encoding="utf-8")
        with patch.object(server.Path, "home", return_value=home), patch.dict(os.environ, {"APPDATA": ""}),              patch.object(server, "_agy_private_paths", _REAL_AGY_PRIVATE_PATHS):
            deny = server._agy_settings()["permissions"]["deny"]
            with patch.object(server.Path, "iterdir", side_effect=OSError("no")):
                broken = server._agy_settings()["permissions"]["deny"]
        base = gemini.as_posix()
        for name in ("oauth_creds.json", "settings.json", "antigravity-cli/other"):
            self.assertIn(f"read_file({base}/{name})", deny)
        self.assertNotIn(f"read_file({base})", deny)
        self.assertNotIn(f"read_file({base}/antigravity-cli)", deny)
        self.assertFalse([rule for rule in deny if rule.startswith("read_file(") and "brain" in rule])
        self.assertIn(f"write_file({base})", deny)
        self.assertIn(f"read_file({base})", broken)
        self.assertIn(f"write_file({base})", broken)

    # -- .serena
    def make_repo(self, name):
        repo = self.root / name
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()
        return repo

    def test_serena_folder_made_during_a_run_is_removed(self):
        repo = self.make_repo("repo")

        async def fake(cmd, cwd, stdin, timeout, **kw):
            (repo / ".serena" / "cache").mkdir(parents=True, exist_ok=True)
            (repo / ".serena" / "project.yml").write_text("project", encoding="utf-8")
            return agy_answer("done")
        with patch.object(server, "_resolve_agy", return_value="agy"), patch.object(server, "_run_subprocess", fake):
            result = asyncio.run(server._delegate("agy", "x", {"cwd": str(repo / "sub"), "model": "m"}))
            self.assertTrue(result["ok"], result)
            self.assertFalse((repo / ".serena").exists())
            self.assertNotIn("UNEXPECTED_FILE_CHANGES: a read-only run changed files", result.get("warnings", []))
            (repo / ".serena").mkdir()
            (repo / ".serena" / "mine.txt").write_text("keep", encoding="utf-8")
            asyncio.run(server._delegate("agy", "x", {"cwd": str(repo / "sub"), "model": "m"}))
        self.assertTrue((repo / ".serena" / "mine.txt").exists())  # it was there before: the user's own

    def test_serena_waits_for_the_last_overlapping_run(self):
        repo = self.make_repo("overlap")
        first = server._serena_claim(str(repo / "sub"), "a")
        second = server._serena_claim(str(repo), "b")
        (first["folder"] / "crashed.holder").write_text("0", encoding="utf-8")  # its process is gone
        (repo / ".serena").mkdir()
        self.assertIsNone(asyncio.run(server._serena_release(first)))
        self.assertTrue((repo / ".serena").exists())
        self.assertIsNone(asyncio.run(server._serena_release(second)))
        self.assertFalse((repo / ".serena").exists())
        self.assertIsNone(server._serena_claim(str(self.root / "data"), "c"))  # no repository: nothing to watch
        for use_git in (False, True):
            plain = self.root / f"plain{use_git}"
            plain.mkdir()
            if use_git:
                server.subprocess.run(["git", "-C", str(plain), "init"], capture_output=True,
                                      creationflags=server.subprocess_create_no_window(), timeout=10)
            before = server._snapshot_tree_sync(str(plain))
            (plain / ".serena" / "cache").mkdir(parents=True)
            (plain / ".serena" / "cache" / "x.pkl").write_text("x", encoding="utf-8")
            self.assertEqual(server._diff_snapshots(before, server._snapshot_tree_sync(str(plain)))["count"], 0)

    # -- models agy accepts
    def test_model_list_is_parsed_cached_and_kept_on_failure(self):
        text = ("Fetching available models...\ngemini-4-neon-high\tGemini 4 Neon (High)\n"
                "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n")
        ids, labels = server._parse_agy_models(text)
        self.assertEqual(ids, ["gemini-4-neon-high", "gemini-4-hydrogen-high"])
        self.assertEqual(labels["gemini 4 neon (high)"], "gemini-4-neon-high")
        fresh = {"at": 0.0, "failed_at": 0.0, "ids": None, "labels": {}}
        with patch.dict(server._AGY_MODELS, fresh), patch.object(server, "_resolve_agy", return_value=sys.executable), \
             patch.object(server.subprocess, "run", return_value=Mock(returncode=0, stdout=text)) as run:
            self.assertEqual(_REAL_AGY_MODELS(), ids)
            self.assertEqual(_REAL_AGY_MODELS(), ids)
            self.assertEqual(run.call_count, 1)  # memory
            server._AGY_MODELS["at"] = 0.0
            self.assertEqual(_REAL_AGY_MODELS(), ids)
            self.assertEqual(run.call_count, 1)  # data/agy_models.json
            self.assertEqual(run.call_args.args[0][1:], ["models"])
            run.return_value = Mock(returncode=1, stdout="")
            self.assertEqual(_REAL_AGY_MODELS(refresh=True), ids)  # a failed read keeps the last list
            self.assertEqual(run.call_count, 2)
        with patch.dict(server._AGY_MODELS, fresh), patch.object(server, "_resolve_agy", return_value=sys.executable), \
             patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": str(self.root / "other")}), \
             patch.object(server.subprocess, "run", side_effect=OSError("gone")) as run:
            self.assertIsNone(_REAL_AGY_MODELS())
            self.assertIsNone(_REAL_AGY_MODELS())
            self.assertEqual(run.call_count, 1)  # no retry for five minutes

    def test_unavailable_models_are_never_picked(self):
        offered = ["gemini-4-neon-high", "gemini-4-hydrogen-high", "gemini-pro-orchestrator-argon"]
        cfg = {"antigravity_tiers": {"top": "gemini-4-argon-high", "strong": "gemini-4-neon-high",
                                     "standard": "gemini-4-hydrogen-high"},
               "antigravity_team_model": "gemini-4-argon-high",
               "antigravity_models": ["gemini-4-argon-high", "gemini-4-hydrogen-high"]}
        labels = {"gemini 4 neon (high)": "gemini-4-neon-high"}
        with patch.object(server, "_load_config", return_value=cfg), patch.object(server, "_agy_models", return_value=offered), \
             patch.object(server, "_resolve_agy", return_value="agy"), \
             patch.dict(server._AGY_MODELS, {"ids": offered, "labels": labels}):
            team = server._prepare("antigravity", "hi", {"team": True})
            self.assertEqual((team["model"], team["team_worker"]), ("gemini-4-neon-high", "gemini-4-hydrogen-high"))
            self.assertEqual(server._prepare("antigravity", "hi", {})["selected_model"], "gemini-4-hydrogen-high")
            for name in ("Gemini 4 Neon (High)", "GEMINI-4-NEON-HIGH"):
                self.assertEqual(server._prepare("antigravity", "hi", {"model": name})["selected_model"],
                                 "gemini-4-neon-high")
            refused = asyncio.run(server._delegate("agy", "hi", {"model": "gemini-4-argon-high"}))
            self.assertEqual(refused["error"], "INVALID_MODEL")
            self.assertEqual(refused["allowed"], offered)
            self.assertIn("INVALID_MODEL", server.REFUSAL_ERRORS)
            pick = server._budget_report(agy_models=offered)["departments"]["antigravity"]["pick"]
            self.assertNotIn("gemini-4-argon-high", pick.values())
            self.assertEqual(server._team_models("antigravity", cfg, offered),
                             {"head": "gemini-4-neon-high", "worker": "gemini-4-hydrogen-high"})
            self.assertEqual(server._team_models("antigravity", cfg)["head"], "gemini-4-argon-high")  # list unknown
            status = json.loads(asyncio.run(server.bridge_status()))
            self.assertEqual(status["team"]["antigravity"]["head"], "gemini-4-neon-high")
            budget_pick = json.loads(asyncio.run(server.bridge_budget()))["departments"]["antigravity"]["pick"]
            self.assertTrue(set(budget_pick.values()) <= set(offered), budget_pick)

    def test_unknown_explicit_model_refreshes_the_list_once(self):
        calls = []

        def fake_models(refresh=False):
            calls.append(refresh)
            return ["a"]
        with patch.object(server, "_agy_models", fake_models), patch.dict(server._AGY_MODELS, {"ids": ["a"], "labels": {}}):
            for agent, model, expected in (("agy", "b", [False, True]), ("antigravity", "a", [False]),
                                           ("codex", "b", [])):
                calls.clear()
                asyncio.run(server._load_agy_models(agent, {"model": model}))
                self.assertEqual(calls, expected, (agent, model))


class Fix20Tests(unittest.TestCase):
    def codex_cmd(self, cwd, sandbox, git_result):
        captured = []

        async def fake(cmd, *a, **kw):
            captured.append(cmd)
            return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}
        with patch.object(server, "_resolve_codex_cmd", return_value=["codex"]), \
                patch.object(server, "_run_subprocess", fake), patch.object(server, "_codex_mcp_names", return_value=[]), \
                patch.object(server.subprocess, "run", **git_result):
            asyncio.run(server._run_codex("hi", cwd, sandbox=sandbox))
        return captured[-1]

    def test_codex_worktree_gets_add_dir_for_common_git_dir(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as main:
            common = str(Path(main) / ".git")
            done = types.SimpleNamespace(returncode=0, stdout=f"{common}/worktrees/w\n{common}\n", stderr="")
            cmd = self.codex_cmd(td, "workspace-write", {"return_value": done})
            self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(Path(common).resolve()))
            self.assertGreater(cmd.index("--add-dir"), cmd.index("exec"))
            self.assertLess(cmd.index("--add-dir"), len(cmd) - 1)
            self.assertNotIn("--add-dir", self.codex_cmd(td, "read-only", {"return_value": done}))

    def test_codex_normal_repo_non_git_and_git_error_get_no_add_dir(self):
        with tempfile.TemporaryDirectory() as td:
            dot_git = str(Path(td) / ".git")
            inside = types.SimpleNamespace(returncode=0, stderr="", stdout=f"{dot_git}\n{dot_git}\n")
            self.assertNotIn("--add-dir", self.codex_cmd(td, "workspace-write", {"return_value": inside}))
            nongit = types.SimpleNamespace(returncode=128, stdout="", stderr="not a git repository")
            self.assertNotIn("--add-dir", self.codex_cmd(td, "workspace-write", {"return_value": nongit}))
            self.assertNotIn("--add-dir", self.codex_cmd(td, "workspace-write", {"side_effect": OSError("no git")}))

    def test_codex_subfolder_of_normal_repo_gets_no_add_dir(self):
        with tempfile.TemporaryDirectory() as repo:
            sub = Path(repo) / "src"
            sub.mkdir()
            git = str(Path(repo) / ".git")
            done = types.SimpleNamespace(returncode=0, stdout=f"{git}\n{git}\n", stderr="")
            self.assertNotIn("--add-dir", self.codex_cmd(str(sub), "workspace-write", {"return_value": done}))

    def test_git_output_is_decoded_as_utf8_with_replace(self):
        done = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(server.subprocess, "run", return_value=done) as run:
            server._git_common_dir_outside(".")
        self.assertEqual(run.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(run.call_args.kwargs.get("errors"), "replace")

    def outcome(self, **kw):
        return json.loads(asyncio.run(server.record_outcome("job-x", **kw)))

    def test_record_outcome_note_alone_is_valid_and_empty_is_refused_with_detail(self):
        with patch.object(server, "_append_log") as log:
            self.assertTrue(self.outcome(note="cancelled: wrong approach")["ok"])
            self.assertEqual(log.call_args.args[0]["note"], "cancelled: wrong approach")
            self.assertEqual(log.call_args.args[0]["verdict"], "")
            refused = self.outcome(note="  ")
        self.assertEqual(refused["error"], "OUTCOME_REQUIRED")
        for word in ("verdict", "note", "checks_passed", "orchestrator_changed_files", "infra_error"):
            self.assertIn(word, refused["detail"])

    def test_stats_cope_with_note_without_verdict(self):
        now = server._utc_now()
        entries = [{"t": now, "type": "delegation", "id": "j1", "agent": "codex", "ok": True, "duration_seconds": 1},
                   {"t": now, "type": "outcome", "id": "j1", "verdict": "", "note": "why cancelled"},
                   {"t": now, "type": "outcome", "id": "j1", "verdict": "accepted", "note": ""}]
        with patch.object(server, "_read_logs", return_value=entries),                 patch.object(server.jobstore, "list_jobs", return_value=[]):
            stats = server._stats(14)
            self.assertEqual(stats["totals"]["runs"], 1)
            self.assertEqual(stats["agents"]["codex"]["outcomes"], {"accepted": 1, "fixed": 0, "rejected": 0})
            self.assertEqual(server._failed_checks_warnings(), [])

    QUOTA_TEXT = "You've hit your 5-hour limit · resets 8am (Europe/Istanbul)"

    def test_reset_time_understands_claude_clock_times(self):
        from datetime import timezone, timedelta
        tz = timezone(timedelta(hours=3))  # no tz database on this machine: stand in for Europe/Istanbul

        def zone(name):
            if name != "Europe/Istanbul":
                raise KeyError(name)
            return tz
        patcher = patch.object(server, "ZoneInfo", zone)
        patcher.start()
        self.addCleanup(patcher.stop)
        now = datetime(2026, 12, 8, 7, 36, tzinfo=tz).timestamp()
        self.assertEqual(server._reset_time(self.QUOTA_TEXT, now), datetime(2026, 12, 8, 8, 0, tzinfo=tz).timestamp())
        later = datetime(2026, 12, 8, 9, 0, tzinfo=tz).timestamp()
        self.assertEqual(server._reset_time(self.QUOTA_TEXT, later), datetime(2026, 12, 9, 8, 0, tzinfo=tz).timestamp())
        self.assertEqual(server._reset_time("resets 8:30pm (Europe/Istanbul)", now),
                         datetime(2026, 12, 8, 20, 30, tzinfo=tz).timestamp())
        local = datetime(2026, 12, 8, 7, 0).timestamp()
        for text in ("resets 8am", "resets 8am (Nowhere/Land)"):
            self.assertEqual(server._reset_time(text, local), datetime(2026, 12, 8, 8, 0).timestamp())

    def test_reset_time_with_real_zone_and_utc(self):
        try:
            import tzdata  # noqa: F401
        except ImportError:
            self.skipTest("tzdata not installed")
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Istanbul")
        now = datetime(2026, 12, 8, 7, 36, tzinfo=tz).timestamp()
        self.assertEqual(server._reset_time(self.QUOTA_TEXT, now), datetime(2026, 12, 8, 8, 0, tzinfo=tz).timestamp())
        utc = ZoneInfo("UTC")
        now = datetime(2026, 12, 8, 7, 36, tzinfo=utc).timestamp()
        self.assertEqual(server._reset_time("resets 8am (UTC)", now), datetime(2026, 12, 8, 8, 0, tzinfo=utc).timestamp())

    def test_claude_quota_result_keeps_message_as_detail_and_sets_cooldown(self):
        events = [
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": None,
             "result": self.QUOTA_TEXT, "session_id": "s1", "total_cost_usd": 0,
             "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 3, "outputTokens": 5,
                                                  "cacheReadInputTokens": 64281, "cacheCreationInputTokens": 0}}}]
        out = server._parse_claude_output({"ok": True, "returncode": 1, "stderr": "",
                                           "stdout": "\n".join(json.dumps(e) for e in events)})
        self.assertEqual(out["error"], "QUOTA_EXHAUSTED")
        self.assertEqual(out["detail"], self.QUOTA_TEXT)
        self.assertIn("resets 8am", out["_cooldown_text"])
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"AGENT_BRIDGE_DATA_DIR": td}):
            before = time.time()
            server._update_cooldown({"agent": "claude", "model": ""}, out)
            until = next(iter(server._load_cooldowns().values()))["until"]
        self.assertAlmostEqual(until, server._reset_time(self.QUOTA_TEXT, before), delta=1)


if __name__ == "__main__":
    unittest.main()
