import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from websockets.asyncio.client import connect

from call_tools import END_CALL_SCRIPTS, Guardrails, IdentityCheck, end_call, load_scripts
from context import CallContext, load_context
from scoring import build_report, render_text
from survey import SurveyEngine

MODEL = "gpt-realtime-2.1"
VOICE = "marin"
TRANSCRIPTION_MODEL = "gpt-4o-mini-transcribe"
REASONING_EFFORT = "minimal"  # lowest available
TURN_DETECTION = {"type": "semantic_vad", "eagerness": "high"}
CONTEXT_PATH = "data/call_context_demo.json"


class CallSession:
    def __init__(self, ctx: CallContext):
        self.ctx = ctx
        self.scripts = load_scripts("config/call_scripts.yaml", ctx)
        self.guardrails = Guardrails("config/guardrails.yaml", ctx)
        self.identity = IdentityCheck(ctx, self.scripts)
        self.survey = SurveyEngine("config/survey_hf_48h.yaml", ctx, self.guardrails)
        self.phase = 1
        self.ending = False
        self.end_reason = None
        self.turns_on_question = 0
        self.transcript = []
        self.tool_log = []
        self.started = datetime.now()
        # Used by the browser demo (app.py):
        self.send = None
        self.connected = asyncio.Event()
        self.ended = False
        self.report_text = None


    def instructions(self) -> str:
        ctx = self.ctx
        if self.phase == 1:
            return Path("prompts/phase1_verify.md").read_text().format(
                clinic_name=ctx.call.clinic_name,
                patient_first_name=ctx.patient.first_name,
                patient_last_name=ctx.patient.last_name,
                opening=self.scripts["opening"],
                ask_identity=self.scripts["ask_identity"],
                guardrails=self.guardrails.prompt_section(1),
            )
        meds = "\n".join(
            f"  - {m.name}" + (f' ("{m.plain_name}")' if m.plain_name not in m.name else "")
            + f": {m.status}, {m.instructions_plain}"
            for m in ctx.medications
        )
        return Path("prompts/phase2_survey.md").read_text().format(
            clinic_name=ctx.call.clinic_name,
            patient_preferred_name=ctx.patient.preferred_name,
            discharge_date=ctx.encounter.discharge_date.strftime("%B %-d"),
            reason_plain=ctx.encounter.reason_plain,
            medications=meds,
            max_clarifications=self.survey.max_clarifications,
            guardrails=self.guardrails.prompt_section(2),
        )

    def tools(self) -> list[dict]:
        trigger = function("trigger_guardrail", "Escalate a safety or clinical concern. Call it before saying anything else.", {
            "name": {"type": "string", "enum": self.guardrails.names(self.phase)},
            "patient_quote": {"type": "string", "description": "What the patient said, in their own words."},
        })
        hang_up = function("end_call", "End the call with the right goodbye.", {
            "reason": {"type": "string", "enum": [r for (p, r) in END_CALL_SCRIPTS if p == self.phase]},
        })
        if self.phase == 1:
            verify = function("verify_identity", "Check the date of birth the patient gave against the chart.", {
                "date_of_birth": {"type": "string", "description": "The date the patient said, as YYYY-MM-DD."},
            })
            return [verify, trigger, hang_up]
        current = function("get_current_question", "Get the current survey question.", {})
        save = function("save_survey_answer", "Save the answer to the current question and get the next one.", {
            "question_id": {"type": "string"},
            "fields": {"type": "object", "description": "One value per field of the current question, using its allowed options."},
            "note": {"type": "string", "description": "The patient's own words and any useful details."},
        })
        return [current, save, trigger, hang_up]

    def session_update(self) -> dict:
        """The current phase's prompt and tools. Sent at the start and again at the hand-off."""
        return {"type": "session.update", "session": {
            "type": "realtime", "instructions": self.instructions(), "tools": self.tools(), "tool_choice": "auto",
            "reasoning": {"effort": REASONING_EFFORT},
        }}

    def audio_session_config(self) -> dict:
        return {
            "type": "realtime",
            "model": MODEL,
            "instructions": self.instructions(),
            "tools": self.tools(),
            "tool_choice": "auto",
            "reasoning": {"effort": REASONING_EFFORT},
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "transcription": {"model": TRANSCRIPTION_MODEL, "language": "en"},
                    "turn_detection": TURN_DETECTION,
                },
                "output": {"voice": VOICE},
            },
        }

    def stop_auto_responses(self) -> dict:
        return {"type": "session.update", "session": {"type": "realtime", "audio": {
            "input": {"turn_detection": {**TURN_DETECTION, "create_response": False}}}}}


    def handle_tool_call(self, name: str, arguments: str) -> tuple[dict, bool]:
        try:
            args = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        phase_changed = False

        if name == "verify_identity" and self.phase == 1:
            result = self.identity.verify(args.get("date_of_birth"))
            if result.get("verified"):
                self.phase, phase_changed = 2, True
            elif result.get("end_call"):
                self.end_reason = "identity_not_verified"
        elif name == "trigger_guardrail":
            result = self.guardrails.trigger(args.get("name"), args.get("patient_quote", ""), self.phase)
            if result.get("end_call"):
                self.end_reason = f"guardrail: {args.get('name')}"
        elif name == "end_call":
            result = end_call(args.get("reason"), self.phase, self.scripts, self.survey.is_complete())
            if result.get("end_call"):
                self.end_reason = args.get("reason")
        elif name == "get_current_question" and self.phase == 2:
            result = self.survey.current_question()
        elif name == "save_survey_answer" and self.phase == 2:
            result = self.survey.save_answer(args.get("question_id"), args.get("fields", {}), args.get("note", ""))
            if result.get("saved"):
                self.turns_on_question = 0
        else:
            result = {"error": f"'{name}' isn't available right now."}

        if result.get("end_call"):
            self.ending = True
        self.tool_log.append({"name": name, "arguments": args, "result": result})
        return result, phase_changed

    def patient_turn(self, text: str) -> str | None:
        if not text:
            return None
        self.transcript.append({"role": "patient", "text": text})
        if self.phase != 2 or self.survey.is_complete():
            return None
        self.turns_on_question += 1
        q = self.survey.current_question()
        if self.turns_on_question > 1 + len(q["probes"]) + self.survey.max_clarifications:
            nudge = (f"Clarification limit reached for question '{q['question_id']}'. Save the answer now "
                     "with save_survey_answer, using \"unclear\" for any field you can't determine.")
            self.transcript.append({"role": "system", "text": nudge})
            return nudge
        return None

    def record(self) -> dict:
        return {
            "started": self.started.isoformat(timespec="seconds"),
            "end_reason": self.end_reason or "hung_up",
            "identity_verified": self.identity.verified,
            "context": self.ctx.model_dump(mode="json"),
            "questions": [item["id"] for item in self.survey.items],
            "answers": self.survey.answers,
            "alerts": self.guardrails.alerts,
            "transcript": self.transcript,
            "tool_log": self.tool_log,
        }

    def save(self) -> Path:
        Path("calls").mkdir(exist_ok=True)
        path = Path("calls") / f"{self.started:%Y%m%d-%H%M%S}.json"
        path.write_text(json.dumps(self.record(), indent=2))
        return path

def function(name: str, description: str, properties: dict) -> dict:
    return {"type": "function", "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(properties)}}


def message(role: str, text: str) -> dict:
    return {"type": "conversation.item.create",
            "item": {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}}


def function_output(call_id: str, result: dict) -> dict:
    return {"type": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result)}}

def parse_response(response: dict) -> tuple[list[str], list[dict]]:
    if response.get("status") != "completed":
        print(f"   [response {response.get('status')}] {response.get('status_details')}")
    texts, calls = [], []
    for item in response.get("output", []):
        if item["type"] == "message":
            texts += [p.get("text") or p.get("transcript") for p in item.get("content", [])
                      if p.get("text") or p.get("transcript")]
        elif item["type"] == "function_call":
            calls.append(item)
    return texts, calls


async def run_tool_calls(call: CallSession, tool_calls: list[dict], send) -> None:
    for tc in tool_calls:
        result, phase_changed = call.handle_tool_call(tc["name"], tc["arguments"])
        print(f"   [tool] {tc['name']}({tc['arguments']}) -> {brief(result)}")
        await send(function_output(tc["call_id"], result))
        if phase_changed:
            await send(call.session_update())
            print("   [identity verified: phase-2 prompt and tools swapped in]")
        if result.get("end_call"):
            await send(call.stop_auto_responses())
            print("   [call ending: automatic responses turned off]")
    await send({"type": "response.create"})

async def read_response(ws) -> tuple[list[str], list[dict]]:
    async for raw in ws:
        event = json.loads(raw)
        if event["type"] == "error":
            print(f"   [api error] {event['error'].get('message')}")
        elif event["type"] == "response.done":
            return parse_response(event["response"])
    raise ConnectionError("The Realtime connection closed.")


def brief(result: dict) -> str:
    r = {k: v for k, v in result.items() if k != "instruction"}
    if isinstance(r.get("next_question"), dict):
        r["next_question"] = r["next_question"].get("question_id", "COMPLETE")
    if "ask" in r:  # get_current_question
        r = {"question_id": r["question_id"], "ask": r["ask"]}
    return json.dumps(r)

async def text_call(ctx: CallContext) -> None:
    load_dotenv()
    call = CallSession(ctx)
    url = f"wss://api.openai.com/v1/realtime?model={MODEL}"
    headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}
    you = f"{ctx.patient.first_name.upper()}> "
    print(f"Text-mode call with {MODEL}. Type /hangup to end.\n")

    async with connect(url, additional_headers=headers) as ws:
        async def send(event):
            await ws.send(json.dumps(event))

        first = call.session_update()
        first["session"]["output_modalities"] = ["text"]
        await send(first)
        await send(message("system", "The call has connected."))
        await send({"type": "response.create"})

        while True:
            texts, tool_calls = await read_response(ws)
            for text in texts:
                print(f"AGENT: {text}")
                call.transcript.append({"role": "agent", "text": text})

            if tool_calls:
                await run_tool_calls(call, tool_calls, send)
                continue

            if call.ending:
                break
            try:
                text = (await asyncio.to_thread(input, you)).strip()
            except EOFError:
                text = "/hangup"
            if text == "/hangup":
                call.end_reason = call.end_reason or "patient_hung_up"
                break
            nudge = call.patient_turn(text)
            await send(message("user", text))
            if nudge:
                await send(message("system", nudge))
                print(f"   [system] {nudge}")
            await send({"type": "response.create"})

    path = call.save()
    print(f"\nCall ended ({call.end_reason}). Saved {path}\n")
    print(render_text(build_report(call.record())))


if __name__ == "__main__":
    asyncio.run(text_call(load_context(CONTEXT_PATH)))
