import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, getWsUrl } from './api'
import ReliefMap from './components/ReliefMap'
import BenchmarkChart from './components/BenchmarkChart'

export default function App() {
  const [warehouses, setWarehouses] = useState([])
  const [vehicles, setVehicles] = useState([])
  const [shelters, setShelters] = useState([])
  const [hazards, setHazards] = useState([])
  const [jobs, setJobs] = useState([])
  const [events, setEvents] = useState([])
  const [benchmark, setBenchmark] = useState(null)

  const [wsStatus, setWsStatus] = useState('reconnecting')
  const [loadingAction, setLoadingAction] = useState('')
  const [errorMsg, setErrorMsg] = useState('')

  // Request / Intake state
  const [requestTab, setRequestTab] = useState('intake')
  const [intakeText, setIntakeText] = useState(
    '200 families at Charminar camp need water and rice, urgent'
  )
  const [formState, setFormState] = useState({
    shelter_id: 'sh-musi-east',
    supply_type: 'food_water',
    quantity: 700,
    priority: 'critical',
    risk_threshold: 0.65,
  })

  // Chaos state
  const [floodPickMode, setFloodPickMode] = useState(false)
  const [floodRadius, setFloodRadius] = useState(4.5)
  const [floodSeverity, setFloodSeverity] = useState(0.95)
  const [selectedVehicleId, setSelectedVehicleId] = useState('veh-7')
  const [selectedWarehouseId, setSelectedWarehouseId] = useState('wh-uppal')

  // Active route, Skeptic verdict, Replay timeline
  const [selectedJobId, setSelectedJobId] = useState('')
  const [timeline, setTimeline] = useState([])
  const [replayIndex, setReplayIndex] = useState(-1)
  const [liveRoute, setLiveRoute] = useState([])
  const [liveRouteTone, setLiveRouteTone] = useState('awarded')
  const [latestSkeptic, setLatestSkeptic] = useState(null)

  const reconnectTimerRef = useRef(null)

  const refreshWorld = useCallback(async () => {
    try {
      const [wh, veh, sh, hz, jb] = await Promise.all([
        api.warehouses(),
        api.vehicles(),
        api.shelters(),
        api.hazards(),
        api.jobs(),
      ])
      setWarehouses(wh)
      setVehicles(veh)
      setShelters(sh)
      setHazards(hz)
      setJobs(jb)
      if (jb.length > 0 && !selectedJobId) {
        setSelectedJobId(jb[0].id)
      }
    } catch (err) {
      setErrorMsg(err.message || 'Failed to load Relief Bazaar state')
    }
  }, [selectedJobId])

  const loadBenchmark = useCallback(async () => {
    try {
      const latest = await api.latestBenchmark()
      setBenchmark(latest)
    } catch {
      // No benchmark recorded yet
    }
  }, [])

  const loadTimelineForJob = useCallback(async (jobId) => {
    if (!jobId) return
    try {
      const tl = await api.jobTimeline(jobId)
      setTimeline(tl)
      setReplayIndex(tl.length > 0 ? tl.length - 1 : -1)
    } catch {
      // Ignore if job has no timeline yet
    }
  }, [])

  useEffect(() => {
    refreshWorld()
    loadBenchmark()
  }, [refreshWorld, loadBenchmark])

  useEffect(() => {
    if (selectedJobId) {
      loadTimelineForJob(selectedJobId)
    }
  }, [selectedJobId, loadTimelineForJob])

  // Auto-reconnecting WebSocket to /ws/events
  useEffect(() => {
    let ws = null
    let cancelled = false
    let retryMs = 800

    function connect() {
      if (cancelled) return
      setWsStatus('reconnecting')
      ws = new WebSocket(getWsUrl('/ws/events'))

      ws.onopen = () => {
        if (cancelled) return
        retryMs = 800
        setWsStatus('connected')
      }

      ws.onmessage = (evt) => {
        try {
          const parsed = JSON.parse(evt.data)
          setEvents((prev) => [parsed, ...prev].slice(0, 120))

          if (parsed.event_type === 'SKEPTIC_VETO' || parsed.event_type === 'SKEPTIC_APPROVED') {
            setLatestSkeptic(parsed.payload)
          }
          if (parsed.event_type === 'AWARD_PROPOSED') {
            const geom = parsed.payload?.candidate?.route_geometry
            if (geom?.length >= 2) {
              setLiveRoute(geom)
              setLiveRouteTone('proposed')
            }
          }
          if (parsed.event_type === 'AUCTION_AWARDED') {
            const geom = parsed.payload?.awarded_combination?.route_geometry
            if (geom?.length >= 2) {
              setLiveRoute(geom)
              setLiveRouteTone('awarded')
            }
            setSelectedJobId(parsed.job_id)
            refreshWorld()
            loadTimelineForJob(parsed.job_id)
          }
          if (
            parsed.event_type === 'CHAOS_INJECTED' ||
            parsed.event_type === 'AWARD_REVOKED' ||
            parsed.event_type === 'REAUCTION_STARTED' ||
            parsed.event_type === 'AUCTION_FAILED'
          ) {
            if (
              parsed.event_type === 'AWARD_REVOKED' ||
              parsed.event_type === 'REAUCTION_STARTED' ||
              parsed.event_type === 'AUCTION_FAILED'
            ) {
              setLiveRoute([])
              setLiveRouteTone('vetoed')
            }
            refreshWorld()
            if (parsed.job_id && !parsed.job_id.startsWith('chaos-')) {
              loadTimelineForJob(parsed.job_id)
            }
          }
        } catch {
          // ignore malformed frames
        }
      }

      ws.onclose = () => {
        if (cancelled) return
        setWsStatus('disconnected')
        reconnectTimerRef.current = setTimeout(() => {
          retryMs = Math.min(8000, Math.round(retryMs * 1.5))
          connect()
        }, retryMs)
      }

      ws.onerror = () => {
        ws?.close()
      }
    }

    connect()
    return () => {
      cancelled = true
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current)
      ws?.close()
    }
  }, [refreshWorld, loadTimelineForJob])

  // Determine route & skeptic card to display when dragging replay slider
  const replayedState = useMemo(() => {
    if (timeline.length === 0 || replayIndex < 0) {
      return { route: liveRoute, tone: liveRouteTone, currentEvent: null, skeptic: latestSkeptic }
    }
    const slice = timeline.slice(0, replayIndex + 1)
    const currentEvent = slice[slice.length - 1]
    let route = []
    let tone = 'awarded'
    let skeptic = null

    for (const ev of slice) {
      if (ev.event_type === 'AWARD_PROPOSED' && ev.payload?.candidate?.route_geometry?.length >= 2) {
        route = ev.payload.candidate.route_geometry
        tone = 'proposed'
      } else if (ev.event_type === 'SKEPTIC_VETO') {
        skeptic = ev.payload
        tone = 'vetoed'
      } else if (ev.event_type === 'SKEPTIC_APPROVED') {
        skeptic = ev.payload
        tone = 'awarded'
      } else if (
        ev.event_type === 'AUCTION_AWARDED' &&
        ev.payload?.awarded_combination?.route_geometry?.length >= 2
      ) {
        route = ev.payload.awarded_combination.route_geometry
        tone = 'awarded'
      } else if (ev.event_type === 'AWARD_REVOKED' || ev.event_type === 'CHAOS_INJECTED') {
        route = []
        tone = 'vetoed'
      } else if (ev.event_type === 'AUCTION_FAILED') {
        route = []
        tone = 'vetoed'
      }
    }
    const isLatestStep = replayIndex === timeline.length - 1
    return {
      route: route.length >= 2 || isLatestStep ? route : liveRoute,
      tone,
      currentEvent,
      skeptic: skeptic || latestSkeptic,
    }
  }, [timeline, replayIndex, liveRoute, liveRouteTone, latestSkeptic])

  const winningComboIds = useMemo(() => {
    const activeByJob = new Map()
    // events are stored newest-first; iterate oldest -> newest so revocations clear old winners
    for (let i = events.length - 1; i >= 0; i -= 1) {
      const ev = events[i]
      if (ev.event_type === 'AUCTION_AWARDED' && ev.payload?.awarded_combination?.combination_id) {
        activeByJob.set(ev.job_id, ev.payload.awarded_combination.combination_id)
      } else if (ev.event_type === 'AWARD_REVOKED' || ev.event_type === 'AUCTION_FAILED') {
        activeByJob.delete(ev.job_id)
      }
    }
    return new Set(activeByJob.values())
  }, [events])

  async function handleIntakeSubmit(e) {
    e.preventDefault()
    setErrorMsg('')
    setLoadingAction('intake')
    try {
      const res = await api.intake({ text: intakeText })
      setSelectedJobId(res.auction.job_id)
      await refreshWorld()
      await loadTimelineForJob(res.auction.job_id)
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handleJobSubmit(e) {
    e.preventDefault()
    setErrorMsg('')
    setLoadingAction('job')
    try {
      const res = await api.createJob({
        ...formState,
        quantity: Number(formState.quantity),
        risk_threshold: Number(formState.risk_threshold),
      })
      setSelectedJobId(res.job_id)
      await refreshWorld()
      await loadTimelineForJob(res.job_id)
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handlePickFloodLocation(lat, lng) {
    setFloodPickMode(false)
    setErrorMsg('')
    setLoadingAction('chaos')
    try {
      const res = await api.floodRoad({
        lat,
        lng,
        radius_km: Number(floodRadius),
        severity: Number(floodSeverity),
        name: `Map Flood (${lat.toFixed(3)}, ${lng.toFixed(3)})`,
      })
      await refreshWorld()
      if (res.affected_job_ids.length > 0) {
        const jid = res.affected_job_ids[0]
        const reauctionedGeom =
          res.reauctions?.[0]?.awarded_combination?.route_geometry
        if (reauctionedGeom?.length >= 2) {
          setLiveRoute(reauctionedGeom)
          setLiveRouteTone('awarded')
        } else {
          setLiveRoute([])
          setLiveRouteTone('vetoed')
        }
        setSelectedJobId(jid)
        await loadTimelineForJob(jid)
      }
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handleVehicleBreakdown() {
    setErrorMsg('')
    setLoadingAction('chaos')
    try {
      await api.breakVehicle(selectedVehicleId)
      await refreshWorld()
      if (selectedJobId) await loadTimelineForJob(selectedJobId)
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handleWarehouseDepleted() {
    setErrorMsg('')
    setLoadingAction('chaos')
    try {
      await api.depleteWarehouse(selectedWarehouseId)
      await refreshWorld()
      if (selectedJobId) await loadTimelineForJob(selectedJobId)
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handleRunBenchmark() {
    setErrorMsg('')
    setLoadingAction('benchmark')
    try {
      const res = await api.runBenchmark({
        num_jobs: 4,
        chaos_probability: 0.5,
        seed: 42,
      })
      setBenchmark(res)
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handleRunDemo() {
    setErrorMsg('')
    setLoadingAction('demo')
    try {
      const res = await api.runDemo()
      await refreshWorld()
      if (res?.job_id) {
        setSelectedJobId(res.job_id)
        await loadTimelineForJob(res.job_id)
      }
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  async function handleReset() {
    setErrorMsg('')
    setLoadingAction('reset')
    try {
      await api.reset()
      setEvents([])
      setTimeline([])
      setReplayIndex(-1)
      setLiveRoute([])
      setLatestSkeptic(null)
      setSelectedJobId('')
      await refreshWorld()
    } catch (err) {
      setErrorMsg(err.message)
    } finally {
      setLoadingAction('')
    }
  }

  const displayedSkeptic = replayedState.skeptic

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <span className="brand-dot" />
          <span>RELIEF BAZAAR // HYDERABAD CONTROL ROOM</span>
        </div>

        <div className="topbar-actions">
          <span className={`ws-pill ${wsStatus}`} data-testid="ws-indicator">
            WS: {wsStatus.toUpperCase()}
          </span>
          <button
            type="button"
            className="emerald"
            disabled={!!loadingAction}
            onClick={handleRunDemo}
          >
            {loadingAction === 'demo' ? 'Running Demo...' : 'Run demo'}
          </button>
          <button type="button" disabled={!!loadingAction} onClick={handleReset}>
            Reset
          </button>
        </div>
      </header>

      <main className="workspace">
        {/* LEFT PANEL: Intake / New Request + Chaos + Replay Timeline */}
        <section className="sidebar">
          {errorMsg && <div className="error-banner">{errorMsg}</div>}

          <div className="card">
            <div className="card-title">
              <span>Dispatch Request</span>
            </div>
            <div className="tabs">
              <button
                type="button"
                className={requestTab === 'intake' ? 'active' : ''}
                onClick={() => setRequestTab('intake')}
              >
                Free-Text Intake
              </button>
              <button
                type="button"
                className={requestTab === 'form' ? 'active' : ''}
                onClick={() => setRequestTab('form')}
              >
                Structured Form
              </button>
            </div>

            {requestTab === 'intake' ? (
              <form onSubmit={handleIntakeSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <label>
                  Natural Language Emergency Request
                  <textarea
                    rows={3}
                    value={intakeText}
                    onChange={(e) => setIntakeText(e.target.value)}
                    placeholder="200 families at Charminar camp need water and rice, urgent"
                  />
                </label>
                <button type="submit" className="primary" disabled={!!loadingAction}>
                  {loadingAction === 'intake' ? 'Parsing & Auctioning...' : 'Submit Intake'}
                </button>
              </form>
            ) : (
              <form onSubmit={handleJobSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <label>
                  Shelter
                  <select
                    value={formState.shelter_id}
                    onChange={(e) => setFormState({ ...formState, shelter_id: e.target.value })}
                  >
                    {shelters.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name} ({s.id})
                      </option>
                    ))}
                  </select>
                </label>
                <div className="grid-2">
                  <label>
                    Supply
                    <select
                      value={formState.supply_type}
                      onChange={(e) => setFormState({ ...formState, supply_type: e.target.value })}
                    >
                      <option value="food_water">food_water</option>
                      <option value="medical">medical</option>
                      <option value="shelter_kits">shelter_kits</option>
                    </select>
                  </label>
                  <label>
                    Quantity
                    <input
                      type="number"
                      min={1}
                      max={10000}
                      value={formState.quantity}
                      onChange={(e) => setFormState({ ...formState, quantity: e.target.value })}
                    />
                  </label>
                </div>
                <div className="grid-2">
                  <label>
                    Priority
                    <select
                      value={formState.priority}
                      onChange={(e) => setFormState({ ...formState, priority: e.target.value })}
                    >
                      <option value="critical">critical</option>
                      <option value="high">high</option>
                      <option value="medium">medium</option>
                      <option value="low">low</option>
                    </select>
                  </label>
                  <label>
                    Risk Threshold
                    <input
                      type="number"
                      step="0.05"
                      min={0.1}
                      max={1.0}
                      value={formState.risk_threshold}
                      onChange={(e) => setFormState({ ...formState, risk_threshold: e.target.value })}
                    />
                  </label>
                </div>
                <button type="submit" className="primary" disabled={!!loadingAction}>
                  {loadingAction === 'job' ? 'Auctioning...' : 'Broadcast Relief Job'}
                </button>
              </form>
            )}
          </div>

          <div className="card">
            <div className="card-title">
              <span>Chaos Injection</span>
              <span className="badge chaos">Live Re-Plan</span>
            </div>
            <div className="grid-2">
              <label>
                Flood Radius (km)
                <input
                  type="number"
                  step="0.5"
                  min={0.5}
                  max={15}
                  value={floodRadius}
                  onChange={(e) => setFloodRadius(e.target.value)}
                />
              </label>
              <label>
                Severity (0-1)
                <input
                  type="number"
                  step="0.05"
                  min={0.1}
                  max={1.0}
                  value={floodSeverity}
                  onChange={(e) => setFloodSeverity(e.target.value)}
                />
              </label>
            </div>
            <button
              type="button"
              className={`danger ${floodPickMode ? 'active' : ''}`}
              disabled={!!loadingAction}
              onClick={() => setFloodPickMode((v) => !v)}
            >
              {floodPickMode ? 'Cancel Map Flood Pick' : 'Flood a road (click map)'}
            </button>

            <div className="row">
              <select
                style={{ flex: 1 }}
                value={selectedVehicleId}
                onChange={(e) => setSelectedVehicleId(e.target.value)}
              >
                {vehicles.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.id} ({v.status})
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="danger"
                disabled={!!loadingAction}
                onClick={handleVehicleBreakdown}
              >
                Break Vehicle
              </button>
            </div>

            <div className="row">
              <select
                style={{ flex: 1 }}
                value={selectedWarehouseId}
                onChange={(e) => setSelectedWarehouseId(e.target.value)}
              >
                {warehouses.map((w) => (
                  <option key={w.id} value={w.id}>
                    {w.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="danger"
                disabled={!!loadingAction}
                onClick={handleWarehouseDepleted}
              >
                Deplete WH
              </button>
            </div>
          </div>

          <div className="card">
            <div className="card-title">
              <span>Replay Timeline</span>
              <span style={{ fontSize: 10, color: '#94a3b8' }}>
                {timeline.length > 0 ? `${replayIndex + 1} / ${timeline.length}` : '0 steps'}
              </span>
            </div>
            <label>
              Job
              <select
                value={selectedJobId}
                onChange={(e) => setSelectedJobId(e.target.value)}
              >
                <option value="">-- Select job --</option>
                {jobs.map((j) => (
                  <option key={j.id} value={j.id}>
                    {j.id} ({j.shelter_id} - {j.status})
                  </option>
                ))}
              </select>
            </label>
            <input
              type="range"
              min={0}
              max={Math.max(0, timeline.length - 1)}
              value={Math.max(0, replayIndex)}
              disabled={timeline.length === 0}
              onChange={(e) => setReplayIndex(Number(e.target.value))}
              data-testid="replay-slider"
            />
            {replayedState.currentEvent ? (
              <div className="feed-item" data-testid="replay-why">
                <div className="feed-meta">
                  <b>#{replayedState.currentEvent.sequence} {replayedState.currentEvent.event_type}</b>
                  <span>{replayedState.currentEvent.agent}</span>
                </div>
                <div>{replayedState.currentEvent.why}</div>
              </div>
            ) : (
              <div style={{ color: '#94a3b8', fontSize: 11 }}>
                Submit a job or run demo to scrub through event explanations.
              </div>
            )}
          </div>
        </section>

        {/* CENTER: Full-Screen Interactive Leaflet Map */}
        <ReliefMap
          warehouses={warehouses}
          vehicles={vehicles}
          shelters={shelters}
          hazards={hazards}
          activeRoute={replayedState.route}
          routeTone={replayedState.tone}
          floodPickMode={floodPickMode}
          onPickFloodLocation={handlePickFloodLocation}
        />

        {/* RIGHT PANEL: Skeptic Verdict + Live Bid Feed + Benchmark */}
        <section className="sidebar-right">
          <div className="card" data-testid="skeptic-card">
            <div className="card-title">
              <span>Skeptic Verdict</span>
              {displayedSkeptic && (
                <span className={`badge ${displayedSkeptic.vetoed ? 'vetoed' : 'approved'}`}>
                  {displayedSkeptic.vetoed ? 'VETOED' : 'APPROVED'}
                </span>
              )}
            </div>
            {displayedSkeptic ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontSize: 12 }}>
                <div style={{ color: '#94a3b8', fontSize: 11 }}>
                  Rule: <b>{displayedSkeptic.reason_code || 'RISK_CHECK'}</b> | Combo:{' '}
                  <b>{displayedSkeptic.combination_id}</b>
                </div>
                <div>{displayedSkeptic.explanation || displayedSkeptic.reason}</div>
              </div>
            ) : (
              <div style={{ color: '#94a3b8', fontSize: 11 }}>
                Awaiting SkepticAgent safety audit...
              </div>
            )}
          </div>

          <div className="card">
            <div className="card-title">
              <span>Live Bid Feed</span>
              <span style={{ fontSize: 10, color: '#94a3b8' }}>{events.length} events</span>
            </div>
            <div className="feed-list" data-testid="bid-feed">
              {events.length === 0 ? (
                <div style={{ color: '#94a3b8', fontSize: 11 }}>
                  Listening on /ws/events for bids, awards, and chaos alerts...
                </div>
              ) : (
                events.map((ev) => {
                  const p = ev.payload || {}
                  const isBid =
                    ev.event_type === 'WAREHOUSE_BID_SUBMITTED' ||
                    ev.event_type === 'VEHICLE_BID_SUBMITTED'
                  const comboId =
                    ev.event_type === 'VEHICLE_BID_SUBMITTED'
                      ? `${p.warehouse_id}__${p.vehicle_id}`
                      : null
                  const isWinner =
                    ev.event_type === 'AUCTION_AWARDED' ||
                    (comboId && winningComboIds.has(comboId))
                  const isVeto = ev.event_type === 'SKEPTIC_VETO'
                  const isChaos =
                    ev.event_type === 'CHAOS_INJECTED' || ev.event_type === 'AWARD_REVOKED'

                  return (
                    <div
                      key={`${ev.event_id}-${ev.sequence}`}
                      className={`feed-item ${isWinner ? 'winner' : ''} ${
                        isVeto ? 'veto' : ''
                      } ${isChaos ? 'chaos' : ''}`}
                    >
                      <div className="feed-meta">
                        <b>{ev.event_type}</b>
                        <span>{ev.agent}</span>
                      </div>
                      {isBid ? (
                        <div>
                          Cost: <b>₹{p.cost}</b> | ETA: <b>{p.eta_minutes}m</b> | Risk:{' '}
                          <b>{p.risk}</b> | Cap: <b>{p.capacity}</b>
                        </div>
                      ) : ev.event_type === 'AUCTION_AWARDED' ? (
                        <div>
                          <b>WINNER:</b> {p.awarded_combination?.warehouse_id} +{' '}
                          {p.awarded_combination?.vehicle_id} (ETA{' '}
                          {p.awarded_combination?.total_eta_minutes}m, Risk{' '}
                          {p.awarded_combination?.route_risk})
                        </div>
                      ) : (
                        <div>
                          {p.explanation || p.reason || p.summary || `Job ${ev.job_id}`}
                        </div>
                      )}
                    </div>
                  )
                })
              )}
            </div>
          </div>

          <BenchmarkChart
            benchmark={benchmark}
            loading={loadingAction === 'benchmark'}
            onRunBenchmark={handleRunBenchmark}
          />
        </section>
      </main>
    </div>
  )
}
