import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from yc_bench.agent.runtime.litellm_runtime import LiteLLMRuntime
from yc_bench.agent.runtime.schemas import RuntimeSettings, RuntimeTurnRequest

NO_ACTIVE_TASKS = {
    "error": "No active tasks. Accept and dispatch a task before calling sim resume."
}


def resume_output(**fields):
    payload = {
        "ok": True,
        "wake_events": [],
        "bankrupt": False,
        "horizon_reached": False,
        "terminal_reason": None,
    }
    payload.update(fields)
    return payload


def command_result(payload, exit_code=0):
    return {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "stdout": json.dumps(payload),
        "stderr": "",
        "sim_time": None,
        "command": "yc-bench sim resume",
    }


def fake_llm_response(commands):
    tool_calls = [
        SimpleNamespace(
            id=f"call_{i}",
            function=SimpleNamespace(
                name="run_command", arguments=json.dumps({"command": cmd})
            ),
        )
        for i, cmd in enumerate(commands)
    ]
    message = SimpleNamespace(content="", tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def run_turn_with(results):
    """Run one turn where the model calls `sim resume` once per result."""
    outputs = iter(results)
    runtime = LiteLLMRuntime(
        RuntimeSettings(model="test/model", temperature=0.0, top_p=1.0),
        command_executor=lambda command: next(outputs),
    )
    response = fake_llm_response(["yc-bench sim resume"] * len(results))
    with patch("litellm.completion", return_value=response):
        return runtime.run_turn(RuntimeTurnRequest(session_id="s", user_input="go"))


class TestResumePayloadWithSeveralResumesInOneTurn(unittest.TestCase):
    def test_failed_resume_does_not_erase_earlier_bankruptcy(self):
        result = run_turn_with(
            [
                command_result(
                    resume_output(bankrupt=True, terminal_reason="bankruptcy")
                ),
                command_result(NO_ACTIVE_TASKS, exit_code=1),
            ]
        )
        self.assertEqual(result.resume_payload["terminal_reason"], "bankruptcy")

    def test_failed_resume_does_not_erase_wake_events(self):
        completed = {"type": "task_completed", "task_id": "Task-8", "success": True}
        result = run_turn_with(
            [
                command_result(resume_output(wake_events=[completed])),
                command_result(NO_ACTIVE_TASKS, exit_code=1),
            ]
        )
        self.assertEqual(result.resume_payload["wake_events"], [completed])

    def test_later_resume_does_not_replace_terminal_payload(self):
        result = run_turn_with(
            [
                command_result(
                    resume_output(bankrupt=True, terminal_reason="bankruptcy")
                ),
                command_result(resume_output()),
            ]
        )
        self.assertEqual(result.resume_payload["terminal_reason"], "bankruptcy")

    def test_only_failed_resume_does_not_count_as_checkpoint(self):
        result = run_turn_with([command_result(NO_ACTIVE_TASKS, exit_code=1)])
        self.assertIsNone(result.resume_payload)
        self.assertFalse(result.checkpoint_advanced)


if __name__ == "__main__":
    unittest.main()
