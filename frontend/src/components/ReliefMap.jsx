import React, { useEffect, useRef } from 'react'
import L from 'leaflet'

const HYDERABAD_CENTER = [17.395, 78.46]

function vehicleColor(status) {
  if (status === 'available') return '#22d3ee'
  if (status === 'dispatched') return '#10b981'
  if (status === 'broken_down') return '#f43f5e'
  return '#f59e0b'
}

export default function ReliefMap({
  warehouses,
  vehicles,
  shelters,
  hazards,
  activeRoute,
  routeTone = 'awarded',
  floodPickMode,
  onPickFloodLocation,
}) {
  const containerRef = useRef(null)
  const mapRef = useRef(null)
  const layersRef = useRef({
    hazards: null,
    routes: null,
    warehouses: null,
    shelters: null,
    vehicles: null,
  })
  const floodPickRef = useRef(floodPickMode)
  const onPickRef = useRef(onPickFloodLocation)

  useEffect(() => {
    floodPickRef.current = floodPickMode
    onPickRef.current = onPickFloodLocation
  }, [floodPickMode, onPickFloodLocation])

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return

    const map = L.map(containerRef.current, {
      center: HYDERABAD_CENTER,
      zoom: 11,
      zoomControl: true,
    })

    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap contributors',
      maxZoom: 19,
    }).addTo(map)

    layersRef.current.hazards = L.layerGroup().addTo(map)
    layersRef.current.routes = L.layerGroup().addTo(map)
    layersRef.current.warehouses = L.layerGroup().addTo(map)
    layersRef.current.shelters = L.layerGroup().addTo(map)
    layersRef.current.vehicles = L.layerGroup().addTo(map)

    map.on('click', (e) => {
      if (floodPickRef.current && onPickRef.current) {
        onPickRef.current(e.latlng.lat, e.latlng.lng)
      }
    })

    mapRef.current = map
    return () => {
      map.remove()
      mapRef.current = null
    }
  }, [])

  // Render hazard zones as translucent red circles
  useEffect(() => {
    const group = layersRef.current.hazards
    if (!group) return
    group.clearLayers()
    hazards.forEach((hz) => {
      L.circle([hz.lat, hz.lon], {
        radius: hz.radius_km * 1000,
        color: '#f43f5e',
        weight: 1.5,
        fillColor: '#ef4444',
        fillOpacity: Math.min(0.45, 0.14 + hz.severity * 0.28),
      })
        .bindPopup(
          `<b>${hz.name}</b><br/>Severity: ${Math.round(hz.severity * 100)}%<br/>Radius: ${hz.radius_km} km`
        )
        .addTo(group)
    })
  }, [hazards])

  // Render awarded / replayed route polyline
  useEffect(() => {
    const group = layersRef.current.routes
    if (!group) return
    group.clearLayers()
    if (!activeRoute || activeRoute.length < 2) return

    const color =
      routeTone === 'vetoed'
        ? '#f43f5e'
        : routeTone === 'proposed'
        ? '#f59e0b'
        : '#22d3ee'

    L.polyline(activeRoute, {
      color,
      weight: 5,
      opacity: 0.9,
      dashArray: routeTone === 'proposed' ? '8 6' : null,
    }).addTo(group)
  }, [activeRoute, routeTone])

  // Render warehouses
  useEffect(() => {
    const group = layersRef.current.warehouses
    if (!group) return
    group.clearLayers()
    warehouses.forEach((wh) => {
      const icon = L.divIcon({
        className: 'custom-wh-icon',
        html: `<div style="width:22px;height:22px;background:#4f46e5;border:2px solid #c7d2fe;border-radius:4px;display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;font-weight:700;box-shadow:0 0 10px rgba(79,70,229,0.7);">W</div>`,
        iconSize: [22, 22],
        iconAnchor: [11, 11],
      })
      L.marker([wh.lat, wh.lon], { icon })
        .bindPopup(
          `<b>${wh.name}</b><br/>${wh.area}<br/>Food/Water: ${wh.inventory.food_water}<br/>Medical: ${wh.inventory.medical}<br/>Shelter Kits: ${wh.inventory.shelter_kits}`
        )
        .addTo(group)
    })
  }, [warehouses])

  // Render shelters
  useEffect(() => {
    const group = layersRef.current.shelters
    if (!group) return
    group.clearLayers()
    shelters.forEach((sh) => {
      const icon = L.divIcon({
        className: 'custom-sh-icon',
        html: `<div style="width:22px;height:22px;background:#d97706;border:2px solid #fde68a;transform:rotate(45deg);display:flex;align-items:center;justify-content:center;box-shadow:0 0 10px rgba(245,158,11,0.7);"><span style="transform:rotate(-45deg);color:#fff;font-size:11px;font-weight:700;">S</span></div>`,
        iconSize: [22, 22],
        iconAnchor: [11, 11],
      })
      L.marker([sh.lat, sh.lon], { icon })
        .bindPopup(
          `<b>${sh.name}</b><br/>Pop: ${sh.population} | Priority: ${sh.priority}<br/>Demand FW/Med/Kits: ${sh.active_demand.food_water}/${sh.active_demand.medical}/${sh.active_demand.shelter_kits}`
        )
        .addTo(group)
    })
  }, [shelters])

  // Render vehicles with live status
  useEffect(() => {
    const group = layersRef.current.vehicles
    if (!group) return
    group.clearLayers()
    vehicles.forEach((v) => {
      const col = vehicleColor(v.status)
      const icon = L.divIcon({
        className: 'custom-veh-icon',
        html: `<div style="width:18px;height:18px;background:${col};border:2px solid #090d16;border-radius:50%;display:flex;align-items:center;justify-content:center;color:#090d16;font-size:9px;font-weight:800;box-shadow:0 0 8px ${col};">${v.id.replace('veh-', '')}</div>`,
        iconSize: [18, 18],
        iconAnchor: [9, 9],
      })
      L.marker([v.lat, v.lon], { icon })
        .bindPopup(
          `<b>${v.name}</b> (${v.id})<br/>Type: ${v.vehicle_type}<br/>Status: <b>${v.status}</b><br/>Capacity: ${v.capacity} | Speed: ${v.speed_kmh} km/h`
        )
        .addTo(group)
    })
  }, [vehicles])

  return (
    <div
      className="map-stage dark-tiles"
      style={{ cursor: floodPickMode ? 'crosshair' : 'grab' }}
      data-testid="relief-map"
    >
      {floodPickMode && (
        <div className="map-overlay-banner">
          Click anywhere on the map to inject a road flood hazard zone
        </div>
      )}
      <div ref={containerRef} style={{ height: '100%', width: '100%' }} />
      <div className="map-legend">
        <span className="legend-item">
          <span className="dot" style={{ background: '#4f46e5' }} /> Warehouse
        </span>
        <span className="legend-item">
          <span className="dot" style={{ background: '#d97706' }} /> Shelter
        </span>
        <span className="legend-item">
          <span className="dot" style={{ background: '#22d3ee' }} /> Vehicle (Free)
        </span>
        <span className="legend-item">
          <span className="dot" style={{ background: '#10b981' }} /> Dispatched
        </span>
        <span className="legend-item">
          <span className="dot" style={{ background: '#f43f5e' }} /> Broken / Flood
        </span>
      </div>
    </div>
  )
}
