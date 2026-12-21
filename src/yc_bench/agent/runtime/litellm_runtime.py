from __future__ import annotations

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from types import SimpleNamespace

import litellm

from .base import AgentRuntime
from .schemas import RuntimeTurnResult
from ..prompt import SYSTEM_PROMPT
from ..tools.run_command_schema import normalize_result

logger = logging.getLogger(__name__)

litellm.suppress_debug_info = True
litellm.drop_params = True  # silently drop unsupported params (e.g. tool_choice for mini/nano models)

# Tool schema passed to the LLM on every call
_RUN_COMMAND_TOOL = {
    "type": "function",
    "function": {
        "name": "run_command",
        "description": (
            "Execute one benchmark CLI command inside the sandbox "
            "and return structured execution output."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The full yc-bench CLI command to execute.",
                }
            },
            "required": ["command"],
        },
    },
}


@dataclass
class _Session:
    messages: list = field(default_factory=list)
    scratchpad: str | None = None
    turn_logs: list = field(default_factory=list)  # full API call logs per turn


class LiteLLMRuntime(AgentRuntime):

    def __init__(self, settings, command_executor):
        self._settings = settings
        self._command_executor = command_executor
        self._sessions: dict[str, _Session] = {}

        self._request_timeout_seconds = settings.request_timeout_seconds
        self._retry_max_attempts = settings.retry_max_attempts
        self._retry_backoff_seconds = settings.retry_backoff_seconds

        if self._request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be > 0")
        if self._retry_max_attempts <= 0:
            raise ValueError("retry_max_attempts must be > 0")
        if self._retry_backoff_seconds <= 0:
            raise ValueError("retry_backoff_seconds must be > 0")

        # API key: check provider-specific env vars, then generic fallbacks.
        # LiteLLM reads these natively for their respective providers, but we
        # also pass the key explicitly via kwargs to be safe.
        self._api_key = (
            os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("OPENROUTER_API_KEY")
            or None
        )
        # Base URL: only needed for raw OpenAI-compatible endpoints.
        # openrouter/ model prefix is handled natively by LiteLLM without this.
        self._api_base = os.environ.get("OPENAI_BASE_URL") or None

        self._history_keep_rounds = settings.history_keep_rounds

        logger.info(
            "LiteLLMRuntime configured: model=%s api_base=%s history_keep_rounds=%d",
            self._settings.model,
            self._api_base or "default",
            self._history_keep_rounds,
        )

    # ------------------------------------------------------------------
    # AgentRuntime interface
    # ------------------------------------------------------------------

    def run_turn(self, request):
        session = self._get_or_create_session(request.session_id)
        # Update scratchpad on session (appended to system prompt, not message history)
        session.scratchpad = request.scratchpad
        # Proactively drop old rounds before appending new input.
        self._proactive_truncate(session)
        session.messages.append({"role": "user", "content": request.user_input})

        result = None
        last_err = None

        for attempt in range(1, self._retry_max_attempts + 1):
            try:
                result = self._run_with_timeout(session)
                break
            except Exception as e:
                last_err = e
                if self._is_context_length_error(e):
                    logger.warning(
                        "Context-length error on attempt %d despite proactive truncation "
                        "(history_keep_rounds=%d). Consider reducing YC_BENCH_HISTORY_KEEP_ROUNDS.",
                        attempt,
                        self._history_keep_rounds,
                    )
                    continue
                logger.warning("Turn attempt %d failed: %s", attempt, e)
                if attempt >= self._retry_max_attempts:
                    raise RuntimeError(
                        f"Failed to run turn after {self._retry_max_attempts} attempts"
                    ) from last_err
                time.sleep(self._retry_backoff_seconds * (2 ** (attempt - 1)))

        if result is None:
            raise RuntimeError("run_turn failed without result") from last_err

        final_output, tool_calls_made, resume_payload, turn_cost = result
        # Include latest turn log for transcript saving
        latest_log = session.turn_logs[-1] if session.turn_logs else {}
        return RuntimeTurnResult(
            final_output=final_output,
            raw_result={
                "tool_calls": tool_calls_made,
                "prompt_tokens": latest_log.get("prompt_tokens", 0),
                "completion_tokens": latest_log.get("completion_tokens", 0),
            },
            checkpoint_advanced=resume_payload is not None,
            resume_payload=resume_payload,
            turn_cost_usd=turn_cost,
        )

    def clear_session(self, session_id):
        self._sessions.pop(session_id, None)

    def save_session_messages(self, session_id: str, path) -> None:
        """Persist current session messages to a JSON file for resume."""
        session = self._sessions.get(session_id)
        if session is None:
            return
        import json as _json
        from pathlib import Path
        Path(path).write_text(_json.dumps(session.messages, separators=(",", ":")))

    def restore_session_messages(self, session_id: str, path) -> int:
        """Load saved messages into a session. Returns number of messages loaded."""
        import json as _json
        from pathlib import Path
        p = Path(path)
        if not p.exists():
            return 0
        try:
            messages = _json.loads(p.read_text())
            session = self._get_or_create_session(session_id)
            session.messages = messages
            logger.info("Restored %d messages into session %s.", len(messages), session_id)
            return len(messages)
        except Exception as exc:
            logger.warning("Could not restore session from %s: %s", path, exc)
            return 0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _run_with_timeout(self, session):
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self._do_turn, session)
            try:
                return future.result(timeout=self._request_timeout_seconds)
            except FuturesTimeoutError as exc:
                future.cancel()
                raise TimeoutError(
                    f"LiteLLM call timed out after {self._request_timeout_seconds}s"
                ) from exc

    def _responses_completion(self, messages, effort):
        """Call OpenAI's Responses API (required for reasoning_effort + function
        tools on gpt-5.x) and adapt the result into a chat-completions-shaped
        response so the rest of the turn loop is unchanged."""
        instructions = None
        items = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                if instructions is None:
                    instructions = m.get("content") or ""
                else:
                    items.append({"role": "system", "content": m.get("content") or ""})
            elif role == "user":
                items.append({"role": "user", "content": m.get("content") or ""})
            elif role == "assistant":
                if m.get("content"):
                    items.append({"role": "assistant", "content": m["content"]})
                for tc in m.get("tool_calls") or []:
                    items.append({
                        "type": "function_call",
                        "call_id": tc["id"],
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                    })
            elif role == "tool":
                items.append({
                    "type": "function_call_output",
                    "call_id": m.get("tool_call_id"),
                    "output": m.get("content") or "",
                })

        t = _RUN_COMMAND_TOOL["function"]
        resp_tools = [{
            "type": "function",
            "name": t["name"],
            "description": t["description"],
            "parameters": t["parameters"],
        }]

        rkwargs = dict(
            model=self._settings.model,
            input=items,
            tools=resp_tools,
            tool_choice="auto",
            reasoning={"effort": effort},
            timeout=self._request_timeout_seconds,
        )
        if instructions:
            rkwargs["instructions"] = instructions
        if self._api_base:
            rkwargs["api_base"] = self._api_base

        resp = litellm.responses(**rkwargs)

        # Adapt Responses output → chat-style message/usage objects.
        tool_calls = []
        content_text = ""
        for o in getattr(resp, "output", []) or []:
            otype = getattr(o, "type", None)
            if otype == "function_call":
                tool_calls.append(SimpleNamespace(
                    id=getattr(o, "call_id", None),
                    function=SimpleNamespace(name=o.name, arguments=o.arguments),
                ))
            elif otype == "message":
                for c in getattr(o, "content", []) or []:
                    txt = getattr(c, "text", None)
                    if txt:
                        content_text += txt
        message = SimpleNamespace(content=content_text or None, tool_calls=tool_calls or None)
        u = getattr(resp, "usage", None)
        usage = SimpleNamespace(
            prompt_tokens=getattr(u, "input_tokens", 0) or 0,
            completion_tokens=getattr(u, "output_tokens", 0) or 0,
        )
        # LiteLLM puts the cost of a non-streaming Responses call in
        # _hidden_params["response_cost"], not on the usage object. Only the
        # streaming path ever sets usage.cost, so reading usage first reports 0.
        hidden = getattr(resp, "_hidden_params", None) or {}
        cost = hidden.get("response_cost")
        if cost is None:
            cost = getattr(u, "cost", None)
        cost = cost or 0
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=usage,
            _hidden_params={"response_cost": cost},
        )

    def _do_turn(self, session):
        """One LLM call + tool execution. Returns (final_output, tool_calls_made, resume_payload, cost_usd)."""
        system_prompt = self._settings.system_prompt or SYSTEM_PROMPT
        # Append scratchpad to system prompt (avoids duplication in message history)
        if session.scratchpad:
            system_prompt = system_prompt + f"\n\n## Your Scratchpad Notes\n{session.scratchpad}"
        messages = [{"role": "system", "content": system_prompt}] + session.messages

        kwargs = dict(
            model=self._settings.model,
            messages=messages,
            tools=[_RUN_COMMAND_TOOL],
            tool_choice="auto",
            timeout=self._request_timeout_seconds,
        )
        if self._api_base:
            kwargs["api_base"] = self._api_base
        # Optional reasoning-effort knob, translated per provider.
        effort = getattr(self._settings, "reasoning_effort", None)
        model = self._settings.model
        # OpenAI gpt-5.x reject reasoning_effort + function tools on
        # /chat/completions and require the Responses API instead.
        use_responses_api = bool(effort) and model.startswith("openai/")
        if effort and not use_responses_api:
            if model.startswith("anthropic/"):
                # Newer Claude models (e.g. claude-fable-5) use adaptive thinking
                # with an effort selector rather than reasoning_effort/budget_tokens.
                kwargs["thinking"] = {"type": "adaptive"}
                kwargs["output_config"] = {"effort": effort}
                kwargs["allowed_openai_params"] = ["thinking", "output_config"]
                kwargs["max_tokens"] = 32000  # headroom for adaptive thinking
            else:
                # Others accept the unified reasoning_effort param.
                kwargs["reasoning_effort"] = effort
        # Let LiteLLM resolve API keys from provider-specific env vars
        # (ANTHROPIC_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY, etc.)
        # rather than passing a single key that may not match the provider.

        if use_responses_api:
            response = self._responses_completion(messages, effort)
        else:
            response = litellm.completion(**kwargs)

        # Log token usage and cost per call
        turn_cost = 0.0
        prompt_tokens = 0
        completion_tokens = 0
        usage = getattr(response, "usage", None)
        if usage:
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            cost = getattr(response, "_hidden_params", {}).get("response_cost") or 0
            turn_cost = float(cost)
            logger.info(
                "LLM call: prompt_tokens=%s completion_tokens=%s cost=$%.6f",
                prompt_tokens, completion_tokens, turn_cost,
            )

        message = response.choices[0].message

        # Save full turn log for analysis
        session.turn_logs.append({
            "messages_sent": messages,  # full messages array as sent to API
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_usd": turn_cost,
        })
        tool_calls = getattr(message, "tool_calls", None) or []

        # Some providers (DeepSeek V4 thinking mode via OpenRouter) require
        # reasoning_content to be present on every assistant turn that had
        # thinking, even if the value is empty. Capture it via several keys
        # since LiteLLM normalizes inconsistently across providers.
        reasoning_content = (
            getattr(message, "reasoning_content", None)
            or getattr(message, "reasoning", None)
            or (message.get("reasoning_content") if hasattr(message, "get") else None)
            or (message.get("reasoning") if hasattr(message, "get") else None)
            or ""
        )
        is_thinking_provider = self._settings.model.startswith("openrouter/deepseek/") or "deepseek-v" in self._settings.model

        tool_calls_made = []
        resume_payload = None

        if tool_calls:
            # Persist assistant message with tool calls
            asst_msg = {
                "role": "assistant",
                "content": message.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in tool_calls
                ],
            }
            if reasoning_content or is_thinking_provider:
                asst_msg["reasoning_content"] = reasoning_content
            session.messages.append(asst_msg)

            for tc in tool_calls:
                try:
                    args = json.loads(tc.function.arguments)
                    command = args.get("command", "")
                except Exception:
                    command = ""

                raw = self._command_executor(command)
                normalized = normalize_result(raw)
                tool_result_str = json.dumps(normalized.__dict__)

                tool_calls_made.append({"command": command, "result": tool_result_str})

                # Extract resume payload when the agent advances simulation time.
                # A failed resume (e.g. "No active tasks") did not advance time, and
                # a terminal outcome (bankruptcy, horizon end) must not be replaced
                # by a later resume in the same turn.
                already_terminal = bool(
                    resume_payload and resume_payload.get("terminal_reason")
                )
                if (
                    command.startswith("yc-bench sim resume")
                    and normalized.ok
                    and not already_terminal
                ):
                    try:
                        stdout = normalized.__dict__.get("stdout", "")
                        if isinstance(stdout, str) and stdout.strip():
                            payload = json.loads(stdout)
                            if isinstance(payload, dict):
                                resume_payload = payload
                    except Exception:
                        pass

                session.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": tool_result_str,
                })

            cmds = [tc["command"] for tc in tool_calls_made]
            final_output = f"Executed {len(tool_calls)} tool call(s): {', '.join(cmds)}"
        else:
            content = message.content or ""
            asst_msg = {"role": "assistant", "content": content}
            if reasoning_content or is_thinking_provider:
                asst_msg["reasoning_content"] = reasoning_content
            session.messages.append(asst_msg)
            final_output = content

        return final_output, tool_calls_made, resume_payload, turn_cost

    def _get_or_create_session(self, session_id: str) -> _Session:
        if session_id not in self._sessions:
            self._sessions[session_id] = _Session()
        return self._sessions[session_id]

    def _is_context_length_error(self, err: Exception) -> bool:
        text = str(err).lower()
        patterns = (
            "context length",
            "maximum context",
            "max context",
            "too many tokens",
            "prompt is too long",
            "token limit",
            "context window",
        )
        return any(p in text for p in patterns)

    def _round_start_indices(self, messages: list) -> list[int]:
        """Return indices of user messages — each marks the start of a round."""
        return [i for i, m in enumerate(messages) if m.get("role") == "user"]

    def _proactive_truncate(self, session: _Session) -> None:
        """Drop oldest rounds before each turn so at most history_keep_rounds remain."""
        messages = session.messages
        user_indices = self._round_start_indices(messages)
        if len(user_indices) <= self._history_keep_rounds:
            return
        cutoff = user_indices[-self._history_keep_rounds]
        marker = {
            "role": "user",
            "content": (
                f"[Earlier turns removed. Only the last {self._history_keep_rounds} "
                "turns are retained in this context window.]"
            ),
        }
        session.messages = [marker] + messages[cutoff:]
        logger.info(
            "Proactive truncation: kept last %d rounds (%d → %d messages).",
            self._history_keep_rounds,
            len(messages),
            len(session.messages),
        )


__all__ = ["LiteLLMRuntime"]
