"""Acceptance checks for the four fix-loop fixes (bugs from run f3e734bf).

Offline: the LLM stages (plan/revise/implement/review) are stubbed; git, go,
and sqlite run for real. The pipeline always stops at the push step (the
sandbox has no remote), which is after every trace row we assert on.

Run: .venv/bin/python tests/test_fix_loop_acceptance.py
"""

import os
import sqlite3
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

WORKDIR = Path(f"/tmp/harny-accept-{uuid.uuid4().hex[:8]}")
WORKDIR.mkdir(parents=True)
SANDBOX = WORKDIR / "sandbox"
DB = WORKDIR / "trace.db"
os.environ["HARNY_SANDBOX"] = str(SANDBOX)
os.environ["HARNY_DB"] = str(DB)

from harness import db  # noqa: E402

db.init_db()

GO_MOD = "module example.com/harny\n\ngo 1.22\n"

MAIN_GO = '''package main

import (
	"encoding/json"
	"net/http"
)

func handler(w http.ResponseWriter, r *http.Request) {
	json.NewEncoder(w).Encode(map[string]int{"number": 42})
}

func main() {
	http.HandleFunc("/random", handler)
	_ = http.ListenAndServe(":8080", nil)
}
'''

# Same program, badly formatted — gofmt -l lists it, go test/vet still pass.
MAIN_GO_UNFORMATTED = '''package main

import (
"encoding/json"
"net/http"
)

func handler(w http.ResponseWriter, r *http.Request) { json.NewEncoder(w).Encode(map[string]int{"number": 42}) }

func main() {
http.HandleFunc("/random", handler)
_ = http.ListenAndServe(":8080", nil)
}
'''

PASS = "\033[32mPASS\033[0m"
FAIL = "\033[31mFAIL\033[0m"
failures = []


def check(name: str, cond: bool, detail: str = ""):
    print(f"[{PASS if cond else FAIL}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        failures.append(name)


def write_app(unformatted: bool = False) -> None:
    SANDBOX.mkdir(parents=True, exist_ok=True)
    (SANDBOX / "go.mod").write_text(GO_MOD)
    (SANDBOX / "main.go").write_text(MAIN_GO_UNFORMATTED if unformatted else MAIN_GO)


def trace_rows(run_id: str, step: str | None = None):
    conn = sqlite3.connect(DB)
    try:
        if step:
            return conn.execute(
                "SELECT step, role, status, output FROM trace_rows "
                "WHERE run_id=? AND step=? ORDER BY rowid",
                (run_id, step),
            ).fetchall()
        return conn.execute(
            "SELECT step, role, status, output FROM trace_rows "
            "WHERE run_id=? ORDER BY rowid",
            (run_id,),
        ).fetchall()
    finally:
        conn.close()


def run_pipeline_stub(review_findings_seq: list[list[dict]]) -> tuple[str, dict]:
    """Drive main._run_pipeline with stubbed LLM stages. Returns (run_id, stats)."""
    import main
    from harness.implement import ImplementationResult

    run_id = str(uuid.uuid4())
    db.create_run(run_id, "acceptance run")
    stats = {"review_calls": 0, "implement_calls": 0}

    def fake_implement(plan, findings, role, run_id, client, max_turns=5):
        stats["implement_calls"] += 1
        write_app()
        return ImplementationResult(
            finished=True, stopped_reason="finished",
            files_written=["go.mod", "main.go"], turns_used=1, final_text="done",
        )

    def fake_review(**kwargs):
        i = stats["review_calls"]
        stats["review_calls"] += 1
        stats["last_diff"] = kwargs.get("diff", "")
        return review_findings_seq[min(i, len(review_findings_seq) - 1)]

    orig = main.get_plan, main.run_revision, main.implement, main.review
    main.get_plan = lambda **_: "1. Write the app"
    main.run_revision = lambda plan, **_: plan
    main.implement = fake_implement
    main.review = fake_review
    try:
        try:
            main._run_pipeline(run_id, client=None, mode="all",
                                spec="Build a simple API using golang.")
        except RuntimeError as e:
            print(f"    (pipeline stopped before push, as expected: {e})")
    finally:
        main.get_plan, main.run_revision, main.implement, main.review = orig
    return run_id, stats


print(f"workdir: {WORKDIR}\n")

# ---------------------------------------------------------------- acc 1
print("Acceptance 1 — commit before verify/review (happy path)")
run_id, stats = run_pipeline_stub([[]])  # reviewer happy immediately
git_rows = trace_rows(run_id, "git")
check("A1: at least one git row", len(git_rows) > 0, f"{len(git_rows)} row(s)")
ok = False
for _, _, status, output in git_rows:
    if "commit=" in output:
        import re
        m = re.search(r"commit=([0-9a-f]+)", output)
        d = re.search(r"diff_bytes=(\d+)", output)
        if m and d and int(d.group(1)) > 0:
            ok = True
            print(f"    git row: {output}")
check("A1: non-empty commit=<sha> and diff_bytes>0", ok)
check("A1: review received the committed (non-empty) diff",
      len(stats.get("last_diff", "")) > 0,
      f"diff_bytes={len(stats.get('last_diff', ''))}")

# ---------------------------------------------------------------- acc 3
print("\nAcceptance 3 — byte-identical fix cycle stops the loop")
blocker = [{"rule": "R3", "severity": "blocker", "reason": "do it again"}]
run_id, stats = run_pipeline_stub([blocker])  # reviewer never satisfied
fix_rows = trace_rows(run_id, "fix_loop")
check("A3: fix_loop RETRY row exists", len(fix_rows) == 1,
      f"{len(fix_rows)} row(s): {fix_rows}")
if fix_rows:
    _, role, status, output = fix_rows[0]
    check("A3: status=retry, role=loop_controller",
          status == "retry" and role == "loop_controller",
          f"role={role} status={status}")
    check("A3: message", output == "fix cycle produced byte-identical output", output)
check("A3: exactly one review call (no re-review of identical input)",
      stats["review_calls"] == 1, f"review_calls={stats['review_calls']}")

# ---------------------------------------------------------------- acc 4
print("\nAcceptance 4 — gofmt-only failure auto-fixed by verify()")
from harness.verify import verify

write_app(unformatted=True)
run_id = str(uuid.uuid4())
db.create_run(run_id, "acceptance verify")
result = verify(SANDBOX, run_id=run_id, language="go")
check("A4: verify passed after format_fix", result.passed, result.summary)
ff = [c for c in result.commands if c.get("name") == "format_fix"]
check("A4: format_fix command entry appended", len(ff) == 1 and ff[0]["exit"] == 0,
      f"{ff}")
gofmt = [c for c in result.commands if c.get("name") == "gofmt"]
check("A4: gofmt re-run clean", gofmt and gofmt[0]["exit"] == 0,
      f"{[c['output_tail'] for c in gofmt]}")
check("A4: file actually reformatted on disk",
      (SANDBOX / "main.go").read_text() == MAIN_GO,
      "main.go matches formatted content")

print("\n" + ("ALL ACCEPTANCE CHECKS PASSED" if not failures else f"FAILURES: {failures}"))
sys.exit(1 if failures else 0)
