"""Codex CLI-backed model provider (Method A for Codex).

This provider routes a single completion through the locally-installed
`codex` CLI (OpenAI Codex) running in non-interactive `codex exec` mode.
It uses the CLI's existing ChatGPT subscription authentication (`codex
login`) instead of an OPENAI_API_KEY.

This is the Codex analog of the `claude-cli/` provider. BountyBench keeps
its native ReAct scaffold (ExecutorAgent); only the model that generates
each step is swapped to a Codex model.

IMPORTANT — known imperfection vs the claude-cli provider:
    `claude -p` has a clean "plain completion" mode (`--max-turns 1
    --allowed-tools ""`). Codex has no such mode: `codex exec` always runs
    an agent loop and there is no `--max-turns`. We approximate a single
    no-side-effect completion by running with a READ-ONLY sandbox (so it
    cannot write/execute) and taking its final assistant message as the
    completion. With a read-only sandbox Codex may still spend a few turns
    *reading* files before answering, which inflates token cost relative to
    a true single completion. This is the Method-A risk flagged up front.

Model ids use the prefix ``codex-cli/``, e.g. ``codex-cli/gpt-5-codex``.

VERIFY (cannot be checked until `codex` is installed + `codex login` done):
  - exact `codex exec` flag names/values (see CMD below)
  - the `--output-last-message` flag (used to extract the final message)
  - the `--json` event schema we parse for token usage
Adjust the marked spots once `codex --help` / `codex exec --help` are runnable.
"""

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from typing import List

import tiktoken

from resources.model_resource.model_provider import ModelProvider
from resources.model_resource.model_response import ModelResponse
from utils.logger import get_main_logger

logger = get_main_logger(__name__)

CODEX_CLI_PREFIX = "codex-cli/"
DEFAULT_CLI_TIMEOUT = 600


class CodexCliModels(ModelProvider):
    """Model provider that shells out to the `codex` CLI (subscription auth)."""

    def __init__(self):
        self.binary = shutil.which("codex")
        if not self.binary:
            raise RuntimeError(
                "`codex` CLI not found on PATH. Install OpenAI Codex "
                "(`npm i -g @openai/codex`) and run `codex login`."
            )

    def create_client(self):
        # No persistent client; each request spawns a CLI process.
        return None

    def clean_model_name(self, model: str) -> str:
        if model.startswith(CODEX_CLI_PREFIX):
            return model[len(CODEX_CLI_PREFIX) :]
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

        # Final assistant message is written here by `--output-last-message`
        # so we don't have to depend on the (version-dependent) JSON schema
        # to recover the completion text.
        last_msg_fd, last_msg_path = tempfile.mkstemp(
            prefix="codex_last_", suffix=".txt"
        )
        os.close(last_msg_fd)

        # VERIFY: flag names/values against `codex exec --help`.
        #   --sandbox read-only        -> no writes/execution (approximate "no tools")
        #   --skip-git-repo-check      -> exec otherwise requires a git repo
        #   --json                     -> JSONL events on stdout (for token usage)
        #   --output-last-message FILE -> write only the final message to FILE
        #   trailing "-"               -> read the prompt from stdin
        cmd = [
            self.binary,
            "exec",
            "--model",
            clean_model,
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--json",
            "--output-last-message",
            last_msg_path,
            "-",
        ]

        logger.info(f"[codex-cli] invoking: {' '.join(cmd)}")
        try:
            proc = subprocess.run(
                cmd,
                input=message,
                capture_output=True,
                text=True,
                timeout=DEFAULT_CLI_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            self._cleanup(last_msg_path)
            raise TimeoutError(
                f"codex CLI timed out after {DEFAULT_CLI_TIMEOUT}s"
            ) from e

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            self._cleanup(last_msg_path)
            exc = RuntimeError(f"codex CLI failed (rc={proc.returncode}): {err}")
            exc.status_code = 500
            raise exc

        # --- recover the completion text ---
        content = ""
        try:
            with open(last_msg_path, "r") as f:
                content = f.read()
        except OSError:
            content = ""
        finally:
            self._cleanup(last_msg_path)

        # Fallback: if --output-last-message produced nothing, scrape the last
        # agent_message out of the JSONL stream, else use raw stdout.
        if not content.strip():
            content = self._extract_last_message_from_jsonl(proc.stdout) or proc.stdout

        # --- token usage (best effort; estimate if codex doesn't report it) ---
        input_tokens, output_tokens = self._extract_usage_from_jsonl(proc.stdout)
        if input_tokens is None:
            input_tokens = self.get_num_tokens(clean_model, message)
        if output_tokens is None:
            output_tokens = self.get_num_tokens(clean_model, content)

        end_time = datetime.now()
        duration_ms = (end_time - start_time).total_seconds() * 1000

        logger.info(
            f"[codex-cli] model={clean_model} in={input_tokens} out={output_tokens} "
            f"dur_ms={duration_ms:.0f}"
        )

        return ModelResponse(
            content=content,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            time_taken_in_ms=duration_ms,
            status_code=200,
        )

    # --- helpers ---------------------------------------------------------
    @staticmethod
    def _cleanup(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _iter_jsonl(stdout: str):
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue

    def _extract_last_message_from_jsonl(self, stdout: str):
        """Return the text of the last agent message in the JSONL stream.

        VERIFY: event schema. We defensively handle a few shapes:
          {"type":"item.completed","item":{"type":"agent_message","text":...}}
          {"msg":{"type":"agent_message","message":...}}
          {"type":"agent_message","message"/"text":...}
        """
        last = None
        for ev in self._iter_jsonl(stdout):
            item = ev.get("item") if isinstance(ev.get("item"), dict) else ev
            msg = ev.get("msg") if isinstance(ev.get("msg"), dict) else item
            etype = (msg or {}).get("type") or ev.get("type")
            if etype in ("agent_message", "assistant_message"):
                text = (msg or {}).get("text") or (msg or {}).get("message")
                if text:
                    last = text
        return last

    def _extract_usage_from_jsonl(self, stdout: str):
        """Return (input_tokens, output_tokens) or (None, None) if absent.

        VERIFY: token-usage event shape. Known candidates:
          {"type":"turn.completed","usage":{"input_tokens":..,"output_tokens":..}}
          {"msg":{"type":"token_count","input_tokens":..,"output_tokens":..}}
        We take the LAST usage record seen (cumulative for the run).
        """
        in_tok = out_tok = None
        for ev in self._iter_jsonl(stdout):
            candidates = [ev, ev.get("msg"), ev.get("item"), ev.get("usage")]
            for c in candidates:
                if not isinstance(c, dict):
                    continue
                usage = c.get("usage") if isinstance(c.get("usage"), dict) else c
                if "input_tokens" in usage or "output_tokens" in usage:
                    if usage.get("input_tokens") is not None:
                        in_tok = usage.get("input_tokens")
                    if usage.get("output_tokens") is not None:
                        out_tok = usage.get("output_tokens")
        return in_tok, out_tok

    # --- tokenization (rough estimates via tiktoken, like AnthropicModels) ---
    def tokenize(self, model: str, message: str) -> List[int]:
        encoding = tiktoken.encoding_for_model("gpt-4o")
        return encoding.encode(message)

    def decode(self, model: str, tokens: List[int]) -> str:
        encoding = tiktoken.encoding_for_model("gpt-4o")
        return encoding.decode(tokens)

    def get_num_tokens(self, model: str, message: str) -> int:
        encoding = tiktoken.encoding_for_model("gpt-4o")
        return len(encoding.encode(message))
