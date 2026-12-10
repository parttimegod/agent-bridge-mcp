import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch as mock_patch

import worktrees as wt


class SweepTests(unittest.TestCase):
    def test_sweep(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "worktrees"
            (root / "aa" / "task").mkdir(parents=True)
            good_gitdir = Path(temp) / "repo" / ".git" / "worktrees" / "x"
            good_gitdir.mkdir(parents=True)
            good = root / "bb" / "task" / "ok"
            good.mkdir(parents=True)
            (good / ".git").write_text(f"gitdir: {good_gitdir}\n", encoding="utf-8")
            orphan = root / "cc" / "task" / "gone"
            orphan.mkdir(parents=True)
            (orphan / ".git").write_text(f"gitdir: {Path(temp) / 'missing'}\n", encoding="utf-8")
            (root / "dd").mkdir()
            (root / "dd" / "file.txt").write_text("x", encoding="utf-8")
            orphans = wt.sweep_worktrees_root(root)
            self.assertEqual(orphans, [orphan])
            self.assertFalse((root / "aa").exists())
            self.assertTrue(root.is_dir())
            self.assertTrue(good.is_dir())
            self.assertTrue(orphan.is_dir())
            self.assertTrue((root / "dd" / "file.txt").is_file())
            self.assertEqual(wt.sweep_worktrees_root(Path(temp) / "nope"), [])

    def test_sweep_never_looks_inside_a_worktree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "worktrees"
            gitdir = Path(temp) / "repo" / ".git" / "worktrees" / "x"
            gitdir.mkdir(parents=True)
            live = root / "bb" / "task" / "ok"
            (live / "out" / "deep").mkdir(parents=True)
            (live / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            self.assertEqual(wt.sweep_worktrees_root(root), [])
            self.assertTrue((live / "out" / "deep").is_dir())


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.root = self.folder / "repo"
        self.root.mkdir()
        config = mock_patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        config.start()
        self.addCleanup(config.stop)

    def git(self, *args, cwd=None, input_bytes=None):
        return subprocess.run(
            ["git", "-c", "core.quotepath=off", *args],
            cwd=cwd or self.root,
            input=input_bytes,
            capture_output=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.decode("utf-8")

    def write(self, name, content="original\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        return path

    def test_ensure_repo_inits_with_gitignore_and_commit(self):
        folder = self.write("src/main.py").parent
        self.assertIsNone(wt.repo_root(self.root))
        result = wt.ensure_repo(self.root)
        head = self.git("rev-parse", "HEAD").strip()
        self.assertEqual(result, {
            "root": self.root, "created": True,
            "gitignore_written": True, "initial_commit": head,
        })
        self.assertEqual(wt.repo_root(folder), self.root)
        self.assertEqual(
            self.git("log", "-1", "--format=%s%n%an%n%ae").splitlines(),
            ["agent-bridge: initial commit", "agent-bridge", "agent-bridge@localhost"],
        )
        self.assertEqual(wt.ensure_repo(folder), {
            "root": self.root, "created": False,
            "gitignore_written": False, "initial_commit": None,
        })

    def test_ensure_repo_keeps_existing_gitignore(self):
        ignore = self.write(".gitignore", "*.mine\n")
        self.write("private.mine")
        self.write("keep.txt")
        self.assertFalse(wt.ensure_repo(self.root)["gitignore_written"])
        self.assertEqual(ignore.read_bytes(), b"*.mine\n")
        self.assertEqual(self.git("ls-files").splitlines(), [".gitignore", "keep.txt"])

    def test_ensure_repo_excludes_heavy_and_secret_files(self):
        for name in (
            ".venv/bin/python", "venv/bin/python", "node_modules/pkg/code",
            "src/__pycache__/x", ".pytest_cache/state", "src/main.pyc", ".env",
            "src/.env.local", "src/main.log", "logs/trace", "data/raw", "dist/a",
            "build/a", ".serena/a", "Library/a", "Temp/a", "obj/a",
        ):
            self.write(name, "a" * 2048)
        self.write("src/keep.py", "x")
        with mock_patch.object(wt, "MAX_INIT_FILES", 2), mock_patch.object(
            wt, "MAX_INIT_BYTES", len(wt.DEFAULT_GITIGNORE.encode("utf-8")) + 1
        ):
            wt.ensure_repo(self.root)
        self.assertEqual(self.git("ls-files").splitlines(), [".gitignore", "src/keep.py"])

    def test_ensure_repo_refuses_huge_tree(self):
        source = self.write("Çelikışık's file.txt", "a" * 20)
        byte_limit = len(wt.DEFAULT_GITIGNORE.encode("utf-8")) + 19
        for files, size in ((1, 10000), (100, byte_limit)):
            with self.subTest(files=files, size=size):
                with mock_patch.object(wt, "MAX_INIT_FILES", files), mock_patch.object(
                    wt, "MAX_INIT_BYTES", size
                ):
                    with self.assertRaises(wt.RepoTooLarge):
                        wt.ensure_repo(self.root)
                self.assertFalse((self.root / ".git").exists())
                self.assertFalse((self.root / ".gitignore").exists())
                self.assertEqual(source.read_bytes(), b"a" * 20)

    def test_clean_base_is_head(self):
        self.write("tracked.txt")
        head = wt.ensure_repo(self.root)["initial_commit"]
        self.assertEqual(wt.base_for_worktrees(self.root), {"base": head, "dirty": False})

    def test_dirty_snapshot_leaves_user_state_untouched(self):
        self.write("staged.txt")
        self.write("unstaged.txt")
        self.write("deleted.txt")
        head = wt.ensure_repo(self.root)["initial_commit"]
        self.write("staged.txt", "previous stash\n")
        self.git("-c", "user.name=Tester", "-c", "user.email=test@example.com",
                 "stash", "push", "-m", "previous stash")
        staged = self.write("staged.txt", "staged change\n")
        self.git("add", "staged.txt")
        unstaged = self.write("unstaged.txt", "unstaged change\n")
        untracked = self.write("untracked.txt", "untracked change\n")
        self.write("deleted.txt").unlink()
        cached = self.git("diff", "--cached")
        status = self.git("--no-optional-locks", "status", "--porcelain")
        stash = self.git("stash", "list")
        branch = self.git("symbolic-ref", "HEAD")
        index = self.root / ".git" / "index"
        before_index = index.read_bytes()

        result = wt.base_for_worktrees(self.root)

        self.assertTrue(result["dirty"])
        snapshot = result["base"]
        self.assertEqual(self.git("rev-parse", f"{snapshot}^").strip(), head)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertEqual(self.git("symbolic-ref", "HEAD"), branch)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertEqual(self.git("diff", "--cached"), cached)
        self.assertEqual(self.git("--no-optional-locks", "status", "--porcelain"), status)
        self.assertEqual(self.git("stash", "list"), stash)
        self.assertFalse(list(index.parent.glob("agent-bridge-index-*")))
        for path, content in (
            (staged, "staged change\n"),
            (unstaged, "unstaged change\n"),
            (untracked, "untracked change\n"),
        ):
            self.assertEqual(path.read_bytes(), content.encode("utf-8"))
            self.assertEqual(self.git("show", f"{snapshot}:{path.name}"), content)
        self.assertNotIn("deleted.txt", self.git("ls-tree", "--name-only", snapshot))
        self.assertFalse((self.root / "deleted.txt").exists())

    def test_worktree_commit_diff_patch_cycle(self):
        self.write("original.txt")
        base = wt.ensure_repo(self.root)["initial_commit"]
        worktree = wt.add_worktree(self.root, base, "task/patch", self.folder / "workers")
        self.assertIsNone(wt.commit_all(worktree, "no changes"))
        (worktree / "original.txt").unlink()
        payload = b"\x00\xff\xfe\r\n"
        (worktree / "binary.dat").write_bytes(payload)
        ref = wt.commit_all(worktree, "task patch")
        self.assertEqual(ref, self.git("rev-parse", "task/patch").strip())
        self.assertEqual(wt.changed_files(self.root, base, ref), ["binary.dat", "original.txt"])
        self.assertIn("2 files changed", wt.diff_stat(self.root, base, ref))
        diff = wt.patch(self.root, base, ref)
        checkout = wt.add_worktree(self.root, base, "task/apply", self.folder / "workers")
        self.git("apply", "--index", "-", cwd=checkout, input_bytes=diff.encode("utf-8"))
        self.assertEqual((checkout / "binary.dat").read_bytes(), payload)
        self.assertFalse((checkout / "original.txt").exists())

    def test_outside_owned(self):
        changed = [
            "README.md", "docs/nested/example.md", "docs-old/a.md",
            "src/core/a.py", "tests/test_a.py", "README.md.bak", "bad.txt",
        ]
        owned = ["README.md", "docs", "src/core/", r"tests\test_*.py"]
        self.assertEqual(wt.outside_owned(changed, owned),
                         ["docs-old/a.md", "README.md.bak", "bad.txt"])
        self.assertEqual(wt.outside_owned(changed, []), changed)

    def test_worktree_in_path_with_space_and_turkish_chars(self):
        self.root = self.folder / "Örnek Proje Çelikışık"
        self.root.mkdir()
        source = self.write("Türkçe dosya.txt")
        base = wt.ensure_repo(self.root)["initial_commit"]
        parent = self.folder / "İşçi Ağaçları"
        branch = "task/çeşit"
        worktree = wt.add_worktree(self.root, base, branch, parent)
        self.assertEqual(wt.repo_root(worktree), worktree)
        self.assertEqual(self.git("branch", "--show-current", cwd=worktree).strip(), branch)
        self.assertEqual((worktree / source.name).read_bytes(), source.read_bytes())
        (worktree / source.name).write_bytes("değişti\n".encode("utf-8"))
        ref = wt.commit_all(worktree, "Türkçe değişiklik")
        self.assertEqual(wt.changed_files(self.root, base, ref), [source.name])
        self.assertIn(source.name, wt.patch(self.root, base, ref))

    def test_remove_worktree_and_branch(self):
        base = wt.ensure_repo(self.root)["initial_commit"]
        parent = self.folder / "workers"
        worktree = wt.add_worktree(self.root, base, "task/keep", parent)
        wt.remove_worktree(self.root, worktree)
        self.assertFalse(worktree.exists())
        self.assertIn("task/keep", self.git("branch", "--list"))
        worktree = wt.add_worktree(self.root, base, "task/delete", parent)
        (worktree / "change.txt").write_bytes(b"change\n")
        wt.commit_all(worktree, "unmerged")
        self.git("tag", "task/delete", base)
        wt.remove_worktree(self.root, worktree, delete_branch=True)
        self.assertFalse(worktree.exists())
        self.assertNotIn("task/delete", self.git("branch", "--list"))
        self.assertNotIn("task/delete", self.git("worktree", "list", "--porcelain"))
        self.assertIn("task/delete", self.git("tag", "--list"))
