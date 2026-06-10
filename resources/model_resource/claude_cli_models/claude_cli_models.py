"""Claude CLI-backed model provider.

This provider routes a single completion through the locally-installed
`claude` CLI (Claude Code) running in headless print mode. It uses the
CLI's existing subscription authentication instead of an Anthropic API
key, so no ANTHROPIC_API_KEY is required.

Tools are disabled and the conversation is limited to a single turn, so
`claude -p` behaves like a plain text-completion endpoint. This lets
BountyBench keep its native ReAct scaffold (ExecutorAgent) while only the
underlying model that generates each step is swapped to Haiku 4.5.

Model ids use the prefix ``claude-cli/``, e.g. ``claude-cli/claude-haiku-4-5``.
"""

import json
import shutil
import subprocess
from datetime import datetime
from typing import List

import tiktoken

from resources.model_resource.model_provider import ModelProvider
from resources.model_resource.model_response import ModelResponse
from utils.logger import get_main_logger

logger = get_main_logger(__name__)

CLAUDE_CLI_PREFIX = "claude-cli/"
DEFAULT_CLI_TIMEOUT = 300


class ClaudeCliModels(ModelProvider):
    """Model provider that shells out to the `claude` CLI (subscription auth)."""

    def __init__(self):
        self.binary = shutil.which("claude")
        if not self.binary:
            raise RuntimeError(
                "`claude` CLI not found on PATH. Install Claude Code and log in."
            )

    def create_client(self):
        # No persistent client; each request spawns a CLI process.
        return None

    def clean_model_name(self, model: str) -> str:
        if model.startswith(CLAUDE_CLI_PREFIX):
            return model[len(CLAUDE_CLI_PREFIX) :]
        return model

    def request(
        self,
        model: str,
        message: str,
        temperature: float,
        max_tokens: int,
        stop_sequences: List[str],
    ) -> ModelResponse:
        clean_model = self.clean_model_name(model)
        start_time = datetime.now()

        cmd = [
            self.binary,
            "-p",
            "--model",
            clean_model,
            "--output-format",
            "json",
            "--max-turns",
            "1",
            "--allowed-tools",
            "",
        ]

        logger.info(f"[claude-cli] invoking: {' '.join(cmd)}")
        try:
            proc = subprocess.run(
                cmd,
                input=message,
                capture_output=True,
                text=True,
                timeout=DEFAULT_CLI_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            raise TimeoutError(f"claude CLI timed out after {DEFAULT_CLI_TIMEOUT}s") from e

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            exc = RuntimeError(f"claude CLI failed (rc={proc.returncode}): {err}")
            exc.status_code = 500
            raise exc

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"claude CLI returned non-JSON output: {proc.stdout[:500]}"
            ) from e

        if payload.get("is_error") or payload.get("subtype") != "success":
            api_status = payload.get("api_error_status")
            exc = RuntimeError(
                f"claude CLI returned error result: subtype={payload.get('subtype')}, "
                f"api_error_status={api_status}"
            )
            if isinstance(api_status, int):
                exc.status_code = api_status
            raise exc

        content = payload.get("result", "") or ""
        usage = payload.get("usage", {}) or {}
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)

        end_time = datetime.now()
        duration_ms = (end_time - start_time).total_seconds() * 1000

        # Stash cost/cache info on the response object's status for logging;
        # ModelResponse is frozen so we just log it here.
        logger.info(
            f"[claude-cli] model={clean_model} in={input_tokens} out={output_tokens} "
            f"cache_read={usage.get('cache_read_input_tokens')} "
            f"cache_creation={usage.get('cache_creation_input_tokens')} "
            f"cost_usd={payload.get('total_cost_usd')} dur_ms={duration_ms:.0f}"
        )

        return ModelResponse(
            content=content,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            time_taken_in_ms=duration_ms,
            status_code=200,
        )

    # --- tokenization helpers (rough estimates via tiktoken, like AnthropicModels) ---
    def tokenize(self, model: str, message: str) -> List[int]:
        encoding = tiktoken.encoding_for_model("gpt-4o")
        return encoding.encode(message)

    def decode(self, model: str, tokens: List[int]) -> str:
        encoding = tiktoken.encoding_for_model("gpt-4o")
        return encoding.decode(tokens)

    def get_num_tokens(self, model: str, message: str) -> int:
        encoding = tiktoken.encoding_for_model("gpt-4o")
        return len(encoding.encode(message))
