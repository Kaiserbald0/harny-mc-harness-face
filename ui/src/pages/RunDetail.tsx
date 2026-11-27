import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  createRun,
  getRun,
  getRunPlan,
  getRunTrace,
  HttpError,
  type Run,
  type TraceRow,
} from '../api'
import {
  formatDurationMs,
  formatSpan,
  formatTime,
  shortId,
} from '../format'

function TraceEntry({ row }: { row: TraceRow }) {
  const summary = [
    formatTime(row.ts),
    `turn ${row.turn}`,
    row.step,
    row.role ?? '',
    row.model ?? '',
  ]
    .filter(Boolean)
    .join(' · ')

  const details: [string, unknown][] = [
    ['input', row.input_summary],
    ['output', row.output],
    ['tool calls', row.tool_calls],
    ['violations', row.violations],
    ['findings', row.findings],
    ['chosen plan', row.chosen_plan],
  ]

  return (
    <li className="trace-entry">
      <div className="trace-head">
        <span className={`badge badge-${row.status}`}>{row.status}</span>
        <span className="trace-summary">{summary}</span>
        <span className="trace-meta">
          {row.duration_ms !== null && formatDurationMs(row.duration_ms)}
          {row.total_tokens !== null && ` · ${row.total_tokens} tok`}
        </span>
      </div>
      {details.some(([, v]) => v !== null && v !== undefined && v !== '') && (
        <details>
          <summary>details</summary>
          {details
            .filter(([, v]) => v !== null && v !== undefined && v !== '')
            .map(([label, value]) => (
              <div key={label} className="trace-detail">
                <strong>{label}</strong>
                <pre>{typeof value === 'string' ? value : JSON.stringify(value, null, 2)}</pre>
              </div>
            ))}
        </details>
      )}
    </li>
  )
}

function RunDetail() {
  const { runId = '' } = useParams()
  const [run, setRun] = useState<Run | null>(null)
  const [trace, setTrace] = useState<TraceRow[] | null>(null)
  const [plan, setPlan] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [resuming, setResuming] = useState(false)
  const [resumeError, setResumeError] = useState<string | null>(null)
  const navigate = useNavigate()

  useEffect(() => {
    let cancelled = false
    let timer: number | undefined

    const tick = () => {
      const runP = getRun(runId).catch((e: unknown) => e as Error)
      const traceP = getRunTrace(runId).catch((e: unknown) => e as Error)
      const planP = getRunPlan(runId).catch((e: unknown) => e as Error)
      void Promise.all([runP, traceP, planP]).then(
        ([runRes, traceRes, planRes]) => {
          if (cancelled) return
          // keep polling while the run row is not registered yet (404) or running
          let active = true
          if (runRes instanceof Error) {
            if (!(runRes instanceof HttpError && runRes.status === 404)) {
              setError(runRes.message)
            }
          } else {
            setError(null)
            setRun(runRes)
            active = runRes.status === 'running'
          }
          if (!(traceRes instanceof Error)) {
            setTrace(traceRes.rows)
          }
          if (!(planRes instanceof Error)) {
            setPlan(planRes.plan)
          }
          if (active) {
            timer = window.setTimeout(tick, 3000)
          }
        },
      )
    }

    setRun(null)
    setTrace(null)
    setPlan(null)
    setError(null)
    tick()
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [runId])

  const exportRunJson = () => {
    if (run === null) return
    const payload = { run, trace: trace ?? [] }
    const blob = new Blob([JSON.stringify(payload, null, 2)], {
      type: 'application/json',
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `run-${run.run_id}.json`
    a.click()
    URL.revokeObjectURL(url)
  }

  const resumeRun = () => {
    if (run === null) return
    setResuming(true)
    setResumeError(null)
    createRun(null, 'code', run.run_id)
      .then((newRun) => navigate(`/runs/${newRun.run_id}`))
      .catch((e: unknown) =>
        setResumeError(e instanceof Error ? e.message : String(e)),
      )
      .finally(() => setResuming(false))
  }

  return (
    <section id="page">
      <p>
        <Link to="/">← all runs</Link>
      </p>

      {error !== null && <p className="error">Failed to load run: {error}</p>}

      {run === null && error === null && <p>Loading…</p>}

      {run !== null && (
        <>
          <div className="page-header">
            <h2>
              Run <code>{shortId(run.run_id)}</code>{' '}
              <span className={`badge badge-${run.status}`}>{run.status}</span>
            </h2>
            {run.pr_url !== null && (
              <a href={run.pr_url} target="_blank" rel="noreferrer">
                PR #{run.pr_number}
              </a>
            )}
            <button onClick={exportRunJson} disabled={trace === null}>
              Export JSON
            </button>
          </div>
          <p className="run-meta">
            started {formatTime(run.created_at)}
            {run.completed_at !== null &&
              ` · took ${formatSpan(run.created_at, run.completed_at)}`}
          </p>
          <pre className="run-spec">{run.spec}</pre>
          {plan !== null && (
            <>
              <h2 className="trace-title">Saved plan</h2>
              <pre className="run-spec">{plan}</pre>
              {run.status === 'planned' && (
                <div className="plan-resume">
                  <button onClick={resumeRun} disabled={resuming}>
                    {resuming ? 'Starting…' : 'Run code phase'}
                  </button>
                  <span>
                    or via CLI:{' '}
                    <code>
                      .venv/bin/python main.py --mode code --from-run{' '}
                      {run.run_id}
                    </code>
                  </span>
                  {resumeError !== null && (
                    <span className="error">{resumeError}</span>
                  )}
                </div>
              )}
            </>
          )}
        </>
      )}

      {trace === null && error === null ? (
        <p>Loading trace…</p>
      ) : (
        trace !== null && (
          <>
            <h2 className="trace-title">Trace ({trace.length} rows)</h2>
            <ul className="trace-list">
              {trace.map((row, i) => (
                <TraceEntry key={i} row={row} />
              ))}
            </ul>
          </>
        )
      )}
    </section>
  )
}

export default RunDetail
