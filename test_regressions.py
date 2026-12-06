import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import agent_governor


class TestParseDiffSummaryEdgeCases(unittest.TestCase):
    def test_filenames_with_spaces_modified_and_deleted(self):
        diff_text = (
            "diff --git a/my dir/my file.py b/my dir/my file.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/my dir/my file.py\n"
            "+++ b/my dir/my file.py\n"
            "@@ -1 +1 @@\n"
            "-x = 1\n"
            "+x = 2\n"
            "diff --git a/old dir/old file.txt b/old dir/old file.txt\n"
            "deleted file mode 100644\n"
            "index 1111111..0000000\n"
            "--- a/old dir/old file.txt\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-bye\n"
        )
        summary = agent_governor.parse_diff_summary(diff_text)
        self.assertEqual(summary["files_modified"], ["my dir/my file.py", "old dir/old file.txt"])
        self.assertEqual(
            summary["file_statuses"],
            {"my dir/my file.py": "M", "old dir/old file.txt": "D"},
        )

    def test_new_migration_file_with_spaces_not_flagged_as_modification(self):
        diff_text = (
            "diff --git a/supabase/migrations/0002 add users.sql b/supabase/migrations/0002 add users.sql\n"
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "--- /dev/null\n"
            "+++ b/supabase/migrations/0002 add users.sql\n"
            "@@ -0,0 +1 @@\n"
            "+create table users(id int);\n"
        )
        summary = agent_governor.parse_diff_summary(diff_text)
        self.assertEqual(summary["files_modified"], ["supabase/migrations/0002 add users.sql"])
        self.assertEqual(summary["file_statuses"], {"supabase/migrations/0002 add users.sql": "A"})
        self.assertEqual(summary["migration_violations"], [])

    def test_rename_with_spaces(self):
        diff_text = (
            "diff --git a/src/old name.py b/src/new name.py\n"
            "similarity index 100%\n"
            "rename from src/old name.py\n"
            "rename to src/new name.py\n"
        )
        summary = agent_governor.parse_diff_summary(diff_text)
        self.assertEqual(summary["files_modified"], ["src/new name.py"])
        self.assertEqual(summary["file_statuses"], {"src/new name.py": "R"})

    def test_quoted_diff_header_and_plus_header(self):
        diff_text = (
            'diff --git "a/dir/caf\\303\\251.py" "b/dir/caf\\303\\251.py"\n'
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "--- /dev/null\n"
            '+++ "b/dir/caf\\303\\251.py"\n'
            "@@ -0,0 +1 @@\n"
            "+x = 1\n"
        )
        summary = agent_governor.parse_diff_summary(diff_text)
        self.assertEqual(summary["files_modified"], ["dir/café.py"])
        self.assertEqual(summary["file_statuses"], {"dir/café.py": "A"})


class TestAuditDiffUnbornHeadAndWorktree(unittest.TestCase):
    def test_staged_changes_in_unborn_repo_are_audited(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "staged.py").write_text("print('staged')\n")
            subprocess.run(["git", "add", "staged.py"], cwd=repo, check=True)

            answers = {
                "alignment": SimpleNamespace(choice="on_track", confidence=0.9),
                "is_test_tampering": SimpleNamespace(noul=0.0),
                "violates_invariants": SimpleNamespace(noul=0.0),
                "blast_radius": SimpleNamespace(score=0.0, confidence=0.9),
            }
            client = Mock()
            client.system_one.return_value.answers = answers

            result = agent_governor.audit_diff(client, "Add staged.py", repo, staged_only=False)

            client.system_one.assert_called_once()
            self.assertEqual(result["metrics"]["files_modified_count"], 1)
            self.assertIn("staged.py", client.system_one.call_args.kwargs["state"]["files_modified"])

    @unittest.skipIf(os.name == "nt", "POSIX shell hook")
    def test_install_hook_works_in_git_worktree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            main_repo = base / "main"
            worktree = base / "wt"
            subprocess.run(["git", "init", "-q", str(main_repo)], check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=main_repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=main_repo, check=True)
            (main_repo / "README.md").write_text("hi\n")
            subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(worktree)], cwd=main_repo, check=True)

            hook_path = Path(agent_governor.install_hook(worktree))
            self.assertTrue(hook_path.exists())


class TestLintCommandRegressions(unittest.TestCase):
    def test_eslint_dot_slash_src_is_not_flagged_as_fake_gate(self):
        self.assertEqual(agent_governor.lint_command("eslint ./src")["status"], "PASS")
        self.assertEqual(agent_governor.lint_command("npx eslint ./src")["status"], "PASS")

    def test_unittest_discovery_pattern_with_hyphen_passes(self):
        res = agent_governor.lint_command("python -m unittest discover -p 'my-test_*.py'")
        self.assertEqual(res["status"], "PASS")


class TestTrustedRouterMalformedResponses(unittest.TestCase):
    def test_non_json_response_raises_runtime_error(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<html>502 Bad Gateway</html>"
        mock_resp.__enter__.return_value = mock_resp

        client = agent_governor.TrustedRouterClient(api_key="sk-tr-mock")
        with (
            patch("urllib.request.urlopen", return_value=mock_resp),
            self.assertRaisesRegex(RuntimeError, "Invalid JSON response"),
        ):
            client.system_one(state={"goal": "x"}, questions={"q": {"type": "noul", "instructions": "y"}})

    def test_null_nested_fields_do_not_crash(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {
                "model": "typesafe-ai/jev",
                "answers": {
                    "alignment": {
                        "type": "choice",
                        "choice": "on_track",
                        "probabilities": None,
                    }
                },
                "trustedrouter": None,
            }
        ).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        client = agent_governor.TrustedRouterClient(api_key="sk-tr-mock")
        with patch("urllib.request.urlopen", return_value=mock_resp):
            resp = client.system_one(
                state={"goal": "x"},
                questions={"alignment": {"type": "choice", "instructions": "y"}},
            )
        self.assertEqual(resp.answers["alignment"].choice, "on_track")
        self.assertEqual(resp.answers["alignment"].confidence, 1.0)
        self.assertEqual(resp.routing, {})


class TestReportMissingGoal(unittest.TestCase):
    def test_report_handles_missing_and_null_goal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ledger = Path(temp_dir) / "ledger.jsonl"
            ledger.write_text(
                json.dumps({"status": "BLOCK_SCOPE_CREEP", "action": "edit foo.py"}) + "\n"
                + json.dumps({"status": "BLOCK_HIGH_RISK", "type": "audit-diff", "goal": None}) + "\n",
                encoding="utf-8",
            )
            buf = StringIO()
            with (
                patch.object(agent_governor, "LEDGER_FILE", ledger),
                patch.object(sys, "argv", ["agent-governor", "report"]),
                redirect_stdout(buf),
            ):
                agent_governor.main()
            out = buf.getvalue()
            self.assertIn("BLOCK_SCOPE_CREEP", out)
            self.assertIn("BLOCK_HIGH_RISK", out)


if __name__ == "__main__":
    unittest.main()
