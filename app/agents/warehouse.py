"""Google ADK WarehouseAgent implementation."""

from __future__ import annotations

from typing import AsyncGenerator

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import ConfigDict

from app.db import ReliefDatabase
from app.models import ReliefJob, WarehouseBid
from app.ws import EventEmitter


class WarehouseAgent(BaseAgent):
    """ADK agent representing a Hyderabad disaster relief warehouse."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    warehouse_id: str
    db: ReliefDatabase
    emitter: EventEmitter

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        job = ReliefJob.model_validate(ctx.session.state["job"])
        wh = await self.db.get_warehouse(self.warehouse_id)

        if wh is None:
            bid = WarehouseBid(
                job_id=job.id,
                warehouse_id=self.warehouse_id,
                warehouse_name=self.warehouse_id,
                eligible=False,
                reason="Warehouse not found",
            )
        else:
            available = int(wh.inventory.get(job.supply_type.value, 0))
            if not wh.active:
                bid = WarehouseBid(
                    job_id=job.id,
                    warehouse_id=wh.id,
                    warehouse_name=wh.name,
                    eligible=False,
                    reason="Warehouse is inactive",
                    risk=wh.local_risk,
                    capacity=available,
                )
            elif available < job.quantity:
                bid = WarehouseBid(
                    job_id=job.id,
                    warehouse_id=wh.id,
                    warehouse_name=wh.name,
                    eligible=False,
                    reason=(
                        f"Insufficient {job.supply_type.value} stock: "
                        f"available={available}, requested={job.quantity}"
                    ),
                    risk=wh.local_risk,
                    capacity=available,
                )
            else:
                cost = round(wh.handling_cost_per_unit * job.quantity, 2)
                eta = round(wh.loading_eta_minutes + (job.quantity / 500.0) * 2.0, 2)
                bid = WarehouseBid(
                    job_id=job.id,
                    warehouse_id=wh.id,
                    warehouse_name=wh.name,
                    eligible=True,
                    cost=cost,
                    eta_minutes=eta,
                    risk=wh.local_risk,
                    capacity=available,
                )

        await self.db.save_warehouse_bid(bid)
        event_type = (
            "WAREHOUSE_BID_SUBMITTED" if bid.eligible else "WAREHOUSE_BID_DECLINED"
        )
        await self.emitter.emit(
            job_id=job.id,
            event_type=event_type,
            agent=self.name,
            payload=bid.model_dump(mode="json"),
        )

        bids = list(ctx.session.state.get("warehouse_bids", []))
        bids.append(bid.model_dump(mode="json"))
        ctx.session.state["warehouse_bids"] = bids

        summary = (
            f"Warehouse {bid.warehouse_id} bid eligible={bid.eligible} "
            f"cost={bid.cost} eta={bid.eta_minutes} risk={bid.risk} cap={bid.capacity}"
        )
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary)]),
            actions=EventActions(state_delta={"warehouse_bids": bids}),
        )
