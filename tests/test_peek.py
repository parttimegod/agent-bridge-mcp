import json
import tempfile
import unittest
from pathlib import Path

from peek import peek, summarize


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


def codex_item(kind, event_type="item.completed", **fields):
    return {"type": event_type, "item": {"type": kind, **fields}}


class PeekTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "Çelikışık events.jsonl"

    def write(self, text):
        data = text.encode("utf-8")
        self.path.write_bytes(data)
        return len(data)

    def write_events(self, *events):
        return self.write("\n".join(json.dumps(event, ensure_ascii=False) for event in events))

    def test_codex_events_compact(self):
        message = codex_item("agent_message", text="İlk\nmesaj")
        size = self.write_events(
            {"type": "thread.started"},
            message,
            codex_item("command_execution", "item.started", command="git status"),
            codex_item("file_change", changes=[{"path": "src/a.py", "kind": "update"}]),
            codex_item("mcp_tool_call", server="docs", tool="search"),
            codex_item("web_search", query="unittest"),
            codex_item("collab_tool_call", tool="spawn_agent"),
            codex_item("error", message="item failed"),
            {"type": "error", "message": "connection lost"},
            {"type": "turn.failed", "error": {"message": "turn failed"}},
            {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}},
            {"type": "item.completed", "item": []},
            codex_item("unknown", text="hidden"),
        )
        self.assertEqual(summarize("codex", message), "msg: İlk mesaj")
        self.assertIsNone(summarize("codex", {"type": "unknown"}))
        self.assertEqual(peek("codex", self.path), {
            "format": "codex-jsonl", "bytes": size, "events": [
                "msg: İlk mesaj", "cmd: git status", "edit: src/a.py", "tool: docs/search",
                "web: unittest", "tool: spawn_agent", "error: item failed",
                "error: connection lost", "error: turn failed",
                "usage: input_tokens=12 output_tokens=4",
            ],
        })

    def test_agy_stream_events(self):
        self.write(agy_stream(agy_init(), agy_text(1, "Checking"), agy_tool_error("Permission denied"),
                              agy_result("Done")) + '\n{"event":')
        result = peek("antigravity", self.path)
        self.assertEqual(result["format"], "agy-stream")
        self.assertEqual(result["events"], ["msg: Checking", "error: read_file: Permission denied", "result: Done"])

    def test_claude_stream_events(self):
        self.write_events(
            {"type": "system", "subtype": "init", "session_id": "s1", "model": "m"},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Checking"},
                {"type": "tool_use", "name": "Bash", "input": {"command": "git status"}},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "README.md"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "ok"},
                {"type": "tool_result", "tool_use_id": "t2", "is_error": True,
                 "content": [{"type": "text", "text": "missing file"}]},
            ]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "final text",
             "usage": {"input_tokens": 1, "output_tokens": 2}},
        )
        result = peek("claude", self.path)
        self.assertEqual(result["format"], "claude-stream")
        self.assertEqual(result["events"], [
            "msg: Checking", "cmd: git status", "tool: Read", "result: ok",
            "error: missing file", "result: final text",
        ])

    def test_claude_json_blob_says_wait(self):
        size = self.write(json.dumps({"result": "final text", "session_id": "s1"}, indent=2))
        self.assertEqual(peek("claude", self.path), {
            "format": "claude-json", "events": ["output arrives when the job ends"], "bytes": size,
        })

    def test_tail_drops_partial_first_line(self):
        final = json.dumps(codex_item("agent_message", text="son söz"), ensure_ascii=False)
        self.write("x" * 100 + "ş\r\n" + final)
        final_size = len(final.encode("utf-8"))
        for limit in (final_size, final_size + 3):
            with self.subTest(limit=limit):
                self.assertEqual(peek("codex", self.path, tail_bytes=limit), {
                    "format": "codex-jsonl", "events": ["msg: son söz"], "bytes": limit,
                })

    def test_lines_limit_and_truncation(self):
        self.write_events(codex_item("agent_message", text="old"), {"type": "unknown"},
                          codex_item("agent_message", text="new"),
                          codex_item("agent_message", text="ş" * 500 + "\nextra"))
        events = peek("codex", self.path, lines=2)["events"]
        self.assertEqual(events[0], "msg: new")
        self.assertEqual(len(events), 2)
        self.assertEqual(len(events[1]), 240)
        self.assertTrue(events[1].startswith("msg: ş"))
        self.assertEqual(peek("codex", self.path, lines=0)["events"], [])

    def test_missing_or_empty_file(self):
        empty = {"format": "empty", "events": [], "bytes": 0}
        self.assertEqual(peek("codex", self.path), empty)
        self.write("")
        self.assertEqual(peek("codex", self.path), empty)

    def test_raw_output(self):
        size = self.write('[agy] worker started\n{"broken":\nnull\nworker finished')
        self.assertEqual(peek("codex", self.path), {
            "format": "raw", "events": ["msg: [agy] worker started", "msg: worker finished"], "bytes": size,
        })

    def test_stream_with_no_summarizable_events(self):
        self.write('banner\n{"event":"init"}\n{"event":')
        self.assertEqual(peek("antigravity", self.path)["format"], "agy-stream")
        self.assertEqual(peek("antigravity", self.path)["events"], [])
