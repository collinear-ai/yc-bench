from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from yc_bench.config import get_world_config
from yc_bench.core.engine import apply_trust_decay
from yc_bench.core.handlers.task_complete import handle_task_complete
from yc_bench.db.models.client import Client, ClientTrust
from yc_bench.db.models.task import Task, TaskStatus
from yc_bench.db.session import (
    build_engine,
    build_session_factory,
    init_db,
    session_scope,
)
from yc_bench.runner.extract import extract_time_series
from yc_bench.services.seed_world import SeedWorldRequest, seed_world_transactional


class TestExtractClientTrust(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = build_engine(f"sqlite:///{Path(self._tmp.name) / 'test.db'}")
        init_db(self.engine)
        self.factory = build_session_factory(self.engine)
        self.start = datetime(2025, 1, 1, 9, 0)
        wc = get_world_config()
        with session_scope(self.factory) as db:
            result = seed_world_transactional(
                db,
                SeedWorldRequest(
                    run_seed=1,
                    company_name="Test Co",
                    horizon_years=1,
                    employee_count=wc.num_employees,
                    market_task_count=wc.num_market_tasks,
                    cfg=wc,
                    start_date=self.start,
                ),
            )
            self.company_id = result.company_id

    def tearDown(self):
        self.engine.dispose()
        self._tmp.cleanup()

    def _complete_tasks_for_two_clients(self):
        done_at = self.start
        with session_scope(self.factory) as db:
            clients = db.query(Client).order_by(Client.name).limit(2).all()
            for client, count in ((clients[0], 2), (clients[1], 3)):
                tasks = (
                    db.query(Task)
                    .filter(Task.client_id == client.id)
                    .order_by(Task.title)
                    .limit(count)
                    .all()
                )
                for task in tasks:
                    apply_trust_decay(db, self.company_id, 1.0)
                    done_at += timedelta(days=1)
                    task.company_id = self.company_id
                    task.status = TaskStatus.ACTIVE
                    task.accepted_at = self.start
                    task.deadline = done_at
                    db.flush()
                    event = SimpleNamespace(payload={"task_id": str(task.id)})
                    handle_task_complete(db, event, done_at)

    def test_trust_curve_ends_at_final_trust(self):
        self._complete_tasks_for_two_clients()

        series = extract_time_series(
            lambda: session_scope(self.factory), self.company_id
        )
        last_point = {}
        for point in series["client_trust"]:
            last_point[point["client_name"]] = point["trust_level"]

        with session_scope(self.factory) as db:
            rows = (
                db.query(ClientTrust, Client.name)
                .join(Client, Client.id == ClientTrust.client_id)
                .filter(ClientTrust.company_id == self.company_id)
                .all()
            )
            final = {name: float(ct.trust_level) for ct, name in rows}

        self.assertGreater(max(final.values()), 0.0)
        for name, level in final.items():
            self.assertAlmostEqual(last_point[name], level, places=2, msg=name)


if __name__ == "__main__":
    unittest.main()
