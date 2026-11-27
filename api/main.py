"""Minimal HTTP API over trace.db for the UI app.

Run from the repo root:
    .venv/bin/uvicorn api.main:app --reload --port 8765

Reads are served through harness.db.get_reader() (trace.db in mode=ro; WAL
lets reads proceed while the harness writes). trace.db itself is only ever
written by the harness: POST /api/runs does not touch the DB — it saves the
submitted spec to disk and spawns main.py as a detached subprocess, so the
spawned pipeline remains the sole owner of the writer connection.
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, model_validator

# Make `from harness.db import ...` work when uvicorn is launched from the
# repo root (or from anywhere else).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from harness.db import get_reader, _JSON_LIST_COLUMNS, _TRACE_COLUMNS  # noqa: E402

app = FastAPI(title="Harny runs API", version="0.2.0")

RUNNING_STATUSES = ("running",)


class NewRunRequest(BaseModel):
    spec: str | None = Field(default=None, min_length=1)
    mode: Literal["plan", "code", "all"] = "all"
    from_run: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _check_mode_requirements(self):
        if self.mode == "code":
            if not self.from_run:
                raise ValueError("mode 'code' requires from_run")
        elif not self.spec or not self.spec.strip():
            raise ValueError(f"mode '{self.mode}' requires a non-empty spec")
        return self


def _saved_plan_path(run_id: str) -> Path | None:
    """Resolved plan.md path for a run, or None if run_id escapes artifacts/."""
    artifacts_root = (_REPO_ROOT / "artifacts").resolve()
    plan_path = (artifacts_root / run_id / "plan.md").resolve()
    return plan_path if artifacts_root in plan_path.parents else None


def _harness_python() -> Path:
    """The venv interpreter (main.py needs 3.10+ syntax); fall back to ours."""
    venv_python = _REPO_ROOT / ".venv" / "bin" / "python"
    return venv_python if venv_python.exists() else Path(sys.executable)


def _active_run_ids(reader) -> list[str]:
    cur = reader.execute(
        f"SELECT run_id FROM runs WHERE status IN ({', '.join('?' * len(RUNNING_STATUSES))})",
        RUNNING_STATUSES,
    )
    return [row[0] for row in cur.fetchall()]


def _row_to_dict(columns: tuple[str, ...], record: tuple) -> dict:
    return dict(zip(columns, record))


@app.get("/api/runs")
def list_runs(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
):
    """List runs, newest first. Optional ?status= filter."""
    reader = get_reader()
    try:
        query = (
            "SELECT run_id, spec, status, created_at, completed_at,"
            " pr_number, pr_url FROM runs"
        )
        params: list = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        cur = reader.execute(query, params)
        columns = ("run_id", "spec", "status", "created_at", "completed_at",
                   "pr_number", "pr_url")
        return [_row_to_dict(columns, r) for r in cur.fetchall()]
    finally:
        reader.close()


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    """One run's summary row."""
    reader = get_reader()
    try:
        cur = reader.execute(
            "SELECT run_id, spec, status, created_at, completed_at,"
            " pr_number, pr_url FROM runs WHERE run_id = ?",
            (run_id,),
        )
        record = cur.fetchone()
        if not record:
            raise HTTPException(status_code=404, detail=f"no run {run_id}")
        columns = ("run_id", "spec", "status", "created_at", "completed_at",
                   "pr_number", "pr_url")
        return _row_to_dict(columns, record)
    finally:
        reader.close()


@app.post("/api/runs", status_code=202)
def create_run(body: NewRunRequest):
    """Start a new run from the UI: save the spec, spawn the harness.

    The subprocess (not this process) creates the run row and owns all
    trace.db writes, so the run appears in the API a moment after this
    endpoint returns. Only one run may be active at a time — the sandbox
    repo and the writer connection are shared. Returns 202 with the
    run_id to poll via GET /api/runs/{run_id}.
    """
    reader = get_reader()
    try:
        active = _active_run_ids(reader)
    finally:
        reader.close()
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"a run is already in progress: {active[0]}",
        )

    run_id = str(uuid.uuid4())
    request_dir = _REPO_ROOT / "artifacts" / "requests" / run_id
    request_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(_harness_python()), str(_REPO_ROOT / "main.py"),
        "--mode", body.mode,
        "--run-id", run_id,
    ]
    if body.mode == "code":
        plan_path = _saved_plan_path(body.from_run)
        if plan_path is None or not plan_path.is_file():
            raise HTTPException(
                status_code=404,
                detail=f"no saved plan for run {body.from_run}",
            )
        cmd += ["--from-run", body.from_run]
    else:
        spec_path = request_dir / "spec.md"
        spec_path.write_text(body.spec)
        cmd += ["--spec-file", str(spec_path)]

    log_path = request_dir / "run.log"
    with open(log_path, "w") as log:
        subprocess.Popen(
            cmd,
            cwd=_REPO_ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # survive uvicorn reloads/shutdown
        )
    return {"run_id": run_id, "status": "running"}


@app.get("/api/runs/{run_id}/plan")
def get_run_plan(run_id: str):
    """The saved plan of a --mode plan run (artifacts/<run_id>/plan.md).

    404 when the run has no saved plan (e.g. full runs, or the plan-phase run
    still in progress). run_id is a path segment here, so it is resolved and
    containment-checked before touching the filesystem.
    """
    plan_path = _saved_plan_path(run_id)
    if plan_path is None or not plan_path.is_file():
        raise HTTPException(status_code=404, detail=f"no saved plan for run {run_id}")
    return {"run_id": run_id, "plan": plan_path.read_text()}


@app.get("/api/runs/{run_id}/trace")
def get_run_trace(run_id: str):
    """All trace rows for one run, ordered by timestamp."""
    reader = get_reader()
    try:
        exists = reader.execute(
            "SELECT 1 FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail=f"no run {run_id}")

        cur = reader.execute(
            f"SELECT {', '.join(_TRACE_COLUMNS)} FROM trace_rows"
            " WHERE run_id = ? ORDER BY ts",
            (run_id,),
        )
        rows = []
        for record in cur.fetchall():
            row = _row_to_dict(_TRACE_COLUMNS, record)
            for json_col, field in _JSON_LIST_COLUMNS.items():
                raw = row.pop(json_col)
                row[field] = json.loads(raw) if raw is not None else None
            rows.append(row)
        return {"run_id": run_id, "rows": rows}
    finally:
        reader.close()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("API_PORT", "8765"))
    uvicorn.run("api.main:app", host="127.0.0.1", port=port, reload=True)
