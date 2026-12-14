from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from shadow_slave_monitor.state_manager import LEGACY_MONITOR_SCHEMA_REF, initial_state, initial_watchdog_state


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("state_writer", ROOT / "scripts" / "state_writer.py")
assert SPEC is not None and SPEC.loader is not None
state_writer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(state_writer)


@contextmanager
def chdir(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


class StateWriterValidationTests(unittest.TestCase):
    def write_metadata(self, artifact_dir: Path, state_file: str = "state/state.json", *, base_sha256: str | None = None) -> None:
        artifact_type = "monitor" if state_file == "state/state.json" else "watchdog"
        state_name = "state.json" if state_file == "state/state.json" else "watchdog_state.json"
        if base_sha256 is None:
            base_sha256 = "0" * 64
        (artifact_dir / "state_artifact_metadata.json").write_text(
            json.dumps(
                {
                    "artifact_type": artifact_type,
                    "state_file": state_file,
                    "base_sha256": base_sha256,
                    "checkout_sha": "a" * 40,
                    "workflow_run_id": "1",
                    "workflow_run_attempt": "1",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertIn(state_name, {"state.json", "watchdog_state.json"})

    def write_monitor_result(self, artifact_dir: Path) -> None:
        (artifact_dir / "run_result.json").write_text(
            json.dumps({"result": "failed", "reasons": ["target chapter not found yet"], "degraded_reasons": []}) + "\n",
            encoding="utf-8",
        )

    def write_watchdog_result(self, artifact_dir: Path, status: str = "fresh") -> None:
        (artifact_dir / "watchdog_result.json").write_text(
            json.dumps({"changed": False, "status": status}) + "\n",
            encoding="utf-8",
        )

    def write_valid_state(self, artifact_dir: Path) -> None:
        (artifact_dir / "state.json").write_text((ROOT / "state" / "state.json").read_text(encoding="utf-8"), encoding="utf-8")

    def write_valid_watchdog_state(self, artifact_dir: Path) -> None:
        (artifact_dir / "watchdog_state.json").write_text(
            (ROOT / "state" / "watchdog_state.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    def test_accepts_suppressed_regressive_history_watchdog_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp)
            self.write_metadata(artifact_dir, "state/watchdog_state.json")
            self.write_valid_watchdog_state(artifact_dir)
            self.write_watchdog_result(artifact_dir, "suppressed_regressive_history")

            state_path, artifact_state, metadata = state_writer.validate_artifact_boundary(
                artifact_dir, "state/watchdog_state.json"
            )

        self.assertEqual(state_path.name, "watchdog_state.json")
        self.assertEqual(artifact_state, json.loads((ROOT / "state" / "watchdog_state.json").read_text(encoding="utf-8")))
        self.assertEqual(metadata["artifact_type"], "watchdog")

    def test_accepts_suppressed_unverified_history_watchdog_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp)
            self.write_metadata(artifact_dir, "state/watchdog_state.json")
            self.write_valid_watchdog_state(artifact_dir)
            self.write_watchdog_result(artifact_dir, "suppressed_unverified_history")

            _, artifact_state, metadata = state_writer.validate_artifact_boundary(
                artifact_dir, "state/watchdog_state.json"
            )

        self.assertEqual(artifact_state, json.loads((ROOT / "state" / "watchdog_state.json").read_text(encoding="utf-8")))
        self.assertEqual(metadata["artifact_type"], "watchdog")

    def test_rejects_unknown_watchdog_result_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp)
            self.write_metadata(artifact_dir, "state/watchdog_state.json")
            self.write_valid_watchdog_state(artifact_dir)
            self.write_watchdog_result(artifact_dir, "arbitrary_unknown_status")

            with self.assertRaisesRegex(SystemExit, "status is not recognized"):
                state_writer.validate_artifact_boundary(artifact_dir, "state/watchdog_state.json")

    def test_rejects_invalid_monitor_result_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp)
            self.write_metadata(artifact_dir)
            self.write_valid_state(artifact_dir)
            (artifact_dir / "run_result.json").write_text(
                json.dumps({"result": "unknown", "reasons": [], "degraded_reasons": []}) + "\n",
                encoding="utf-8",
            )

            with self.assertRaises(SystemExit):
                state_writer.validate_artifact_boundary(artifact_dir, "state/state.json")

    def test_rejects_invalid_state_file_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp)
            self.write_metadata(artifact_dir)
            self.write_monitor_result(artifact_dir)
            invalid_state = json.loads((ROOT / "state" / "state.json").read_text(encoding="utf-8"))
            invalid_state["latest_seen"] = -1
            (artifact_dir / "state.json").write_text(json.dumps(invalid_state) + "\n", encoding="utf-8")

            with self.assertRaises(SystemExit):
                state_writer.validate_artifact_boundary(artifact_dir, "state/state.json")

    def test_rejects_unexpected_artifact_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact_dir = Path(tmp)
            self.write_metadata(artifact_dir)
            self.write_monitor_result(artifact_dir)
            self.write_valid_state(artifact_dir)
            (artifact_dir / "unexpected.txt").write_text("nope\n", encoding="utf-8")

            with self.assertRaises(SystemExit):
                state_writer.validate_artifact_boundary(artifact_dir, "state/state.json")


class StateWriterPersistenceTests(unittest.TestCase):
    def legacy_production_state(self) -> dict:
        return json.loads(subprocess.check_output(
            ["git", "show", f"{LEGACY_MONITOR_SCHEMA_REF}:state/state.json"], cwd=ROOT, encoding="utf-8"))

    def test_fresh_historical_artifact_persists_retirement_once_and_cannot_restore_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            legacy = self.legacy_production_state()
            self.initialize_repo(repo, monitor_state=legacy)
            state_file = "state/state.json"
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(repo, artifact_dir, state_file, legacy, self.sha256(repo / state_file))
            expected = state_writer.validate_state(legacy)
            watchdog = (repo / "state/watchdog_state.json").read_bytes()
            push_calls: list[list[str]] = []
            with chdir(repo):
                self.persist(artifact_dir, state_file, push_calls)
                self.assertEqual(json.loads((repo / state_file).read_text(encoding="utf-8")), expected)
                self.persist(artifact_dir, state_file, push_calls)
            self.assertEqual(push_calls, [["git", "push", "origin", "HEAD:main"]])
            self.assertEqual((repo / "state/watchdog_state.json").read_bytes(), watchdog)

    def test_superseded_artifact_cleans_only_newer_repository_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            legacy = self.legacy_production_state()
            self.initialize_repo(repo, monitor_state=legacy)
            state_file = "state/state.json"
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(repo, artifact_dir, state_file, legacy, self.sha256(repo / state_file))
            # An ordinary state-only commit advances production after capture.
            current = json.loads(json.dumps(legacy))
            current.update(latest_seen=3229, latest_webnovel=3229, latest_title="New delivered",
                           latest_webnovel_title="New authoritative", latest_url="https://rentry.co/3229ss",
                           public_source_failures={"Telegram": 3}, updated_at="2026-10-28T12:00:00+00:00")
            self.write_json(repo / state_file, current)
            self.run_git(repo, "add", state_file)
            self.run_git(repo, "commit", "-m", "Update state")
            expected = state_writer.validate_state(current)
            push_calls: list[list[str]] = []
            with chdir(repo):
                self.persist(artifact_dir, state_file, push_calls)
                self.persist(artifact_dir, state_file, push_calls)
            self.assertEqual(json.loads((repo / state_file).read_text(encoding="utf-8")), expected)
            self.assertEqual(push_calls, [["git", "push", "origin", "HEAD:main"]])

    def test_conflicting_historical_artifact_cannot_erase_newer_authority_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            legacy = self.legacy_production_state()
            current = json.loads(json.dumps(legacy))
            current.update(webnovel_failures=1, webnovel_failure_cycle=current["webnovel_success_cycle"] + 1)
            self.initialize_repo(repo, monitor_state=current)
            state_file = "state/state.json"
            before = (repo / state_file).read_bytes()
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(repo, artifact_dir, state_file, legacy, "0" * 64)
            push_calls: list[list[str]] = []
            with chdir(repo), self.assertRaisesRegex(SystemExit, "conflicts"):
                self.persist(artifact_dir, state_file, push_calls)
            self.assertEqual(push_calls, [])
            self.assertEqual((repo / state_file).read_bytes(), before)

    def test_legacy_cursor_artifacts_never_reenter_repository_state(self) -> None:
        for cursor in ({"Unknown": {}}, {"Archived Source": {"chapter": 3193, "url": "https://archived.example/3193"}}):
            with self.subTest(cursor=cursor), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "repo"
                repo.mkdir()
                self.initialize_repo(repo)
                state_file = "state/state.json"
                before = (repo / state_file).read_bytes()
                state_data = json.loads(before)
                state_data["source_positions"] = cursor
                artifact_dir = Path(tmp) / "artifact"
                self.write_artifact(repo, artifact_dir, state_file, state_data, self.sha256(repo / state_file))
                push_calls: list[list[str]] = []
                with chdir(repo), self.assertRaisesRegex(SystemExit, "unknown source"):
                    self.persist(artifact_dir, state_file, push_calls)
                self.assertEqual(push_calls, [])
                self.assertEqual((repo / state_file).read_bytes(), before)

    def run_git(self, repo: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def write_json(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def sha256(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def initialize_repo(self, repo: Path, *, monitor_state: dict | None = None) -> None:
        (repo / "state").mkdir()
        self.write_json(repo / "state" / "state.json", initial_state() if monitor_state is None else monitor_state)
        self.write_json(repo / "state" / "watchdog_state.json", initial_watchdog_state())
        self.run_git(repo, "init", "-b", "main")
        self.run_git(repo, "config", "user.name", "Test")
        self.run_git(repo, "config", "user.email", "test@example.invalid")
        self.run_git(repo, "add", "state/state.json", "state/watchdog_state.json")
        self.run_git(repo, "commit", "-m", "initial state")

    def write_artifact(
        self,
        repo: Path,
        artifact_dir: Path,
        state_file: str,
        state_data: dict,
        base_sha256: str,
        *,
        watchdog_status: str = "fresh",
    ) -> None:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        artifact_type = "monitor" if state_file == "state/state.json" else "watchdog"
        state_name = "state.json" if state_file == "state/state.json" else "watchdog_state.json"
        result_name = "run_result.json" if state_file == "state/state.json" else "watchdog_result.json"
        self.write_json(artifact_dir / state_name, state_data)
        self.write_json(
            artifact_dir / "state_artifact_metadata.json",
            {
                "artifact_type": artifact_type,
                "state_file": state_file,
                "base_sha256": base_sha256,
                "checkout_sha": "b" * 40,
                "workflow_run_id": "123",
                "workflow_run_attempt": "1",
            },
        )
        if result_name == "run_result.json":
            self.write_json(artifact_dir / result_name, {"result": "failed", "reasons": ["not found yet"], "degraded_reasons": []})
        else:
            self.write_json(artifact_dir / result_name, {"changed": False, "status": watchdog_status})

    def persist(self, artifact_dir: Path, state_file: str, push_calls: list[list[str]]) -> None:
        original_run = state_writer.run

        def fake_run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["git", "push", "origin"]:
                push_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "pushed\n")
            return original_run(cmd, check=check)

        with patch.object(state_writer, "fetch_and_reset_main", return_value=None), patch.object(state_writer, "run", side_effect=fake_run):
            state_writer.persist_with_retries(artifact_dir, state_file)

    def test_applicable_monitor_artifact_identical_to_current_state_exits_successfully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.initialize_repo(repo)
            state_file = "state/state.json"
            state_data = json.loads((repo / state_file).read_text(encoding="utf-8"))
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(repo, artifact_dir, state_file, state_data, self.sha256(repo / state_file))
            push_calls: list[list[str]] = []

            with chdir(repo):
                self.persist(artifact_dir, state_file, push_calls)

            self.assertEqual(push_calls, [])
            self.assertEqual(subprocess.run(["git", "status", "--porcelain=v1"], cwd=repo, check=True, stdout=subprocess.PIPE, text=True).stdout, "")

    def test_missing_monitor_file_and_cycle_replay_use_a_single_creation_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.write_json(repo / "state/watchdog_state.json", initial_watchdog_state())
            self.run_git(repo, "init", "-b", "main")
            self.run_git(repo, "add", "state/watchdog_state.json")
            self.run_git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                         "commit", "-m", "initial watchdog")
            artifact = Path(tmp) / "artifact"
            path = "state/state.json"
            state = dict(initial_state(), mode="watch_public_sites", public_cycle=123, public_scan_health="failed")
            self.write_artifact(repo, artifact, path, state, hashlib.sha256(b"").hexdigest())
            pushes = []
            with chdir(repo):
                self.persist(artifact, path, pushes)
                self.persist(artifact, path, pushes)
                self.assertEqual(len(pushes), 1)
                self.assertEqual(json.loads(Path(path).read_text()), state)

    def test_applicable_watchdog_artifact_identical_to_current_state_exits_successfully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.initialize_repo(repo)
            state_file = "state/watchdog_state.json"
            state_data = json.loads((repo / state_file).read_text(encoding="utf-8"))
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(
                repo,
                artifact_dir,
                state_file,
                state_data,
                self.sha256(repo / state_file),
                watchdog_status="suppressed_regressive_history",
            )
            push_calls: list[list[str]] = []

            with chdir(repo):
                self.persist(artifact_dir, state_file, push_calls)

            self.assertEqual(push_calls, [])
            self.assertEqual(subprocess.run(["git", "status", "--porcelain=v1"], cwd=repo, check=True, stdout=subprocess.PIPE, text=True).stdout, "")

    def test_real_state_change_commits_and_reaches_push_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.initialize_repo(repo)
            state_file = "state/state.json"
            state_data = json.loads((repo / state_file).read_text(encoding="utf-8"))
            state_data["updated_at"] = "2026-06-11T12:00:00+00:00"
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(repo, artifact_dir, state_file, state_data, self.sha256(repo / state_file))
            push_calls: list[list[str]] = []

            with chdir(repo):
                self.persist(artifact_dir, state_file, push_calls)

            self.assertEqual(push_calls, [["git", "push", "origin", "HEAD:main"]])
            self.assertEqual(json.loads((repo / state_file).read_text(encoding="utf-8"))["updated_at"], "2026-06-11T12:00:00+00:00")

    def test_emergency_activation_and_same_chapter_recovery_commit_through_base_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            baseline = initial_state()
            baseline.update(latest_seen=3225, latest_webnovel=3225,
                            latest_title="Baseline", latest_webnovel_title="Baseline",
                            latest_url="https://reader.example/chapter/3225", webnovel_success_cycle=99)
            self.initialize_repo(repo, monitor_state=state_writer.validate_state(baseline))
            state_file = "state/state.json"
            state_data = state_writer.validate_state(json.loads((repo / state_file).read_text(encoding="utf-8")))
            state_data.update(webnovel_failures=4, webnovel_failure_cycle=100,
                              emergency_last_check_ok=False)
            artifact_dir = Path(tmp) / "artifact"
            push_calls: list[list[str]] = []
            for expected, updates in ((4, {}), (0, dict(webnovel_failures=0, emergency_last_check_ok=None,
                                                       webnovel_success_cycle=100))):
                state_data.update(updates)
                self.assertEqual(state_writer.validate_state(state_data), state_data)
                previous_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
                self.write_artifact(repo, artifact_dir, state_file, state_data, self.sha256(repo / state_file))
                with chdir(repo):
                    self.persist(artifact_dir, state_file, push_calls)
                persisted = json.loads((repo / state_file).read_text(encoding="utf-8"))
                self.assertEqual(state_writer.validate_state(persisted), state_data)
                self.assertEqual(persisted["webnovel_failures"], expected)
                self.assertEqual(persisted["latest_webnovel"], baseline["latest_webnovel"])
                self.assertEqual(persisted["latest_seen"], baseline["latest_seen"])
                self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD^"], cwd=repo, text=True).strip(),
                                 previous_commit)
                committed = json.loads(subprocess.check_output(["git", "show", f"HEAD:{state_file}"], cwd=repo, text=True))
                self.assertEqual(committed, persisted)
            self.assertEqual(push_calls, [["git", "push", "origin", "HEAD:main"]] * 2)

    def test_legacy_repository_accepts_migrated_monitor_artifact_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.initialize_repo(repo)
            state_file = "state/state.json"
            legacy = json.loads((repo / state_file).read_text(encoding="utf-8"))
            legacy["public_source_failure_revision"] = 2
            legacy["public_source_failures"] = {"Chikari": 4}
            (repo / state_file).write_text(json.dumps(legacy, indent=2) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", state_file], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "Set old parser revision"], cwd=repo, check=True,
                           stdout=subprocess.PIPE)
            migrated = state_writer.validate_state(legacy)
            self.assertEqual(migrated["public_source_failures"], {})
            artifact_dir = Path(tmp) / "artifact"
            self.write_artifact(repo, artifact_dir, state_file, migrated, self.sha256(repo / state_file))
            watchdog_before = (repo / "state/watchdog_state.json").read_bytes()
            push_calls: list[list[str]] = []

            with chdir(repo):
                self.persist(artifact_dir, state_file, push_calls)

            persisted = json.loads((repo / state_file).read_text(encoding="utf-8"))
            self.assertEqual(persisted["public_source_failure_revision"], migrated["public_source_failure_revision"])
            self.assertEqual((repo / "state/watchdog_state.json").read_bytes(), watchdog_before)
            changed = subprocess.run(
                ["git", "show", "--pretty=format:", "--name-only", "HEAD"], cwd=repo,
                check=True, stdout=subprocess.PIPE, text=True,
            ).stdout.splitlines()
            self.assertEqual(changed, ["state/state.json"])
            self.assertEqual(push_calls, [["git", "push", "origin", "HEAD:main"]])


if __name__ == "__main__":
    unittest.main()
