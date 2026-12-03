"""One submission per utterance, followed only by bounded read-only status checks."""
import asyncio
from dataclasses import dataclass
import uuid


class BridgeError(Exception):
    """The result is uncertain: never automatically repeat an action."""


class AccessDenied(BridgeError):
    """Zero rejected the authenticated user or device before submission."""


@dataclass(frozen=True)
class TurnResult:
    """Completed voice turn returned by Zero."""

    output: str
    continue_conversation: bool = False


def _parse_continue_conversation(result):
    raw = result.get("continue_conversation")
    if raw is None:
        raw = result.get("continueConversation")
    return raw if isinstance(raw, bool) else False


async def converse_turn(request, text, satellite_id=None, timeout=290, ha_user_id=None, assistant_id=None, origin=None):
    identity = {"ha_user_id": ha_user_id} if ha_user_id else {}
    if satellite_id:
        identity["satellite_id"] = satellite_id
    if assistant_id is not None:
        identity["assistant_id"] = assistant_id
    if origin:
        identity["origin"] = origin
    query = "?wait_ms=10000"
    if ha_user_id:
        query += "&ha_user_id=" + ha_user_id
    async with asyncio.timeout(timeout):
        accepted = await request("POST", "/v1/voice/turns", {
            "request_id": str(uuid.uuid4()), "text": text, **identity,
        })
        job_id = str(uuid.UUID(accepted["jobId"]))
        while True:
            result = await request("GET", "/v1/voice/turns/" + job_id + query, None)
            if result["status"] == "done":
                output = result.get("output", "").strip()
                if not output:
                    raise BridgeError("Empty response")
                return TurnResult(
                    output=output,
                    continue_conversation=_parse_continue_conversation(result),
                )
            if result["status"] not in ("pending", "running"):
                raise BridgeError("Turn failed")
            if result.get("long_poll") is not True:
                await asyncio.sleep(0.5)


async def converse(request, text, satellite_id=None, timeout=290, ha_user_id=None, assistant_id=None, origin=None):
    turn = await converse_turn(
        request,
        text,
        satellite_id=satellite_id,
        timeout=timeout,
        ha_user_id=ha_user_id,
        assistant_id=assistant_id,
        origin=origin,
    )
    return turn.output
