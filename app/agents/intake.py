"""Google ADK IntakeAgent for parsing natural-language relief requests."""

from __future__ import annotations

import asyncio
from difflib import get_close_matches
import json
import logging
import re
from typing import AsyncGenerator, Awaitable, Callable

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from app.db import ReliefDatabase
from app.gemini_client import generate_gemini_text
from app.models import IntakeParsedJob, PriorityLevel, Shelter, SupplyType

logger = logging.getLogger(__name__)


GeminiJsonCallable = Callable[[str], str | Awaitable[str]]


class _GeminiIntakeSchema(BaseModel):
    shelter_id: str
    supply_type: SupplyType
    quantity: int = Field(gt=0, le=10000)
    people_count: int | None = None
    priority: PriorityLevel = PriorityLevel.HIGH
    rationale: str = ""


_SHELTER_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("sh-musi-east", ("amberpet", "amberp", "musi", "musi east", "east camp")),
    ("sh-oldcity", ("charminar", "charminr", "chrmnar", "old city", "oldcity")),
    ("sh-secbad", ("secunderabad", "secunderabd", "secbad", "parade ground", "secndrabad")),
    ("sh-madhapur", ("madhapur", "madhap", "madhpur", "hi-tech", "hitech")),
    ("sh-lbnagar", ("lb nagar", "lbnagar", "l.b. nagar", "stadium")),
    ("sh-patancheru", ("patancheru", "patanchru", "industrial")),
]


def _resolve_shelter_id(text_or_name: str, shelters: list[Shelter]) -> str:
    lower = text_or_name.lower()
    for sh in shelters:
        if sh.id.lower() in lower or sh.name.lower() in lower:
            return sh.id
    for shelter_id, keywords in _SHELTER_KEYWORDS:
        if any(kw in lower for kw in keywords):
            return shelter_id

    # Fuzzy token match for heavy typos
    keyword_map = {kw: sid for sid, kws in _SHELTER_KEYWORDS for kw in kws}
    tokens = re.findall(r"[a-z]{4,}", lower)
    for tok in tokens:
        matches = get_close_matches(tok, list(keyword_map.keys()), n=1, cutoff=0.72)
        if matches:
            return keyword_map[matches[0]]

    return shelters[0].id if shelters else "sh-musi-east"


def parse_intake_with_regex(text: str, shelters: list[Shelter]) -> IntakeParsedJob:
    """Deterministic regex and keyword fallback parser (English, Hinglish, and typos)."""
    lower = text.lower()
    shelter_id = _resolve_shelter_id(lower, shelters)

    people_count: int | None = None
    qty_match = re.search(
        r"(\d+)\s*(?:units?|kits?|packets?|boxes?|liters?|litres?|kg)",
        lower,
    )
    people_match = re.search(
        r"(\d+)\s*(?:families|family|familes|parivar|people|peple|persons|log|logon|victims|residents|citizens)",
        lower,
    )
    num_match = re.search(r"\b(\d+)\b", lower)

    if people_match:
        people_count = int(people_match.group(1))

    if qty_match:
        quantity = int(qty_match.group(1))
    elif people_count is not None:
        if any(w in lower for w in ("families", "family", "familes", "parivar")):
            quantity = min(10000, max(1, people_count * 2))
        else:
            quantity = min(10000, max(1, people_count))
    elif num_match:
        quantity = min(10000, max(1, int(num_match.group(1))))
    else:
        quantity = 200

    # Supply type classification (English + Hinglish + common typos)
    if any(
        kw in lower
        for kw in (
            "medical",
            "medcal",
            "medicin",
            "medicine",
            "medicines",
            "dawai",
            "dawaiya",
            "first aid",
            "insulin",
            "oxygen",
            "doctor",
        )
    ):
        supply_type = SupplyType.MEDICAL
    elif any(
        kw in lower
        for kw in (
            "tent",
            "tents",
            "tarpaulin",
            "blanket",
            "blankets",
            "kambal",
            "shelter kit",
            "shelter_kits",
            "sheltar",
        )
    ):
        supply_type = SupplyType.SHELTER_KITS
    else:
        supply_type = SupplyType.FOOD_WATER

    # Priority classification (English + Hinglish + typos)
    if any(
        kw in lower
        for kw in (
            "critical",
            "critcal",
            "life-threatening",
            "emergency",
            "emergncy",
            "sos",
            "immediately",
            "turant",
            "abhi",
        )
    ):
        priority = PriorityLevel.CRITICAL
    elif any(
        kw in lower
        for kw in (
            "urgent",
            "urgnt",
            "urjent",
            "asap",
            "jaldi",
            "high",
            "severe",
            "flooded",
            "tufan",
            "baadh",
        )
    ):
        priority = PriorityLevel.HIGH
    elif any(kw in lower for kw in ("low", "routine", "non-urgent")):
        priority = PriorityLevel.LOW
    else:
        priority = PriorityLevel.MEDIUM

    return IntakeParsedJob(
        shelter_id=shelter_id,
        supply_type=supply_type,
        quantity=quantity,
        people_count=people_count,
        priority=priority,
        parser_mode="regex_fallback",
        source="fallback",
        rationale=(
            f"Regex parser matched shelter={shelter_id}, supply={supply_type.value}, "
            f"quantity={quantity}, priority={priority.value}."
        ),
    )


class IntakeAgent(BaseAgent):
    """ADK agent that converts natural-language disaster requests into structured ReliefJob specs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: ReliefDatabase
    gemini_caller: GeminiJsonCallable | None = None

    async def parse_text(self, text: str) -> IntakeParsedJob:
        shelters = await self.db.list_shelters()
        shelter_list_str = "\n".join(
            f"- {s.id}: {s.name} ({s.area})" for s in shelters
        )
        prompt = (
            "Extract a structured Hyderabad disaster relief request JSON object from the user text.\n"
            "The text may be in English, Hinglish (e.g., paani=water, khana=food, dawai=medical, "
            "parivar=families, jaldi/turant=urgent), or contain spelling typos.\n"
            "Available Hyderabad shelters:\n"
            f"{shelter_list_str}\n\n"
            "Rules:\n"
            "- Pick the closest matching shelter_id from the list above.\n"
            "- supply_type MUST be one of: food_water, medical, shelter_kits.\n"
            "- priority MUST be one of: low, medium, high, critical.\n"
            "- quantity must be an integer 1..10000 (if families are given without unit count, use 2*families; if people are given, use 1*people).\n"
            "Respond ONLY with valid JSON with keys: "
            "shelter_id, supply_type, quantity, people_count, priority, rationale.\n\n"
            f"User text: {text}"
        )

        raw_json: str | None = None
        fallback_reason: str | None = None

        if self.gemini_caller is not None:
            try:
                res = self.gemini_caller(prompt)
                raw_json = await res if asyncio.iscoroutine(res) else str(res)
            except Exception as exc:
                raw_json = None
                fallback_reason = f"Injected gemini_caller failed: {type(exc).__name__}: {exc}"
        else:
            raw_json, fallback_reason = await generate_gemini_text(
                prompt,
                response_mime_type="application/json",
                caller_name="IntakeAgent",
            )

        if raw_json:
            parsed = self._try_validate_gemini_json(raw_json, shelters)
            if parsed is not None:
                return parsed
            fallback_reason = "Gemini returned invalid or unparseable JSON"

        logger.warning(
            "IntakeAgent falling back to regex parser: %s",
            fallback_reason or "unknown reason",
        )
        return parse_intake_with_regex(text, shelters)

    @staticmethod
    def _try_validate_gemini_json(
        raw_text: str, shelters: list[Shelter]
    ) -> IntakeParsedJob | None:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL)
        try:
            data = json.loads(cleaned)
            if isinstance(data, list) and data:
                data = data[0]
            valid_ids = {s.id for s in shelters}
            if data.get("shelter_id") not in valid_ids:
                data["shelter_id"] = _resolve_shelter_id(
                    str(data.get("shelter_id", "")), shelters
                )
            validated = _GeminiIntakeSchema.model_validate(data)
            return IntakeParsedJob(
                shelter_id=validated.shelter_id,
                supply_type=validated.supply_type,
                quantity=validated.quantity,
                people_count=validated.people_count,
                priority=validated.priority,
                parser_mode="gemini",
                source="gemini",
                rationale=validated.rationale or "Parsed by Gemini intake parser.",
            )
        except Exception:
            return None

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        raw_text = str(ctx.session.state.get("intake_text", ""))
        parsed = await self.parse_text(raw_text)
        parsed_dict = parsed.model_dump(mode="json")
        ctx.session.state["parsed_intake"] = parsed_dict
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(
                role="model",
                parts=[types.Part(text=json.dumps(parsed_dict))],
            ),
            actions=EventActions(state_delta={"parsed_intake": parsed_dict}),
        )
