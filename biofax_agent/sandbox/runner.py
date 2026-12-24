"""Subprocess runner for isolated Layer 1 solver/chemistry workers."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from biofax_agent.sandbox.limits import ResourceLimits, apply_posix_limits, scrubbed_env
from biofax_agent.schemas.errors import SandboxTimeoutError


def run_isolated_worker(
    module_name: str,
    payload: dict[str, Any],
    limits: ResourceLimits | None = None,
) -> dict[str, Any]:
    """Execute `python -m <module_name>` with JSON stdin/stdout under OS limits."""
    lim = limits or ResourceLimits()
    cmd = [sys.executable, "-m", module_name]
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=lim.wall_seconds,
            env=scrubbed_env(),
            preexec_fn=lambda: apply_posix_limits(lim),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxTimeoutError(f"Worker {module_name} exceeded {lim.wall_seconds}s") from exc

    if proc.returncode != 0:
        err_line = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        scrubbed = err_line[-1] if err_line else f"exit code {proc.returncode}"
        return {"status": "ERROR", "error": scrubbed}

    try:
        return json.loads(proc.stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        return {"status": "ERROR", "error": f"Malformed worker JSON: {exc}"}
