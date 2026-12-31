import os
import tempfile
import unittest
from pathlib import Path

from typer.testing import CliRunner


class TaskResolutionAndReplenishTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("DATABASE_URL")
        db_path = Path(self._tmp.name) / "yc_bench.db"
        self._db_url = f"sqlite:///{db_path}"
        os.environ["DATABASE_URL"] = self._db_url

        from yc_bench.cli import app

        self.app = app
        self.runner = CliRunner()
        init = self.runner.invoke(
            self.app,
            [
                "sim",
                "init",
                "--seed",
                "1",
                "--company-name",
                "TestCo",
                "--start-date",
                "01/01/2025",
                "--horizon-years",
                "1",
            ],
        )
        self.assertEqual(init.exit_code, 0, init.output)

    def tearDown(self) -> None:
        from yc_bench.cli import _engine_cache

        engine = _engine_cache.pop(self._db_url, None)
        if engine is not None:
            engine.dispose()
        if self._prev_db is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._prev_db
        self._tmp.cleanup()

    def test_slot_0_replacements_do_not_collide_with_initial_task_titles(self) -> None:
        import json

        first = self.runner.invoke(self.app, ["task", "accept", "--task-id", "Task-1"])
        self.assertEqual(first.exit_code, 0, first.output)
        rep1 = json.loads(first.output)["replacement_task_id"]
        self.assertNotEqual(rep1, "Task-1")

        self.assertEqual(
            self.runner.invoke(
                self.app,
                ["task", "assign", "--task-id", "Task-1", "--employees", "Emp_1"],
            ).exit_code,
            0,
        )
        self.assertEqual(
            self.runner.invoke(
                self.app, ["task", "dispatch", "--task-id", "Task-1"]
            ).exit_code,
            0,
        )

        second = self.runner.invoke(self.app, ["task", "accept", "--task-id", rep1])
        self.assertEqual(second.exit_code, 0, second.output)
        rep2 = json.loads(second.output)["replacement_task_id"]
        self.assertNotEqual(rep2, "Task-1")
        self.assertNotEqual(rep2, rep1)

        assign_again = self.runner.invoke(
            self.app, ["task", "assign", "--task-id", "Task-1", "--employees", "Emp_2"]
        )
        self.assertEqual(assign_again.exit_code, 0, assign_again.output)
        cancel = self.runner.invoke(
            self.app, ["task", "cancel", "--task-id", "Task-1", "--reason", "test"]
        )
        self.assertEqual(cancel.exit_code, 0, cancel.output)

    def test_resolve_task_prefers_command_valid_statuses_on_existing_duplicate_titles(
        self,
    ) -> None:
        # Simulate a database created before the title fix where a MARKET Task-1
        # already coexists beside an ACTIVE Task-1.
        from yc_bench.cli import get_db
        from yc_bench.db.models.company import Domain
        from yc_bench.db.models.task import Task, TaskRequirement, TaskStatus

        first = self.runner.invoke(self.app, ["task", "accept", "--task-id", "Task-1"])
        self.assertEqual(first.exit_code, 0, first.output)
        self.assertEqual(
            self.runner.invoke(
                self.app,
                ["task", "assign", "--task-id", "Task-1", "--employees", "Emp_1"],
            ).exit_code,
            0,
        )
        self.assertEqual(
            self.runner.invoke(
                self.app, ["task", "dispatch", "--task-id", "Task-1"]
            ).exit_code,
            0,
        )

        with get_db() as db:
            dup = Task(
                company_id=None,
                client_id=None,
                status=TaskStatus.MARKET,
                title="Task-1",
                required_prestige=1,
                reward_funds_cents=1000,
                reward_prestige_delta=0.1,
                skill_boost_pct=0.0,
                progress_milestone_pct=0,
                required_trust=0,
                market_slot=0,
            )
            db.add(dup)
            db.flush()
            db.add(
                TaskRequirement(
                    task_id=dup.id,
                    domain=Domain.RESEARCH,
                    required_qty=300,
                    completed_qty=0,
                )
            )

        assign_active = self.runner.invoke(
            self.app, ["task", "assign", "--task-id", "Task-1", "--employees", "Emp_2"]
        )
        self.assertEqual(assign_active.exit_code, 0, assign_active.output)

        cancel_active = self.runner.invoke(
            self.app,
            ["task", "cancel", "--task-id", "Task-1", "--reason", "duplicate check"],
        )
        self.assertEqual(cancel_active.exit_code, 0, cancel_active.output)

        # After cancelling the active Task-1, accept should still pick the MARKET copy.
        accept_market = self.runner.invoke(
            self.app, ["task", "accept", "--task-id", "Task-1"]
        )
        self.assertEqual(accept_market.exit_code, 0, accept_market.output)

    def test_invalid_status_still_reports_clear_error(self) -> None:
        res = self.runner.invoke(
            self.app,
            ["task", "cancel", "--task-id", "Task-5", "--reason", "wrong state"],
        )
        self.assertEqual(res.exit_code, 1)
        self.assertIn("cannot be cancelled (current: market)", res.output)

    def test_replacement_rng_stream_is_unchanged_with_custom_title(self) -> None:
        from yc_bench.config import get_world_config
        from yc_bench.services.generate_tasks import generate_replacement_task

        cfg = get_world_config()
        default_task = generate_replacement_task(
            run_seed=1,
            replenish_counter=1,
            replaced_prestige=1,
            replaced_client_index=0,
            cfg=cfg,
        )
        renamed_task = generate_replacement_task(
            run_seed=1,
            replenish_counter=1,
            replaced_prestige=1,
            replaced_client_index=0,
            cfg=cfg,
            title="Task-R0-1",
        )
        self.assertEqual(renamed_task.title, "Task-R0-1")
        self.assertEqual(renamed_task.requirements, default_task.requirements)
        self.assertEqual(
            renamed_task.reward_funds_cents, default_task.reward_funds_cents
        )
        self.assertEqual(
            renamed_task.reward_prestige_delta, default_task.reward_prestige_delta
        )
        self.assertEqual(renamed_task.skill_boost_pct, default_task.skill_boost_pct)
        self.assertEqual(renamed_task.required_trust, default_task.required_trust)


if __name__ == "__main__":
    unittest.main()
