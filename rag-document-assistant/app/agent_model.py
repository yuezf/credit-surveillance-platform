"""Configured Gemini/OpenAI-compatible tool-calling adapter; explicit opt-in."""

from app.agent_loop import ModelTurn


class ConfiguredInvestigationModel:
    _REQUEST_OPTIONS = {"tool_choice": "auto", "max_tokens": 2048}

    def __init__(self):
        from app.configure import LLM_MODEL
        from app.model_client import client
        self.model_name = LLM_MODEL
        self._client = client

    def trace_settings(self):
        # Do not infer omitted provider defaults such as temperature.
        return {**self._REQUEST_OPTIONS, "max_retries": 0,
                "request_timeout_cap_seconds": 30}

    def next_turn(self, messages, tools, *, timeout_seconds):
        from openai import APITimeoutError
        try:
            response = self._client.with_options(
                timeout=timeout_seconds, max_retries=0,
            ).chat.completions.create(
                model=self.model_name, messages=messages, tools=tools,
                **self._REQUEST_OPTIONS,
            )
        except APITimeoutError as exc:
            raise TimeoutError("Model request timed out") from exc
        if not response.choices or response.choices[0].finish_reason == "length":
            raise ValueError("Model response is empty or truncated")
        return ModelTurn(
            message=response.choices[0].message.model_dump(exclude_none=True),
            usage=response.usage.model_dump(exclude_none=True) if response.usage else None,
        )
