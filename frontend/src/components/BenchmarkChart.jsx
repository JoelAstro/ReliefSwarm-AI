import React from 'react'

function ComparisonBar({ label, swarmVal, naiveVal, maxVal, unit = '' }) {
  const swarmPct = Math.min(100, Math.round((swarmVal / Math.max(maxVal, 1)) * 100))
  const naivePct = Math.min(100, Math.round((naiveVal / Math.max(maxVal, 1)) * 100))

  return (
    <div className="bar-row">
      <div className="row" style={{ justifyContent: 'space-between' }}>
        <span>{label}</span>
        <span style={{ color: '#94a3b8' }}>
          Swarm <b style={{ color: '#22d3ee' }}>{swarmVal}{unit}</b> vs Naive{' '}
          <b style={{ color: '#f59e0b' }}>{naiveVal}{unit}</b>
        </span>
      </div>
      <div className="bar-track">
        <div className="bar-fill-swarm" style={{ width: `${swarmPct}%` }} />
      </div>
      <div className="bar-track">
        <div className="bar-fill-naive" style={{ width: `${naivePct}%` }} />
      </div>
    </div>
  )
}

export default function BenchmarkChart({ benchmark, loading, onRunBenchmark }) {
  const swarm = benchmark?.swarm
  const naive = benchmark?.naive

  const maxEta = Math.max(
    swarm?.average_delivery_eta_minutes || 0,
    naive?.average_delivery_eta_minutes || 0,
    60
  )
  const maxDispatch = Math.max(
    swarm?.average_dispatch_time_ms || 0,
    naive?.average_dispatch_time_ms || 0,
    50
  )
  const maxReplan = Math.max(
    swarm?.average_replan_time_ms || 0,
    naive?.average_replan_time_ms || 0,
    50
  )

  return (
    <div className="card">
      <div className="card-title">
        <span>Swarm vs Naive Benchmark</span>
        <button
          type="button"
          className="primary"
          disabled={loading}
          onClick={onRunBenchmark}
        >
          {loading ? 'Running...' : 'Run benchmark'}
        </button>
      </div>

      {!benchmark ? (
        <div style={{ color: '#94a3b8', fontSize: 11 }}>
          No benchmark run recorded yet. Click &ldquo;Run benchmark&rdquo; to compare Contract Net Swarm vs. naive nearest.
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div style={{ fontSize: 11, color: '#94a3b8' }}>
            Jobs: <b>{benchmark.num_jobs}</b> | Chaos Prob: <b>{benchmark.chaos_probability}</b> | Seed:{' '}
            <b>{benchmark.seed}</b>
          </div>
          <ComparisonBar
            label="Safe Routes (%)"
            swarmVal={swarm.safe_route_percentage}
            naiveVal={naive.safe_route_percentage}
            maxVal={100}
            unit="%"
          />
          <ComparisonBar
            label="Failure Rate (%)"
            swarmVal={swarm.failure_rate}
            naiveVal={naive.failure_rate}
            maxVal={100}
            unit="%"
          />
          <ComparisonBar
            label="Avg Delivery ETA"
            swarmVal={swarm.average_delivery_eta_minutes}
            naiveVal={naive.average_delivery_eta_minutes}
            maxVal={maxEta}
            unit="m"
          />
          <ComparisonBar
            label="Avg Dispatch Time"
            swarmVal={swarm.average_dispatch_time_ms}
            naiveVal={naive.average_dispatch_time_ms}
            maxVal={maxDispatch}
            unit="ms"
          />
          <ComparisonBar
            label="Avg Re-plan Time"
            swarmVal={swarm.average_replan_time_ms}
            naiveVal={naive.average_replan_time_ms}
            maxVal={maxReplan}
            unit="ms"
          />
        </div>
      )}
    </div>
  )
}
