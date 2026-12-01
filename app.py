import asyncio
import json
import os
import time
import traceback

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from websockets.asyncio.client import connect

from agent import CONTEXT_PATH, CallSession, message, parse_response, run_tool_calls
from context import load_context
from scoring import build_report, render_text

load_dotenv()
REALTIME = "https://api.openai.com/v1/realtime"       # HTTP endpoints: create call, hang up
REALTIME_WS = "wss://api.openai.com/v1/realtime"      # sideband WebSocket
AUTH = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}
WORDS_PER_SECOND = 2.3  # rough speaking rate, used to wait for the last line to finish playing

app = FastAPI()
calls: dict[str, CallSession] = {}


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.post("/api/calls")
async def create_call(request: Request):
    offer = (await request.body()).decode()
    call = CallSession(load_context(CONTEXT_PATH))
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{REALTIME}/calls", headers=AUTH, files={
            "sdp": (None, offer, "application/sdp"),
            "session": (None, json.dumps(call.audio_session_config()), "application/json"),
        })
    if r.status_code >= 300:
        return JSONResponse({"error": r.text}, status_code=502)
    call_id = r.headers["Location"].rstrip("/").split("/")[-1]
    calls[call_id] = call
    asyncio.create_task(sideband(call_id, call))
    return {"call_id": call_id, "sdp": r.text}


@app.post("/api/calls/{call_id}/start")
async def start_talking(call_id: str):
    """The browser's audio is connected: have the agent say its opening line."""
    call = calls[call_id]
    await asyncio.wait_for(call.connected.wait(), timeout=10)
    print("   [start] browser audio connected; agent starts talking")
    await call.send(message("system", "The call has connected and someone has picked up."))
    await call.send({"type": "response.create"})
    return {"ok": True}


@app.post("/api/calls/{call_id}/hangup")
async def patient_hung_up(call_id: str):
    await finish(call_id, calls[call_id], "patient_hung_up")
    return {"ok": True}


@app.get("/api/calls/{call_id}")
def call_state(call_id: str):
    call = calls[call_id]
    if call.ended:
        status = f"Call ended ({call.end_reason})"
    elif call.phase == 1:
        status = "Phase 1: verifying identity"
    elif call.survey.is_complete():
        status = "Phase 2: survey complete"
    else:
        status = f"Phase 2: survey, {call.survey.current_question()['progress']}"
    return {
        "status": status,
        "transcript": call.transcript,
        "alerts": list(call.guardrails.alerts.values()),
        "ended": call.ended,
        "report": call.report_text,
    }


async def sideband(call_id: str, call: CallSession) -> None:
    """Runs in the background for the whole call. Errors are printed, not swallowed."""
    try:
        await listen(call_id, call)
    except Exception:
        print(f"   [sideband error] call {call_id}")
        traceback.print_exc()


async def listen(call_id: str, call: CallSession) -> None:
    """Listen to the call's events and run the agent's tool calls."""
    async with connect(f"{REALTIME_WS}?call_id={call_id}", additional_headers=AUTH) as ws:
        async def send(event):
            await ws.send(json.dumps(event))

        call.send = send
        call.connected.set()
        print(f"   [sideband] attached to call {call_id}")
        response_started = time.monotonic()
        seen = set()

        async for raw in ws:
            event = json.loads(raw)
            kind = event["type"]
            if kind not in seen:  # log each event type once, to see what the sideband receives
                seen.add(kind)
                print(f"   [event] {kind}")

            if kind == "response.created":
                response_started = time.monotonic()
            elif kind.endswith("input_audio_transcription.completed"):
                nudge = call.patient_turn(event.get("transcript", "").strip())
                if nudge:
                    await send(message("system", nudge))
            elif kind == "response.done":
                texts, tool_calls = parse_response(event["response"])
                call.transcript += [{"role": "agent", "text": t} for t in texts]
                if tool_calls:
                    await run_tool_calls(call, tool_calls, send)
                elif call.ending:
                    # The last line has been generated; wait roughly until it finishes playing.
                    words = sum(len(t.split()) for t in texts)
                    delay = max(1.0, words / WORDS_PER_SECOND + 1.5 - (time.monotonic() - response_started))
                    asyncio.create_task(finish_after(delay, call_id, call))
            elif kind == "error":
                print(f"   [api error] {event['error'].get('message')}")

            if call.ended:
                break


async def finish_after(delay: float, call_id: str, call: CallSession) -> None:
    await asyncio.sleep(delay)
    await finish(call_id, call)


async def finish(call_id: str, call: CallSession, reason: str | None = None) -> None:
    """Save the call record, build the report, and hang up."""
    if call.ended:
        return
    call.end_reason = call.end_reason or reason
    call.ended = True
    path = call.save()
    call.report_text = render_text(build_report(call.record()))
    print(f"\nCall ended ({call.end_reason}). Saved {path}\n{call.report_text}\n")
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            await client.post(f"{REALTIME}/calls/{call_id}/hangup", headers=AUTH)
        except httpx.HTTPError:
            pass  # the browser also closes its side of the connection
