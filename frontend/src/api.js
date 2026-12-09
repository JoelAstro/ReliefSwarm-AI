const DEFAULT_API_URL = 'http://127.0.0.1:8000'

export const API_URL = (import.meta.env.VITE_API_URL || DEFAULT_API_URL).replace(/\/+$/, '')
const ADMIN_TOKEN = import.meta.env.VITE_ADMIN_TOKEN || ''

export function getWsUrl(path = '/ws/events') {
  const base = API_URL.replace(/^http:/i, 'ws:').replace(/^https:/i, 'wss:')
  return `${base}${path}`
}

async function request(path, options = {}) {
  const res = await fetch(`${API_URL}${path}`, {
    headers: {
      'Content-Type': 'application/json',
      ...(ADMIN_TOKEN ? { 'X-Admin-Token': ADMIN_TOKEN } : {}),
      ...(options.headers || {}),
    },
    ...options,
  })
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`
    try {
      const errBody = await res.json()
      if (errBody?.detail) detail = errBody.detail
    } catch {
      // keep default status text
    }
    throw new Error(detail)
  }
  return res.json()
}

export const api = {
  health: () => request('/health'),
  warehouses: () => request('/warehouses'),
  vehicles: () => request('/vehicles'),
  shelters: () => request('/shelters'),
  hazards: () => request('/hazards'),
  jobs: () => request('/jobs'),
  jobResult: (jobId) => request(`/jobs/${jobId}`),
  jobTimeline: (jobId) => request(`/jobs/${jobId}/timeline`),
  events: (jobId) => request(jobId ? `/events?job_id=${encodeURIComponent(jobId)}` : '/events'),
  createJob: (payload) => request('/jobs', { method: 'POST', body: JSON.stringify(payload) }),
  intake: (payload) => request('/intake', { method: 'POST', body: JSON.stringify(payload) }),
  floodRoad: (payload) =>
    request('/chaos/road-flood', { method: 'POST', body: JSON.stringify(payload) }),
  breakVehicle: (vehicleId) =>
    request(`/chaos/vehicle-breakdown/${encodeURIComponent(vehicleId)}`, { method: 'POST' }),
  depleteWarehouse: (warehouseId, supplyType = null) =>
    request(`/chaos/warehouse-depleted/${encodeURIComponent(warehouseId)}`, {
      method: 'POST',
      body: JSON.stringify({ supply_type: supplyType || null }),
    }),
  runBenchmark: (payload) =>
    request('/benchmark', { method: 'POST', body: JSON.stringify(payload) }),
  latestBenchmark: () => request('/benchmark/latest'),
  runDemo: () => request('/demo/run', { method: 'POST' }),
  reset: () => request('/reset', { method: 'POST' }),
}
