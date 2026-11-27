import { useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { createRun, listRuns, type Run, type RunMode } from '../api'
import { formatSpan, formatTime, shortId, specSummary } from '../format'

function RunsList() {
  const [runs, setRuns] = useState<Run[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [spec, setSpec] = useState('')
  const [mode, setMode] = useState<RunMode>('all')
  const [starting, setStarting] = useState(false)
  const [startError, setStartError] = useState<string | null>(null)
  const navigate = useNavigate()

  const load = () => {
    setError(null)
    listRuns()
      .then(setRuns)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  }

  useEffect(load, [])

  const startRun = () => {
    setStarting(true)
    setStartError(null)
    createRun(spec, mode)
      .then((newRun) => navigate(`/runs/${newRun.run_id}`))
      .catch((e: unknown) =>
        setStartError(e instanceof Error ? e.message : String(e)),
      )
      .finally(() => setStarting(false))
  }

  return (
    <section id="page">
      <div className="page-header">
        <h2>Runs</h2>
        <button onClick={load} disabled={runs === null && error === null}>
          Refresh
        </button>
      </div>

      <form
        className="new-run"
        onSubmit={(e) => {
          e.preventDefault()
          startRun()
        }}
      >
        <label htmlFor="new-run-spec">Spec</label>
        <textarea
          id="new-run-spec"
          rows={4}
          value={spec}
          onChange={(e) => setSpec(e.target.value)}
          placeholder="Describe the change, e.g. Build a Go API with GET /health…"
        />
        <div className="new-run-controls">
          <label htmlFor="new-run-mode">Mode</label>
          <select
            id="new-run-mode"
            value={mode}
            onChange={(e) => setMode(e.target.value as RunMode)}
          >
            <option value="all">Full run (plan + code + PR)</option>
            <option value="plan">Plan only</option>
          </select>
          <button type="submit" disabled={starting || spec.trim() === ''}>
            {starting ? 'Starting…' : 'Start run'}
          </button>
        </div>
        {startError !== null && (
          <p className="error">Failed to start run: {startError}</p>
        )}
      </form>

      {error !== null && <p className="error">Failed to load runs: {error}</p>}
      {runs === null && error === null && <p>Loading…</p>}

      {runs !== null && runs.length === 0 && <p>No runs yet.</p>}

      {runs !== null && runs.length > 0 && (
        <table className="runs-table">
          <thead>
            <tr>
              <th>Run</th>
              <th>Status</th>
              <th>Spec</th>
              <th>Created</th>
              <th>Duration</th>
              <th>PR</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.run_id}>
                <td>
                  <Link to={`/runs/${run.run_id}`}>
                    <code>{shortId(run.run_id)}</code>
                  </Link>
                </td>
                <td>
                  <span className={`badge badge-${run.status}`}>{run.status}</span>
                </td>
                <td className="spec-cell">{specSummary(run.spec)}</td>
                <td>{formatTime(run.created_at)}</td>
                <td>
                  {run.completed_at !== null
                    ? formatSpan(run.created_at, run.completed_at)
                    : '—'}
                </td>
                <td>
                  {run.pr_url !== null ? (
                    <a href={run.pr_url} target="_blank" rel="noreferrer">
                      #{run.pr_number}
                    </a>
                  ) : (
                    '—'
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}

export default RunsList
