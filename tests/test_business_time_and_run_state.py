from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import Decimal
import unittest

from yc_bench.agent.loop import run_agent_loop
from yc_bench.agent.run_state import RunState, TerminalReason
from yc_bench.agent.runtime.base import AgentRuntime
from yc_bench.agent.runtime.schemas import RuntimeTurnResult
from yc_bench.config import get_world_config
from yc_bench.core.business_time import (
    DEFAULT_CALENDAR,
    BusinessCalendar,
    add_business_hours,
    business_hours_between,
    iter_monthly_payroll_boundaries,
)
from yc_bench.core.engine import advance_time
from yc_bench.db.models.company import Company
from yc_bench.db.models.scratchpad import Scratchpad
from yc_bench.db.models.sim_state import SimState
from yc_bench.db.session import (
    build_engine,
    build_session_factory,
    init_db,
    session_scope,
)
from yc_bench.services.seed_world import SeedWorldRequest, seed_world_transactional


class TestBusinessHoursBetween(unittest.TestCase):
    def test_roundtrip_with_add_business_hours_across_midnights_and_weekends(self):
        cases = [
            (datetime(2025, 1, 6, 9, 0), Decimal("10")),  # Mon -> Tue
            (datetime(2025, 1, 10, 14, 0), Decimal("8")),  # Fri -> Mon
            (datetime(2025, 1, 6, 9, 0), Decimal("90")),  # 2 full workweeks
        ]
        for start, hours in cases:
            end = add_business_hours(start, hours, DEFAULT_CALENDAR)
            self.assertEqual(
                business_hours_between(start, end, DEFAULT_CALENDAR),
                hours,
                f"Mismatch for start={start}, hours={hours}, end={end}",
            )

    def test_overnight_and_weekend_yield_zero_business_hours(self):
        # Mon 18:00 -> Tue 09:00
        self.assertEqual(
            business_hours_between(
                datetime(2025, 1, 6, 18, 0),
                datetime(2025, 1, 7, 9, 0),
                DEFAULT_CALENDAR,
            ),
            Decimal("0"),
        )
        # Fri 18:00 -> Mon 09:00
        self.assertEqual(
            business_hours_between(
                datetime(2025, 1, 10, 18, 0),
                datetime(2025, 1, 13, 9, 0),
                DEFAULT_CALENDAR,
            ),
            Decimal("0"),
        )

    def test_full_weekday_counts_nine_hours(self):
        self.assertEqual(
            business_hours_between(
                datetime(2025, 1, 6, 0, 0),
                datetime(2025, 1, 7, 0, 0),
                DEFAULT_CALENDAR,
            ),
            Decimal("9"),
        )

    def test_timezone_aware_and_custom_calendar(self):
        cal = BusinessCalendar(workday_start=time(8, 30), workday_end=time(17, 0))
        t0 = datetime(2025, 1, 6, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2025, 1, 7, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(business_hours_between(t0, t1, cal), Decimal("8.5"))


class TestIterMonthlyPayrollBoundaries(unittest.TestCase):
    def test_includes_weekday_first_of_month_at_exact_end(self):
        # 2025-04-01 is Tuesday
        boundaries = iter_monthly_payroll_boundaries(
            datetime(2025, 3, 15, 10, 0, tzinfo=timezone.utc),
            datetime(2025, 4, 1, 9, 0, tzinfo=timezone.utc),
            DEFAULT_CALENDAR,
        )
        self.assertEqual(
            boundaries, [datetime(2025, 4, 1, 9, 0, tzinfo=timezone.utc)]
        )

    def test_one_year_default_horizon_has_twelve_payrolls(self):
        # 2025-01-01 (Wed) -> 2026-01-01 (Thu)
        start = datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc)
        end = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
        boundaries = iter_monthly_payroll_boundaries(start, end, DEFAULT_CALENDAR)
        self.assertEqual(len(boundaries), 12)
        self.assertEqual(boundaries[-1], end)

    def test_weekend_first_of_month_fires_on_first_business_day(self):
        # 2025-02-01 is Saturday; first business day is Mon 2025-02-03 09:00
        start = datetime(2025, 1, 15, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(
            iter_monthly_payroll_boundaries(
                start,
                datetime(2025, 2, 1, 9, 0, tzinfo=timezone.utc),
                DEFAULT_CALENDAR,
            ),
            [],
        )
        self.assertEqual(
            iter_monthly_payroll_boundaries(
                start,
                datetime(2025, 2, 3, 9, 0, tzinfo=timezone.utc),
                DEFAULT_CALENDAR,
            ),
            [datetime(2025, 2, 3, 9, 0, tzinfo=timezone.utc)],
        )

    def test_does_not_repeat_boundary_equal_to_start(self):
        self.assertEqual(
            iter_monthly_payroll_boundaries(
                datetime(2025, 4, 1, 9, 0, tzinfo=timezone.utc),
                datetime(2025, 4, 2, 9, 0, tzinfo=timezone.utc),
                DEFAULT_CALENDAR,
            ),
            [],
        )

    def test_advance_time_applies_payroll_landing_on_weekday_first_of_month(self):
        engine = build_engine("sqlite:///:memory:")
        init_db(engine)
        sf = build_session_factory(engine)
        try:
            start_dt = datetime(2025, 3, 15, 10, 0)
            target_dt = datetime(2025, 4, 1, 9, 0)
            horizon_end = datetime(2026, 3, 15, 10, 0)

            with session_scope(sf) as db:
                seeded = seed_world_transactional(
                    db,
                    SeedWorldRequest(
                        run_seed=1,
                        company_name="TestCo",
                        horizon_years=1,
                        employee_count=2,
                        market_task_count=4,
                        cfg=get_world_config(),
                        start_date=start_dt,
                    ),
                )
                db.add(
                    SimState(
                        company_id=seeded.company_id,
                        sim_time=start_dt,
                        run_seed=1,
                        horizon_end=horizon_end,
                        replenish_counter=0,
                    )
                )
                db.flush()
                company_id = seeded.company_id
                funds_before = (
                    db.query(Company).filter(Company.id == company_id).one().funds_cents
                )

            with session_scope(sf) as db:
                res = advance_time(db, company_id, target_dt)
                funds_after = (
                    db.query(Company).filter(Company.id == company_id).one().funds_cents
                )

            self.assertEqual(res.payrolls_applied, 1)
            self.assertLess(funds_after, funds_before)
        finally:
            engine.dispose()


class TestRunStateSummaryNonMutating(unittest.TestCase):
    def test_multi_episode_summary_preserves_full_rollout_transcripts(self):
        state = RunState(
            session_id="sess-1", seed=1, model="test-model", horizon_years=1
        )

        state.start()
        state.record_turn("ep1 input", "ep1 output", commands_executed=["cmd1"])
        state.mark_terminal(TerminalReason.BANKRUPTCY, "bankruptcy")
        state.finish_episode()

        state.reset_for_new_episode()
        state.start()
        state.record_turn("ep2 input", "ep2 output", commands_executed=["cmd2"])
        state.mark_terminal(TerminalReason.HORIZON_END, "horizon_end")
        state.finish_episode()

        # Mirrors runner/main.py: full_rollout() -> summary() -> write rollout
        rollout = state.full_rollout()
        summary = state.summary()

        self.assertEqual(len(summary["episodes"]), 2)
        for ep in summary["episodes"]:
            self.assertNotIn("transcript", ep)

        self.assertEqual(len(rollout["episodes"]), 2)
        self.assertEqual(len(rollout["episodes"][0]["transcript"]), 1)
        self.assertEqual(
            rollout["episodes"][0]["transcript"][0]["agent_output"], "ep1 output"
        )
        self.assertEqual(len(rollout["episodes"][1]["transcript"]), 1)
        self.assertEqual(
            rollout["episodes"][1]["transcript"][0]["agent_output"], "ep2 output"
        )

        # Subsequent full_rollout() calls should still retain transcripts as well
        rollout_again = state.full_rollout()
        self.assertEqual(len(rollout_again["episodes"][0]["transcript"]), 1)
        self.assertEqual(len(rollout_again["episodes"][1]["transcript"]), 1)

    def test_single_episode_summary_preserves_full_rollout_transcript(self):
        state = RunState(
            session_id="sess-2", seed=1, model="test-model", horizon_years=1
        )
        state.start()
        state.record_turn("turn 1", "output 1")
        state.mark_terminal(TerminalReason.HORIZON_END, "horizon_end")

        rollout = state.full_rollout()
        summary = state.summary()

        self.assertNotIn("transcript", summary)
        self.assertIn("transcript", rollout)
        self.assertEqual(len(rollout["transcript"]), 1)


class _StubScratchpadRuntime(AgentRuntime):
    def __init__(self, db_factory, company_id):
        self._db_factory = db_factory
        self._company_id = company_id
        self.seen_scratchpads: list[str | None] = []
        self._turn = 0

    def _write_scratchpad(self, content: str) -> None:
        with self._db_factory() as db:
            row = (
                db.query(Scratchpad)
                .filter(Scratchpad.company_id == self._company_id)
                .one_or_none()
            )
            if row is None:
                db.add(Scratchpad(company_id=self._company_id, content=content))
            else:
                row.content = content

    def run_turn(self, request):
        self._turn += 1
        self.seen_scratchpads.append(request.scratchpad)

        if self._turn == 1:
            # Write scratchpad and advance simulation via sim resume
            self._write_scratchpad("note from turn 1")
            return RuntimeTurnResult(
                final_output="turn 1 done",
                raw_result={"tool_calls": []},
                checkpoint_advanced=True,
                resume_payload={"wake_events": [], "terminal_reason": None},
            )
        if self._turn == 2:
            # Update scratchpad and advance simulation via sim resume again
            self._write_scratchpad("note from turn 2")
            return RuntimeTurnResult(
                final_output="turn 2 done",
                raw_result={"tool_calls": []},
                checkpoint_advanced=True,
                resume_payload={"wake_events": [], "terminal_reason": None},
            )
        return RuntimeTurnResult(
            final_output="turn 3 done",
            raw_result={"tool_calls": []},
            checkpoint_advanced=True,
            resume_payload={"wake_events": [], "terminal_reason": "horizon_end"},
        )

    def clear_session(self, session_id):
        pass


class TestAgentLoopScratchpadRefresh(unittest.TestCase):
    def test_scratchpad_refreshed_on_turns_following_sim_resume(self):
        engine = build_engine("sqlite:///:memory:")
        init_db(engine)
        sf = build_session_factory(engine)
        db_factory = lambda: session_scope(sf)
        try:
            start_dt = datetime(2025, 1, 1, 9, 0, tzinfo=timezone.utc)
            horizon_end = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

            with db_factory() as db:
                seeded = seed_world_transactional(
                    db,
                    SeedWorldRequest(
                        run_seed=1,
                        company_name="LoopTestCo",
                        horizon_years=1,
                        employee_count=2,
                        market_task_count=4,
                        cfg=get_world_config(),
                        start_date=start_dt,
                    ),
                )
                db.add(
                    SimState(
                        company_id=seeded.company_id,
                        sim_time=start_dt,
                        run_seed=1,
                        horizon_end=horizon_end,
                        replenish_counter=0,
                    )
                )
                db.flush()
                company_id = seeded.company_id

            runtime = _StubScratchpadRuntime(db_factory, company_id)
            run_state = RunState(
                session_id="loop-test", seed=1, model="stub", horizon_years=1
            )
            run_agent_loop(
                runtime=runtime,
                db_factory=db_factory,
                company_id=company_id,
                run_state=run_state,
                max_turns=5,
            )

            self.assertEqual(
                runtime.seen_scratchpads,
                [None, "note from turn 1", "note from turn 2"],
            )
            self.assertEqual(run_state.terminal_reason, TerminalReason.HORIZON_END)
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
