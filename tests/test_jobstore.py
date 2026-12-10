from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import jobstore


class JobStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Çelikışık jobs ")
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)

    def record(self, job_id, **changes):
        return {"job_id": job_id, "agent": "codex", "status": "running",
                "started_at": 10.0, **changes}

    def write_legacy(self, record):
        path = self.data_dir / "jobs" / f"{record['job_id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def test_create_read_update_roundtrip(self):
        record = self.record("test-1")
        brief = "Çelikışık\r\nÖzet\n"
        folder = jobstore.create_job(self.data_dir, record, brief)
        self.assertEqual(folder, self.data_dir / "jobs" / "test-1")
        self.assertEqual((folder / "brief.md").read_bytes(), brief.encode())
        self.assertEqual(jobstore.read_job(self.data_dir, "test-1"),
                         {**record, **jobstore.owner_fields()})
        self.assertEqual(jobstore.output_paths(self.data_dir, "test-1"),
                         (folder / "events.log", folder / "stderr.log"))
        changes = {"status": "done", "finished_at": 20.0}
        updated = jobstore.update_job(self.data_dir, "test-1", changes)
        self.assertEqual(updated, {**record, **jobstore.owner_fields(), **changes})
        self.assertEqual(jobstore.read_job(self.data_dir, "test-1"), updated)
        self.assertIsNone(jobstore.update_job(self.data_dir, "missing", changes))
        self.assertIsNone(jobstore.read_result(self.data_dir, "test-1"))
        result = {"ok": True, "output": "bitti ✓"}
        jobstore.write_result(self.data_dir, "test-1", result)
        self.assertEqual(jobstore.read_result(self.data_dir, "test-1"), result)

    def test_reads_legacy_flat_record(self):
        record = self.record("old", server_pid=os.getpid(), result={"ok": True})
        self.write_legacy(record)
        self.assertEqual(jobstore.read_job(self.data_dir, "old"), record)
        self.assertEqual(jobstore.read_result(self.data_dir, "old"), record["result"])
        self.assertTrue(jobstore.owner_alive(record))
        updated = jobstore.update_job(self.data_dir, "old", {"status": "done"})
        self.assertEqual(jobstore.read_job(self.data_dir, "old"), updated)
        self.assertFalse(jobstore.job_dir(self.data_dir, "old").exists())

    def test_list_jobs_prefers_directory_record_and_sorts(self):
        self.write_legacy(self.record("duplicate", started_at=30.0, status="failed"))
        self.write_legacy(self.record("latest", started_at=20.0))
        self.write_legacy(self.record("earliest", started_at=5.0))
        jobstore.create_job(self.data_dir, self.record("duplicate"), "brief")
        jobs = jobstore.list_jobs(self.data_dir)
        self.assertEqual([job["job_id"] for job in jobs],
                         ["latest", "duplicate", "earliest"])
        self.assertEqual(jobs[1]["status"], "running")

    def test_invalid_job_id_rejected(self):
        for job_id in ("", "..", "../back", "a\\b", "C:drive", "İş", "a b",
                       "id\n", "a" * 101):
            with self.subTest(job_id=job_id), self.assertRaises(ValueError):
                jobstore.job_dir(self.data_dir, job_id)
        valid = "A_-0" * 25
        self.assertEqual(jobstore.job_dir(self.data_dir, valid).name, valid)

    def test_own_process_is_alive(self):
        pid = os.getpid()
        identity = jobstore.process_identity(pid)
        self.assertIsInstance(identity, str)
        self.assertEqual(jobstore.owner_fields(),
                         {"server_pid": pid, "server_started": identity})
        self.assertTrue(jobstore.owner_alive(jobstore.owner_fields()))

    def test_dead_pid_is_lost(self):
        with subprocess.Popen([sys.executable, "-c", "pass"],
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
            child.wait(timeout=10)
            self.assertIsNone(jobstore.process_identity(child.pid))
            record = self.record("dead", server_pid=child.pid)
            self.assertEqual(jobstore.effective_status(record), "lost")
            self.assertEqual(record["status"], "running")

    def test_pid_reuse_is_not_alive(self):
        record = self.record("reused", server_pid=os.getpid(), server_started="0")
        self.assertFalse(jobstore.owner_alive(record))
        self.assertEqual(jobstore.effective_status(record), "lost")

    def test_running_counts_skip_lost_and_terminal(self):
        live = self.record("live")
        lost = self.record("lost", server_pid=os.getpid(), server_started="0")
        for record in (live, lost, self.record("done", status="done"),
                       self.record("failed", status="failed"),
                       self.record("cancelled", status="cancelled")):
            jobstore.create_job(self.data_dir, record, "brief")
        self.assertEqual(jobstore.read_job(self.data_dir, "lost")["server_started"], "0")
        self.write_legacy(self.record("legacy", agent="claude", server_pid=os.getpid()))
        self.assertEqual(jobstore.running_counts(self.data_dir), {"codex": 1, "claude": 1})

    def test_cleanup_keeps_live_running_and_recent(self):
        now = time.time()
        old = now - 8 * 86400
        live = jobstore.create_job(self.data_dir, self.record("live"), "brief")
        os.utime(live, (old, old))
        jobstore.create_job(self.data_dir, self.record("recent", status="done",
                                                     finished_at=now), "brief")
        jobstore.create_job(self.data_dir, self.record("expired", status="done",
                                                     finished_at=old), "brief")
        lost = jobstore.create_job(self.data_dir, self.record("lost", server_pid=os.getpid(),
                                                           server_started="0"), "brief")
        os.utime(lost, (old, old))
        legacy = self.write_legacy(self.record("expired-flat", status="failed"))
        os.utime(legacy, (old, old))
        self.assertEqual(jobstore.cleanup(self.data_dir, now=now), 3)
        self.assertEqual({job["job_id"] for job in jobstore.list_jobs(self.data_dir)},
                         {"live", "recent"})

    def test_cleanup_removes_old_folders_without_record(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            old = data / "jobs" / "p1-t1-jury" / "inputs"
            old.mkdir(parents=True)
            fresh = data / "jobs" / "p2-t1-jury"
            fresh.mkdir(parents=True)
            past = time.time() - 30 * 86400
            os.utime(old.parent, (past, past))
            self.assertEqual(jobstore.cleanup(data, 7), 1)
            self.assertFalse(old.parent.exists())
            self.assertTrue(fresh.exists())

    def test_atomic_write_leaves_no_temp_files(self):
        folder = jobstore.create_job(self.data_dir, self.record("atomic"), "brief")
        updated = jobstore.update_job(self.data_dir, "atomic", {"status": "done"})
        jobstore.write_result(self.data_dir, "atomic", {"ok": True})
        with patch("jobstore.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                jobstore.update_job(self.data_dir, "atomic", {"status": "failed"})
        self.assertEqual(jobstore.read_job(self.data_dir, "atomic"), updated)
        self.assertEqual({path.name for path in folder.iterdir()},
                         {"job.json", "brief.md", "result.json"})
