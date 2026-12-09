"""Driver field dispatch interface: Telegram bot (optional) + built-in SMS simulator."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.agents.coordinator import AuctionOrchestrator
from app.config import settings
from app.db import ReliefDatabase
from app.models import (
    AuctionResult,
    DriverMessage,
    ReliefJob,
    SimInboxRequest,
    SimInboxResponse,
)
from app.ws import EventEmitter

logger = logging.getLogger(__name__)


class FieldDispatchService:
    """Handles driver notifications, accept/decline/timeout re-auctions, and blocked-road reports."""

    def __init__(
        self,
        *,
        db: ReliefDatabase,
        emitter: EventEmitter,
        orchestrator: AuctionOrchestrator,
        telegram_token: str | None = None,
        driver_reply_timeout_seconds: float | None = None,
    ) -> None:
        self.db = db
        self.emitter = emitter
        self.orchestrator = orchestrator
        self.telegram_token = (
            telegram_token if telegram_token is not None else settings.telegram_bot_token
        )
        self.driver_reply_timeout_seconds = (
            driver_reply_timeout_seconds
            if driver_reply_timeout_seconds is not None
            else settings.driver_reply_timeout_seconds
        )
        self._timeout_tasks: dict[str, asyncio.Task[None]] = {}
        self._telegram_app: Any = None
        self._driver_chat_ids: dict[str, int] = {}

    @property
    def mode(self) -> str:
        return "telegram" if self.telegram_token else "sms_simulator"

    async def start(self) -> None:
        """Start Telegram bot polling if TELEGRAM_BOT_TOKEN is configured."""
        if not self.telegram_token:
            return
        try:
            from telegram import Update
            from telegram.ext import (
                Application,
                CallbackQueryHandler,
                CommandHandler,
                ContextTypes,
                MessageHandler,
                filters,
            )

            app = Application.builder().token(self.telegram_token).build()

            async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
                args = context.args or []
                vehicle_id = args[0] if args else "veh-1"
                if update.effective_chat:
                    self._driver_chat_ids[vehicle_id] = update.effective_chat.id
                if update.message:
                    await update.message.reply_text(
                        f"Registered as driver for {vehicle_id}."
                    )

            async def on_callback(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
                query = update.callback_query
                if not query or not query.data:
                    return
                await query.answer()
                parts = query.data.split(":", 2)
                if len(parts) == 3:
                    action, _job_id, vehicle_id = parts
                    reply_num = "1" if action == "accept" else "2"
                    await self.handle_inbox(
                        vehicle_id, SimInboxRequest(message=reply_num)
                    )
                    await query.edit_message_text(
                        f"Recorded driver response: {action.upper()} ({vehicle_id})"
                    )

            async def on_location_or_text(
                update: Update, _context: ContextTypes.DEFAULT_TYPE
            ) -> None:
                msg = update.message
                if not msg:
                    return
                text = (msg.caption or msg.text or "").strip()
                loc = msg.location
                vehicle_id = "veh-1"
                if update.effective_chat:
                    for vid, cid in self._driver_chat_ids.items():
                        if cid == update.effective_chat.id:
                            vehicle_id = vid
                            break
                if loc is not None and "blocked" in text.lower():
                    await self.handle_inbox(
                        vehicle_id,
                        SimInboxRequest(
                            message="blocked",
                            lat=loc.latitude,
                            lng=loc.longitude,
                        ),
                    )
                elif text:
                    await self.handle_inbox(vehicle_id, SimInboxRequest(message=text))

            app.add_handler(CommandHandler("start", cmd_start))
            app.add_handler(CallbackQueryHandler(on_callback))
            app.add_handler(
                MessageHandler(filters.LOCATION | filters.TEXT, on_location_or_text)
            )

            await app.initialize()
            await app.start()
            if app.updater is not None:
                await app.updater.start_polling(drop_pending_updates=True)
            self._telegram_app = app
        except Exception as exc:
            logger.warning("Telegram bot initialization failed; using simulator: %s", exc)
            self._telegram_app = None

    async def shutdown(self) -> None:
        """Cancel pending driver timeout timers and shut down Telegram polling if running."""
        for task in list(self._timeout_tasks.values()):
            task.cancel()
        self._timeout_tasks.clear()

        if self._telegram_app is not None:
            try:
                if self._telegram_app.updater is not None:
                    await self._telegram_app.updater.stop()
                await self._telegram_app.stop()
                await self._telegram_app.shutdown()
            except Exception:
                pass
            self._telegram_app = None

    def cancel_all_timers(self) -> None:
        for task in list(self._timeout_tasks.values()):
            task.cancel()
        self._timeout_tasks.clear()

    async def on_auction_awarded(
        self, job: ReliefJob, result: AuctionResult
    ) -> DriverMessage | None:
        """Send dispatch confirmation request to the winning vehicle's driver."""
        combo = result.awarded_combination
        if combo is None:
            return None

        shelter = await self.db.get_shelter(job.shelter_id)
        shelter_name = shelter.name if shelter else job.shelter_id
        channel = "telegram" if self._telegram_app is not None else "sms_simulator"

        text = (
            f"[DISPATCH {job.id}] Pickup: {combo.warehouse_name} ({combo.warehouse_id}) | "
            f"Destination: {shelter_name} ({job.shelter_id}) | "
            f"Supplies: {job.quantity} {job.supply_type.value} | "
            f"ETA: {combo.total_eta_minutes:.1f} min. "
            f"Reply 1 to Accept or 2 to Decline."
        )
        msg = DriverMessage(
            vehicle_id=combo.vehicle_id,
            job_id=job.id,
            direction="outbound",
            channel=channel,
            text=text,
            status="pending",
        )
        await self.db.save_driver_message(msg)

        # Send via Telegram inline keyboard if bot is active & chat registered
        if (
            self._telegram_app is not None
            and combo.vehicle_id in self._driver_chat_ids
        ):
            try:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup

                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Accept",
                                callback_data=f"accept:{job.id}:{combo.vehicle_id}",
                            ),
                            InlineKeyboardButton(
                                "Decline",
                                callback_data=f"decline:{job.id}:{combo.vehicle_id}",
                            ),
                        ]
                    ]
                )
                await self._telegram_app.bot.send_message(
                    chat_id=self._driver_chat_ids[combo.vehicle_id],
                    text=text,
                    reply_markup=keyboard,
                )
            except Exception as exc:
                logger.warning("Failed sending Telegram message: %s", exc)

        # Start driver reply timeout watcher
        if self.driver_reply_timeout_seconds > 0:
            task = asyncio.create_task(
                self._watch_reply_timeout(
                    message_id=msg.message_id,
                    job_id=job.id,
                    vehicle_id=combo.vehicle_id,
                )
            )
            self._timeout_tasks[msg.message_id] = task

        return msg

    async def _watch_reply_timeout(
        self, *, message_id: str, job_id: str, vehicle_id: str
    ) -> None:
        try:
            await asyncio.sleep(self.driver_reply_timeout_seconds)
            pending = await self.db.get_pending_driver_dispatch(vehicle_id)
            if pending is None or pending.message_id != message_id:
                return
            current_job = await self.db.get_job(job_id)
            if current_job is None or current_job.status.value != "awarded":
                return

            await self.db.update_driver_message_status(message_id, "timed_out")
            await self.db.exclude_vehicle_for_job(
                job_id, vehicle_id, "driver_reply_timeout"
            )
            await self.emitter.emit(
                job_id=job_id,
                event_type="DRIVER_TIMEOUT",
                agent="field_interface",
                payload={
                    "message_id": message_id,
                    "job_id": job_id,
                    "vehicle_id": vehicle_id,
                    "timeout_seconds": self.driver_reply_timeout_seconds,
                },
            )
            await self.orchestrator.reauction_job(
                job_id=job_id,
                chaos_type="driver_timeout",
                chaos_target_id=vehicle_id,
            )
        except asyncio.CancelledError:
            return
        finally:
            self._timeout_tasks.pop(message_id, None)

    async def handle_inbox(
        self, vehicle_id: str, payload: SimInboxRequest
    ) -> SimInboxResponse:
        """Process inbound driver reply (1=Accept, 2=Decline, or location+'blocked')."""
        vehicle = await self.db.get_vehicle(vehicle_id)
        if vehicle is None:
            raise LookupError(f"Unknown vehicle_id: {vehicle_id}")

        text = payload.message.strip()
        lower = text.lower()

        # Check for blocked road report with location (either fields or embedded coords)
        lat, lng = payload.lat, payload.lng
        if (lat is None or lng is None) and "blocked" in lower:
            coord_match = re.search(
                r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", text
            )
            if coord_match:
                lat = float(coord_match.group(1))
                lng = float(coord_match.group(2))

        if "blocked" in lower and lat is not None and lng is not None:
            inbound = DriverMessage(
                vehicle_id=vehicle_id,
                direction="inbound",
                channel="sms_simulator",
                text=text,
                status="reported",
                lat=lat,
                lng=lng,
            )
            await self.db.save_driver_message(inbound)
            chaos_res = await self.orchestrator.inject_chaos(
                {
                    "chaos_type": "road_flood",
                    "lat": lat,
                    "lng": lng,
                    "radius_km": 4.5,
                    "severity": 0.95,
                    "name": f"Driver Blocked Road Report ({vehicle_id})",
                }
            )
            return SimInboxResponse(
                vehicle_id=vehicle_id,
                action="blocked_road_chaos",
                job_id=chaos_res.affected_job_ids[0]
                if chaos_res.affected_job_ids
                else None,
                message=f"Road flood chaos injected at ({lat}, {lng}).",
                chaos_result=chaos_res,
            )

        pending = await self.db.get_pending_driver_dispatch(vehicle_id)
        job_id = pending.job_id if pending else None

        inbound = DriverMessage(
            vehicle_id=vehicle_id,
            job_id=job_id,
            direction="inbound",
            channel="sms_simulator",
            text=text,
            status="reported",
        )
        await self.db.save_driver_message(inbound)

        if pending is None or job_id is None:
            return SimInboxResponse(
                vehicle_id=vehicle_id,
                action="ignored",
                message="No pending dispatch assignment for this vehicle.",
            )

        # Cancel pending timeout watcher
        timer = self._timeout_tasks.pop(pending.message_id, None)
        if timer is not None:
            timer.cancel()

        if lower in {"1", "accept", "yes", "ok"}:
            await self.db.update_driver_message_status(pending.message_id, "accepted")
            await self.emitter.emit(
                job_id=job_id,
                event_type="DRIVER_ACCEPTED",
                agent="field_interface",
                payload={
                    "message_id": pending.message_id,
                    "job_id": job_id,
                    "vehicle_id": vehicle_id,
                },
            )
            return SimInboxResponse(
                vehicle_id=vehicle_id,
                action="accepted",
                job_id=job_id,
                message=f"Driver {vehicle_id} accepted job {job_id}.",
            )

        if lower in {"2", "decline", "no", "reject"}:
            await self.db.update_driver_message_status(pending.message_id, "declined")
            await self.db.exclude_vehicle_for_job(
                job_id, vehicle_id, "driver_declined"
            )
            await self.emitter.emit(
                job_id=job_id,
                event_type="DRIVER_DECLINED",
                agent="field_interface",
                payload={
                    "message_id": pending.message_id,
                    "job_id": job_id,
                    "vehicle_id": vehicle_id,
                },
            )
            reauction = await self.orchestrator.reauction_job(
                job_id=job_id,
                chaos_type="driver_declined",
                chaos_target_id=vehicle_id,
            )
            return SimInboxResponse(
                vehicle_id=vehicle_id,
                action="declined",
                job_id=job_id,
                message=f"Driver {vehicle_id} declined job {job_id}; re-auction completed.",
                reauction=reauction,
            )

        return SimInboxResponse(
            vehicle_id=vehicle_id,
            action="ignored",
            job_id=job_id,
            message=f"Unrecognized driver reply '{text}'. Reply 1 (Accept) or 2 (Decline).",
        )
