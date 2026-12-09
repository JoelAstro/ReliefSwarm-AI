"""Plain-language timeline builder for job replay UI."""

from __future__ import annotations

from app.models import AuctionEvent, TimelineEvent


def explain_event_why(event: AuctionEvent) -> str:
    """Return a concise, plain-language 'why' explanation for a persisted AuctionEvent."""
    et = event.event_type
    p = event.payload

    if et == "AUCTION_STARTED":
        job = p.get("job", {})
        return (
            f"Coordinator opened a Contract Net auction for {job.get('quantity')} units of "
            f"{job.get('supply_type')} to {job.get('shelter_id')} with risk threshold "
            f"{p.get('risk_threshold')}."
        )
    if et == "CFP_BROADCAST":
        return (
            f"Coordinator broadcast Call For Proposals to {len(p.get('recipients', []))} "
            f"warehouse and vehicle agents so they can bid independently."
        )
    if et == "WAREHOUSE_BID_SUBMITTED":
        return (
            f"{p.get('warehouse_name', p.get('warehouse_id'))} bid handling cost "
            f"₹{p.get('cost')} and {p.get('eta_minutes')} min loading time with "
            f"{p.get('capacity')} units available."
        )
    if et == "WAREHOUSE_BID_DECLINED":
        return (
            f"{p.get('warehouse_name', p.get('warehouse_id'))} declined to bid: "
            f"{p.get('reason', 'ineligible')}."
        )
    if et == "WEATHER_ASSESSED":
        return (
            f"WeatherAgent assessed {p.get('location_id')}: rainfall {p.get('rainfall_mm')} mm, "
            f"wind {p.get('wind_speed_kmh')} km/h -> hazard score {p.get('weather_hazard_score')}."
        )
    if et == "VEHICLE_BID_SUBMITTED":
        return (
            f"{p.get('vehicle_name', p.get('vehicle_id'))} bid for {p.get('warehouse_id')}: "
            f"distance {p.get('distance_km')} km, ETA {p.get('eta_minutes')} min, "
            f"cost ₹{p.get('cost')}, route risk {p.get('risk')}."
        )
    if et == "VEHICLE_BID_DECLINED":
        return (
            f"{p.get('vehicle_name', p.get('vehicle_id'))} declined to bid: "
            f"{p.get('reason', 'ineligible')}."
        )
    if et == "BIDS_EVALUATED":
        return (
            f"Coordinator paired {p.get('eligible_warehouse_bids')} warehouse bids and "
            f"{p.get('eligible_vehicle_bids')} vehicle bids into "
            f"{p.get('candidate_combinations')} ranked combination(s)."
        )
    if et == "AWARD_PROPOSED":
        cand = p.get("candidate", {})
        return (
            f"Attempt #{p.get('attempt')}: Coordinator proposed "
            f"{cand.get('warehouse_name')} + {cand.get('vehicle_name')} "
            f"(score={cand.get('score')}, risk={cand.get('route_risk')}) to SkepticAgent."
        )
    if et in {"SKEPTIC_VETO", "SKEPTIC_APPROVED"}:
        return str(p.get("explanation") or p.get("reason") or et)
    if et == "AUCTION_AWARDED":
        return str(p.get("summary") or "Coordinator awarded the winning dispatch.")
    if et == "AUCTION_FAILED":
        return str(p.get("summary") or "Auction ended without a safe eligible award.")
    if et == "CHAOS_INJECTED":
        return (
            f"ChaosAgent injected {p.get('chaos_type')} targeting {p.get('target_id')}, "
            f"disrupting the active dispatch."
        )
    if et == "AWARD_REVOKED":
        return (
            f"Coordinator cancelled the prior award ({p.get('released_warehouse_id')} + "
            f"{p.get('released_vehicle_id')}) and released locked resources due to {p.get('chaos_type')}."
        )
    if et == "REAUCTION_STARTED":
        return (
            f"Coordinator started re-auction #{p.get('replan_count')} after "
            f"{p.get('chaos_type')} ({p.get('chaos_target_id')})."
        )
    if et == "DRIVER_NOTIFIED":
        return (
            f"Dispatched assignment message to driver of {p.get('vehicle_id')} "
            f"for pickup at {p.get('warehouse_id')} -> {p.get('shelter_id')}."
        )
    if et == "DRIVER_ACCEPTED":
        return f"Driver of {p.get('vehicle_id')} accepted the dispatch assignment."
    if et == "DRIVER_DECLINED":
        return (
            f"Driver of {p.get('vehicle_id')} declined the assignment; "
            f"Coordinator is revoking and re-auctioning."
        )
    if et == "DRIVER_TIMEOUT":
        return (
            f"Driver of {p.get('vehicle_id')} did not reply within the timeout window; "
            f"Coordinator is revoking and re-auctioning."
        )
    return f"{event.agent} emitted {et}."


def build_job_timeline(events: list[AuctionEvent]) -> list[TimelineEvent]:
    """Convert ordered AuctionEvents into TimelineEvents with plain-language 'why' explanations."""
    return [
        TimelineEvent(
            event_id=ev.event_id,
            job_id=ev.job_id,
            sequence=ev.sequence,
            event_type=ev.event_type,
            agent=ev.agent,
            timestamp=ev.timestamp,
            why=explain_event_why(ev),
            payload=ev.payload,
        )
        for ev in events
    ]
