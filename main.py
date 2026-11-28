import argparse
import logging
import traceback
import uuid
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI
import os

from harness import git
from harness.get_plan import get_plan
from harness.implement import implement
from harness.review import review
from harness.role import PLANNER_EXPLORATIVE, IMPLEMENTER, REVIEWER, IMPLEMENTER_FIX, PR_REVIEWER
from harness.run_revision import run_revision
from harness.verify import verify
from harness.tool import sandbox_root
from harness.memory import load_skills, format_for_prompt
from harness.pr import wait_for_merge_ready, unresolved_threads, resolve_review_threads
from harness.pr_review import pr_review, filter_actionable, format_review_comment, threads_to_findings
from harness.trace import log_step, RunStep, StepStatus

SPEC = """
Build a simple API using golang. The API is an endpoint to return a random number
"""

MAX_FIX_CYCLES = 2
MAX_PR_FIX_CYCLES = 2

RUN_MODES = ("plan", "code", "all")
PLAN_FILE = "plan.md"
SPEC_FILE = "spec.md"


def _artifact_dir(run_id: str) -> Path:
    return Path("artifacts") / run_id


def _save_plan(run_id: str, plan: str, spec: str) -> None:
    """Persist the revised plan (+ the spec it was planned against) for a later 'code' run."""
    artifact_dir = _artifact_dir(run_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / PLAN_FILE).write_text(plan)
    (artifact_dir / SPEC_FILE).write_text(spec)
    log_step(
        run_id=run_id, step=RunStep.ARTIFACT, turn=0, role="harness",
        model="", temperature=0.0,
        input_summary=f"mode=plan artifacts/{run_id}",
        output=f"saved {PLAN_FILE} ({len(plan)} chars) and {SPEC_FILE} ({len(spec)} chars)",
        status=StepStatus.OK,
    )


def _load_saved_plan(plan_run_id: str) -> tuple[str, str]:
    """Load the revised plan and spec saved by a previous 'plan' run."""
    artifact_dir = _artifact_dir(plan_run_id)
    plan_path = artifact_dir / PLAN_FILE
    spec_path = artifact_dir / SPEC_FILE
    missing = [p.name for p in (plan_path, spec_path) if not p.exists()]
    if missing:
        raise FileNotFoundError(
            f"--from-run {plan_run_id} has no saved plan: missing {', '.join(missing)} "
            f"under {artifact_dir} (was that run started with --mode plan?)"
        )
    return plan_path.read_text(), spec_path.read_text()


def _delivery_title(spec: str) -> str:
    """First content line of a spec, skipping a leading <skills> block."""
    lines = spec.splitlines()
    if lines and lines[0].strip() == "<skills>":
        for i, line in enumerate(lines):
            if line.strip() == "</skills>":
                lines = lines[i + 1:]
                break
    return next((line.strip() for line in lines if line.strip()), "automated change")


def _log_run_failure(run_id: str, mode: str, error: Exception) -> None:
    """Trace an unhandled pipeline failure (e.g. an LLM API error) so the UI
    shows why the run died, not just the 'failed' status. Never raises."""
    try:
        log_step(
            run_id=run_id, step=RunStep.FAILURE, turn=0, role="harness",
            model="", temperature=0.0,
            input_summary=f"mode={mode} · unhandled {type(error).__name__}",
            output=traceback.format_exc()[-2000:],
            status=StepStatus.ERROR,
        )
    except Exception:
        logging.warning("could not trace run failure", exc_info=True)


def _run_pipeline(run_id: str, client: OpenAI, mode: str = "all", plan_run_id: str | None = None, spec: str = SPEC) -> tuple[str, int | None, str | None]:
    """Run the pipeline body. Returns (final_status, pr_number, pr_url).

    mode "plan": stop once the revised plan is ready (saved under artifacts/<run_id>/).
    mode "code":  resume from a saved plan (--from-run) — implement, PR, PR fix loop.
    mode "all":   the full pipeline (default).
    """
    pr_number = None
    pr_url = None
    status = "complete"

    sandbox = sandbox_root()
    git.ensure_repo(sandbox)
    branch = git.create_branch(sandbox, f"harny/{run_id[:8]}")

    skills = load_skills(scope="global")
    skills_block = format_for_prompt(skills)
    if skills:
        spec_with_skills = f"{skills_block}\n\n{spec}"
        log_step(
            run_id=run_id, step=RunStep.RETRIEVAL, turn=0, role="librarian",
            model="", temperature=0.0,
            input_summary=spec[:500],
            output=f"injected {len(skills)} skills: {[s.id for s in skills]}",
            status=StepStatus.OK,
        )
    else:
        spec_with_skills = spec

    if mode == "code":
        if not plan_run_id:
            raise ValueError("--mode code requires --from-run <run_id> of a previous 'plan' run")
        revised_plan, spec_with_skills = _load_saved_plan(plan_run_id)
        log_step(
            run_id=run_id, step=RunStep.ARTIFACT, turn=0, role="harness",
            model="", temperature=0.0,
            input_summary=f"mode=code from={plan_run_id}",
            output=f"loaded {PLAN_FILE} ({len(revised_plan)} chars) and {SPEC_FILE} ({len(spec_with_skills)} chars)",
            status=StepStatus.OK,
        )
    else:
        plan = get_plan(spec=spec_with_skills, role=PLANNER_EXPLORATIVE, run_id=run_id, client=client)
        print(f"\n=== {plan} plan ===")
        revised_plan = run_revision(
            plan=plan,
            role=PLANNER_EXPLORATIVE,
            spec=spec_with_skills,
            run_id=run_id,
            client=client
        )
        print(f"\n=== revised plan: \n {revised_plan} ===")
        if mode == "plan":
            _save_plan(run_id, revised_plan, spec_with_skills)
            return "planned", None, None

    delivery_title = _delivery_title(spec_with_skills)

    result = implement(
        plan=revised_plan,
        findings=[],
        client=client,
        run_id=run_id,
        role=IMPLEMENTER,
        max_turns=10,
    )
    implementation_finished = result.finished
    diff, changed = "", []
    prev_fingerprint: str | None = None
    if not result.finished:
        print(f"WARN: implementer did not finish after {result.turns_used} turns")
        print(f"      files written so far: {result.files_written}")
    else:
        print(f"implementer finished in {result.turns_used} turns")
        print(f"files: {result.files_written}")
        print(f"final text: {result.final_text[:200]}")
    # Commit whatever the implementer wrote BEFORE verify/review so the
    # reviewer sees a real diff. Not gated on result.finished — partial
    # output is still the state review must look at.
    if result.files_written:
        commit = git.commit_all(
            sandbox,
            message=f"ai: {delivery_title[:72]} (run {run_id[:8]})",
        )
        diff = git.diff_against(sandbox, base="main")
        changed = git.changed_files(sandbox, base="main")
        prev_fingerprint = git.content_fingerprint(sandbox, result.files_written)
        artifact_dir = _artifact_dir(run_id)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / "diff.patch").write_text(diff)

        log_step(
            run_id=run_id, step=RunStep.GIT, turn=0, role="harness",
            model="", temperature=0.0, input_summary=branch,
            output=f"commit={commit.sha[:8]} files={len(changed)} diff_bytes={len(diff)} finished={result.finished} artifact={artifact_dir}/diff.patch",
            status=StepStatus.OK if commit.committed else StepStatus.EMPTY,
        )

    verify_result = None
    blockers: list[dict] = []
    for cycle in range(MAX_FIX_CYCLES):
        verify_result = verify(sandbox, run_id=run_id, language="go")
        # verify() may have reformatted files (format_fix). Commit that AFTER
        # verify returns and before review, so diff and tree stay in sync.
        if any(
            c.get("name") == "format_fix" and c.get("exit") == 0
            for c in verify_result.commands
        ):
            commit = git.commit_all(sandbox, message=f"ai: format fix (cycle {cycle})")
            diff = git.diff_against(sandbox, base="main")
            changed = git.changed_files(sandbox, base="main")
            log_step(
                run_id=run_id, step=RunStep.GIT, turn=0, role="harness",
                model="", temperature=0.0, input_summary=branch,
                output=f"commit={commit.sha[:8]} files={len(changed)} diff_bytes={len(diff)} format_fix=true",
                status=StepStatus.OK if commit.committed else StepStatus.EMPTY,
            )
        findings = review(
            spec=spec_with_skills, plan=revised_plan, path=sandbox,
            verify_result=verify_result, role=REVIEWER,
            run_id=run_id, files_written=result.files_written, client=client,
            diff=diff,
        )
        blockers = [f for f in findings if f["severity"] in ("blocker", "major")]
        if not blockers and verify_result.passed:
            break
        if cycle == MAX_FIX_CYCLES - 1:
            print(f"WARN: still {len(blockers)} findings after final fix cycle; refusing delivery")
            break
        result = implement(
            plan=revised_plan,
            findings=findings,
            client=client,
            run_id=run_id,
            role=IMPLEMENTER_FIX,
            max_turns=10,
        )
        implementation_finished = implementation_finished and result.finished
        if not result.finished:
            print(f"WARN: implementer did not finish after {result.turns_used} turns")
            print(f"      files written so far: {result.files_written}")
        else:
            print(f"implementer fix cycle {cycle} finished in {result.turns_used} turns")
            print(f"files: {result.files_written}")
            print(f"final text: {result.final_text[:200]}")
        if result.files_written:
            # Stop the loop if the fix cycle rewrote byte-identical content —
            # verify/review would run on input they already judged.
            fingerprint = git.content_fingerprint(sandbox, result.files_written)
            if fingerprint == prev_fingerprint:
                log_step(
                    run_id=run_id, step=RunStep.FIX_LOOP, turn=cycle,
                    role="loop_controller", model="", temperature=0.0,
                    input_summary=f"fix cycle {cycle} files={len(result.files_written)}",
                    output="fix cycle produced byte-identical output",
                    status=StepStatus.RETRY,
                )
                break
            prev_fingerprint = fingerprint
            commit = git.commit_all(
                sandbox,
                message=f"ai: fix cycle {cycle} — {len(blockers)} findings",
            )
            diff = git.diff_against(sandbox, base="main")
            changed = git.changed_files(sandbox, base="main")
            log_step(
                run_id=run_id, step=RunStep.GIT, turn=0, role="harness",
                model="", temperature=0.0, input_summary=branch,
                output=f"commit={commit.sha[:8]} files={len(changed)} diff_bytes={len(diff)} finished={result.finished}",
                status=StepStatus.OK if commit.committed else StepStatus.EMPTY,
            )

    if not implementation_finished:
        raise RuntimeError(
            f"implementation unfinished ({result.stopped_reason} after {result.turns_used} turns); "
            "refusing to push or open a PR"
        )
    if verify_result is None or not verify_result.passed:
        raise RuntimeError(
            f"verification failed ({verify_result.summary if verify_result else 'not run'}); "
            "refusing to push or open a PR"
        )
    if blockers:
        raise RuntimeError(
            f"{len(blockers)} blocker/major findings remain; refusing to push or open a PR"
        )

    pushed, push_msg = git.push_branch(sandbox, branch)
    if not pushed:
        raise RuntimeError(f"push failed: {push_msg}")

    pr_number, pr_url = git.open_pr(
        sandbox, branch,
        title=f"ai: {delivery_title[:60]}",
        body=f"Automated change from run `{run_id[:8]}`.\n\nDiff: `artifacts/{run_id}/diff.patch`",
    )
    log_step(
        run_id=run_id, step=RunStep.PR, turn=0, role="harness",
        model="", temperature=0.0, input_summary=branch,
        output=f"pr={pr_number} url={pr_url}",
        status=StepStatus.OK if pr_number is not None else StepStatus.ERROR,
    )

    if pr_number is not None:
        # Machine PR review: skeptical agent posts comment reviews (own PRs
        # cannot be approved/change-requested), then a fix loop drains the
        # unresolved threads it created. Convergence signal = zero unresolved
        # threads, never review_decision.
        pr_findings = pr_review(
            spec=spec_with_skills, plan=revised_plan, path=sandbox,
            verify_result=verify_result, role=PR_REVIEWER,
            run_id=run_id, files_written=result.files_written, client=client,
            diff=diff,
        )
        actionable = filter_actionable(pr_findings)
        log_step(
            run_id=run_id, step=RunStep.PR_REVIEW, turn=0, role="harness",
            model="", temperature=0.0, input_summary=f"pr={pr_number}",
            output=f"{len(pr_findings)} findings, {len(actionable)} actionable",
            status=StepStatus.OK if pr_findings else StepStatus.EMPTY,
        )
        if actionable:
            posted = 0
            for f in actionable:
                ok_c, msg = git.post_pr_comment(sandbox, pr_number, format_review_comment(f))
                log_step(
                    run_id=run_id, step=RunStep.PR, turn=0, role="harness",
                    model="", temperature=0.0,
                    input_summary=f"pr={pr_number} [{f['rule']}] {f['title'][:80]}",
                    output=msg,
                    status=StepStatus.OK if ok_c else StepStatus.ERROR,
                )
                posted += ok_c
            print(f"\n=== posted {posted}/{len(actionable)} PR review comments ===")

            for cycle in range(MAX_PR_FIX_CYCLES):
                threads = unresolved_threads(sandbox, pr_number)
                if not threads:
                    break
                findings = threads_to_findings(threads)
                print(f"\n=== PR fix cycle {cycle}: {len(threads)} unresolved thread(s) ===")
                result = implement(
                    plan=revised_plan,
                    findings=findings,
                    client=client,
                    run_id=run_id,
                    role=IMPLEMENTER_FIX,
                    max_turns=10,
                )
                if not result.finished:
                    print(f"WARN: PR fix implementer did not finish ({result.stopped_reason}); "
                          f"files written: {result.files_written}")
                if not result.files_written:
                    print("WARN: PR fix cycle wrote no files; leaving threads unresolved")
                    log_step(
                        run_id=run_id, step=RunStep.PR_FIX, turn=cycle, role="harness",
                        model="", temperature=0.0, input_summary=f"pr={pr_number}",
                        output=f"no files written for {len(threads)} thread(s); not resolving",
                        status=StepStatus.EMPTY,
                    )
                    break
                commit = git.commit_all(
                    sandbox,
                    message=f"ai: address PR review — cycle {cycle}, {len(findings)} findings",
                )
                diff = git.diff_against(sandbox, base="main")
                fix_verify = verify(sandbox, run_id=run_id, language="go")
                log_step(
                    run_id=run_id, step=RunStep.GIT, turn=0, role="harness",
                    model="", temperature=0.0, input_summary=branch,
                    output=f"commit={commit.sha[:8]} files={len(result.files_written)} verify={'pass' if fix_verify.passed else 'FAIL'}",
                    status=StepStatus.OK if commit.committed and fix_verify.passed else StepStatus.ERROR,
                )
                if not fix_verify.passed:
                    print(f"WARN: verify failed after PR fix cycle {cycle}; "
                          "not pushing or resolving threads")
                    break
                pushed, push_msg = git.push_branch(sandbox, branch)
                if not pushed:
                    print(f"WARN: push failed after PR fix cycle {cycle}: {push_msg}")
                    break
                resolved, failed = resolve_review_threads(
                    sandbox, [t.thread_id for t in threads]
                )
                log_step(
                    run_id=run_id, step=RunStep.PR_FIX, turn=cycle, role="harness",
                    model="", temperature=0.0, input_summary=f"pr={pr_number}",
                    output=f"cycle={cycle} threads={len(threads)} fixed={len(findings)} "
                           f"commit={commit.sha[:8]} pushed={pushed} resolved={resolved} failed={failed}",
                    status=StepStatus.OK if failed == 0 else StepStatus.ERROR,
                )
            remaining = unresolved_threads(sandbox, pr_number)
            if remaining:
                print(f"WARN: {len(remaining)} unresolved thread(s) remain after "
                      f"{MAX_PR_FIX_CYCLES} PR fix cycles")
                log_step(
                    run_id=run_id, step=RunStep.PR_FIX, turn=MAX_PR_FIX_CYCLES, role="harness",
                    model="", temperature=0.0, input_summary=f"pr={pr_number}",
                    output=f"{len(remaining)} thread(s) unresolved after {MAX_PR_FIX_CYCLES} cycles",
                    status=StepStatus.ERROR,
                )

    if pr_number is not None:
        final_state, completion = wait_for_merge_ready(sandbox, pr_number)
        logging.info(
            "PR %s ended in state %s (blockers: %s)",
            pr_number,
            completion.state,
            "; ".join(completion.blockers) or "none",
        )
        log_step(
            run_id=run_id, step=RunStep.PR, turn=0, role="harness",
            model="", temperature=0.0, input_summary=f"pr={pr_number}",
            output=f"state={completion.state} blockers={completion.blockers}",
            status=StepStatus.OK if completion.complete else StepStatus.ERROR,
        )
        if not completion.complete:
            status = "stuck"
    return status, pr_number, pr_url


def main():
    load_dotenv()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s - %(levelname)s - %(message)s"
    )

    parser = argparse.ArgumentParser(description="HarnyMcHarnessFace pipeline")
    parser.add_argument(
        "--mode", choices=RUN_MODES, default="all",
        help="'plan': stop after the revised plan is saved; 'code': resume from a "
             "saved plan (--from-run); 'all': full pipeline (default)",
    )
    parser.add_argument(
        "--from-run", dest="plan_run_id", default=None, metavar="RUN_ID",
        help="run_id of a previous --mode plan run whose saved plan should be used "
             "(required for --mode code)",
    )
    parser.add_argument(
        "--spec-file", default=None, metavar="PATH",
        help="read the spec from this file instead of the built-in SPEC constant",
    )
    parser.add_argument(
        "--run-id", default=None, metavar="RUN_ID",
        help="use this run_id instead of generating one (used by the UI API)",
    )
    args = parser.parse_args()
    if args.mode == "code" and not args.plan_run_id:
        parser.error("--mode code requires --from-run <run_id>")

    if args.spec_file:
        try:
            spec = Path(args.spec_file).read_text()
        except OSError as e:
            parser.error(f"cannot read --spec-file: {e}")
    else:
        spec = SPEC
    if not spec.strip():
        parser.error("spec is empty")

    client = OpenAI(
        base_url=os.getenv("LLM_API_ENDPOINT"),
        api_key=os.getenv("LLM_API_KEY"),
    )

    run_id = args.run_id or str(uuid.uuid4())

    from harness import db
    db.init_db()
    run_spec = spec
    if args.mode == "code":
        # fail fast (before the run row is created) if the saved plan is missing
        _, run_spec = _load_saved_plan(args.plan_run_id)
    db.create_run(run_id, run_spec)

    try:
        status, pr_number, pr_url = _run_pipeline(
            run_id, client, mode=args.mode, plan_run_id=args.plan_run_id, spec=spec
        )
    except Exception as e:
        status, pr_number, pr_url = "failed", None, None
        _log_run_failure(run_id, args.mode, e)
        raise
    finally:
        db.finish_run(run_id, status=status, pr_number=pr_number, pr_url=pr_url)
        export_path = _artifact_dir(run_id) / "trace.jsonl"
        export_path.parent.mkdir(parents=True, exist_ok=True)
        db.export_run_jsonl(run_id, export_path)


if __name__ == "__main__":
    main()
