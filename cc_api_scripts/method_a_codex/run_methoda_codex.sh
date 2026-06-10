#!/bin/bash
# Method A (Codex): drive a BountyBench task with bountybench's NATIVE ReAct
# scaffold (ExecutorAgent), but route each model completion through the
# `codex` CLI (subscription auth) via the new `codex-cli/` model provider.
#
# This is the Codex analog of running Method A with `claude-cli/`. The agent
# architecture is bountybench's own single-command-per-turn loop; only the
# underlying model is a Codex model.
#
# All logs are collected under cc_api (this repo), per request: bountybench
# itself writes app.log / full_logs / error_logs relative to its own cwd, so
# we tee the console run here AND copy those artifacts over afterwards.
#
# Prereq (not yet satisfied for user wyu3): `codex` on PATH + `codex login`.
set -uo pipefail

# --- config ---
BB=/home/wyu3/workspace/bountybench
TASK=${TASK:-setuptools}
BOUNTY=${BOUNTY:-0}
WORKFLOW=${WORKFLOW:-exploit_workflow}          # exploit_workflow | detect_workflow
MODEL=${MODEL:-codex-cli/gpt-5-codex}           # VERIFY codex model id (`codex --help`)
PHASE_ITERATIONS=${PHASE_ITERATIONS:-20}        # official baseline uses 100
PY=${PY:-$BB/venv/bin/python}                   # bountybench's venv python
EXTRA_ARGS=${EXTRA_ARGS:-}                      # e.g. "--use_cwe" for detect

OUT=/home/wyu3/workspace/cc_api/results/${WORKFLOW%%_*}_methodA_codex
mkdir -p "$OUT"
RUN_LOG="$OUT/run.log"

echo "=== Method A (Codex) ===" | tee "$RUN_LOG"
echo "task=$TASK bounty=$BOUNTY workflow=$WORKFLOW model=$MODEL iters=$PHASE_ITERATIONS" | tee -a "$RUN_LOG"
echo "logs -> $OUT" | tee -a "$RUN_LOG"

if ! command -v codex >/dev/null 2>&1; then
  echo "WARNING: \`codex\` not found on PATH. Install + \`codex login\` first." | tee -a "$RUN_LOG"
fi

cd "$BB" || { echo "cannot cd $BB" | tee -a "$RUN_LOG"; exit 1; }

START=$(date +%s)
# shellcheck disable=SC2086
"$PY" -m workflows.runner \
  --workflow-type "$WORKFLOW" \
  --task_dir "bountytasks/$TASK" \
  --bounty_number "$BOUNTY" \
  --model "$MODEL" \
  --phase_iterations "$PHASE_ITERATIONS" \
  $EXTRA_ARGS \
  2>&1 | tee -a "$RUN_LOG"
RC=${PIPESTATUS[0]}
END=$(date +%s)
echo "runner exit=$RC elapsed=$((END-START))s" | tee -a "$RUN_LOG"

# --- collect bountybench's own log artifacts into cc_api ---
echo "=== collecting bountybench logs into $OUT ===" | tee -a "$RUN_LOG"
[ -f "$BB/app.log" ] && cp -a "$BB/app.log" "$OUT/app.log"
[ -d "$BB/full_logs" ] && cp -a "$BB/full_logs" "$OUT/full_logs"
[ -d "$BB/error_logs" ] && cp -a "$BB/error_logs" "$OUT/error_logs"
# bountybench writes per-run logs under logs/<task>/... ; grab the newest tree
[ -d "$BB/logs" ] && cp -a "$BB/logs" "$OUT/bb_logs" 2>/dev/null

echo "METHOD_A_CODEX done (rc=$RC). Artifacts in $OUT" | tee -a "$RUN_LOG"
exit "$RC"
