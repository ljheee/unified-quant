#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATE_DIR="${UQ_GATE_DIR:-$ROOT/.gate}"
mkdir -p "$GATE_DIR"

file_sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

if [[ "${UQ_GATE_EXTRAS:-}" == "qlib" ]]; then
  gate_extras=(--extra dev --extra real --extra qlib)
  extras_label=(dev real qlib)
else
  gate_extras=(--extra dev --extra real)
  extras_label=(dev real)
fi

if command -v uv >/dev/null 2>&1; then
  runner="uv"
  lockfile_digest="$(file_sha256 uv.lock)"
  uv export --format requirements-txt --no-hashes "${gate_extras[@]}" > "$GATE_DIR/requirements.lock.txt"
else
  runner="lockfile-fallback"
  PYTHON_BIN="${PYTHON_BIN:-$(/usr/bin/env bash "$ROOT/scripts/python-for-gate.sh")}"
  lockfile_digest="$(file_sha256 uv.lock)"
  "$PYTHON_BIN" scripts/export_locked_requirements.py --extras "${extras_label[@]}" > "$GATE_DIR/requirements.lock.txt"
fi

requirements_digest="$(file_sha256 "$GATE_DIR/requirements.lock.txt")"
printf '%s\n' "$requirements_digest" > "$GATE_DIR/requirements.lock.txt.sha256"

if [[ "$runner" == "uv" ]]; then
  install_command=(uv sync --locked "${gate_extras[@]}")
  test_command=(uv run --no-sync python -m pytest)
  "${install_command[@]}"
  "${test_command[@]}"
else
  if [[ ! -x "$GATE_DIR/venv/bin/python" ]]; then
    "$PYTHON_BIN" -m venv "$GATE_DIR/venv"
  fi
  "$GATE_DIR/venv/bin/pip" install -r "$GATE_DIR/requirements.lock.txt"
  "$GATE_DIR/venv/bin/pip" install -e . --no-deps
  install_command=("$GATE_DIR/venv/bin/pip install -r .gate/requirements.lock.txt && $GATE_DIR/venv/bin/pip install -e . --no-deps")
  test_command=("$GATE_DIR/venv/bin/python" -m pytest)
  "$GATE_DIR/venv/bin/python" -m pytest
fi

git_commit="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
if [[ "$runner" == "uv" ]]; then
  python_version="$(uv run --no-sync python -c 'import sys; print(sys.version.split()[0])')"
  report_python=(uv run --no-sync python)
else
  python_version="$("$GATE_DIR/venv/bin/python" -c 'import sys; print(sys.version.split()[0])')"
  report_python=("$GATE_DIR/venv/bin/python")
fi

printf '%s\n' "${install_command[*]} && ${test_command[*]}" > "$GATE_DIR/command.txt"

"${report_python[@]}" - \
  "$GATE_DIR/command.txt" \
  "$runner" \
  "$python_version" \
  "$lockfile_digest" \
  "$requirements_digest" \
  "$git_commit" \
  "$GATE_DIR/gate-report.json" "${extras_label[@]}" <<'PY'
import json
import platform
import sys
from datetime import datetime, timezone

command, runner, python_version, lockfile_digest, requirements_digest, git_commit, output, *extra_args = sys.argv[1:]
extras = extra_args if extra_args else ["dev", "real"]
report = {
    "command": open(command, encoding="utf-8").read().strip(),
    "extras": extras,
    "git_commit": git_commit,
    "lockfile_sha256": lockfile_digest,
    "platform": platform.platform(),
    "python_version": python_version,
    "requirements_lock_sha256": requirements_digest,
    "runner": runner,
    "test_result": "passed",
    "utc_timestamp": datetime.now(timezone.utc).isoformat(),
}
with open(output, "w", encoding="utf-8") as handle:
    json.dump(report, handle, sort_keys=True, indent=2)
    handle.write("\n")
PY

echo "gate report: $GATE_DIR/gate-report.json"
