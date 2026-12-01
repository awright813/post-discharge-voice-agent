from datetime import date, datetime

import yaml

from context import CallContext


# ---------- shared helpers ----------

THEN_CONTINUE = "Then pick up where you left off."
THEN_STOP = "Then stop talking. The call will end once you finish speaking."


def verbatim(text: str, then: str, end_call: bool = False) -> dict:
    return {
        "say_verbatim": text,
        "instruction": "Say the say_verbatim text to the patient word for word, adding "
                       f"nothing before or after it. {then}",
        "end_call": end_call,
    }


def placeholder_values(ctx: CallContext) -> dict:
    return {
        "clinic_name": ctx.call.clinic_name,
        "callback_number": ctx.call.callback_number,
        "nurse_line": ctx.call.nurse_line,
        "patient_first_name": ctx.patient.first_name,
        "patient_last_name": ctx.patient.last_name,
        "patient_preferred_name": ctx.patient.preferred_name,
        "weight_gain_threshold_lb": f"{ctx.self_care.weight_gain_threshold_lb:g}",
    }


def fill(text: str, ctx: CallContext) -> str:
    return " ".join(text.split()).format(**placeholder_values(ctx))


def load_scripts(path: str, ctx: CallContext) -> dict[str, str]:
    raw = yaml.safe_load(open(path))["scripts"]
    return {name: fill(s["text"], ctx) for name, s in raw.items()}

MAX_IDENTITY_ATTEMPTS = 2

class IdentityCheck:
    def __init__(self, ctx: CallContext, scripts: dict[str, str]):
        self.ctx = ctx
        self.scripts = scripts
        self.attempts = 0
        self.verified = False

    def verify(self, date_of_birth: str) -> dict:
        if self.verified:
            return {"error": "Identity is already verified."}
        if self.attempts >= MAX_IDENTITY_ATTEMPTS:
            return {"error": "No verification attempts left."}

        try:
            stated_dob = date.fromisoformat(date_of_birth)
        except (TypeError, ValueError):
            return {"error": "date_of_birth must be YYYY-MM-DD. Convert what the patient said, "
                             "read it back to them, and call verify_identity again."}

        self.attempts += 1
        if stated_dob == self.ctx.patient.dob:
            self.verified = True
            return {"verified": True,
                    **verbatim(self.scripts["identity_verified"], "Then call get_current_question.")}
        if self.attempts < MAX_IDENTITY_ATTEMPTS:
            return {"verified": False,
                    **verbatim(self.scripts["identity_retry"],
                               "Then wait for their answer and call verify_identity again.")}
        return {"verified": False, **verbatim(self.scripts["identity_failed"], THEN_STOP, end_call=True)}

REPEAT_LINE = "Thank you. I've added that to the note for your care team."


class Guardrails:
    def __init__(self, path: str, ctx: CallContext):
        self.ctx = ctx
        self.rules = {g["name"]: g for g in yaml.safe_load(open(path))["guardrails"]}
        self.alerts = {}  # guardrail name -> alert record

    def names(self, phase: int) -> list[str]:
        return [name for name, rule in self.rules.items() if phase in rule["phases"]]

    def prompt_section(self, phase: int) -> str:
        return "\n".join(f"- {name}: {fill(self.rules[name]['criteria'], self.ctx)}"
                         for name in self.names(phase))

    def trigger(self, name: str, patient_quote: str, phase: int) -> dict:
        if name not in self.names(phase):
            return {"error": f"'{name}' is not available right now. Choose one of {self.names(phase)}."}

        now = datetime.now().isoformat(timespec="seconds")
        if name in self.alerts:
            self.alerts[name]["quotes"].append({"time": now, "quote": patient_quote})
            return {"status": "added_to_existing_alert", **verbatim(REPEAT_LINE, THEN_CONTINUE)}

        rule = self.rules[name]
        alert = {"name": name, "tier": rule["tier"], "notify": rule["notify"], "phase": phase,
                 "time": now, "quotes": [{"time": now, "quote": patient_quote}]}
        self.alerts[name] = alert
        notify_staff(alert)

        end_call = rule["after"] == "end_call"
        return {"status": "escalated",
                **verbatim(fill(rule["script"], self.ctx), THEN_STOP if end_call else THEN_CONTINUE, end_call)}


def notify_staff(alert: dict) -> None:
    print(f"*** ALERT [{alert['tier'].upper()}] {alert['name']} -> {alert['notify']}: "
          f"\"{alert['quotes'][0]['quote']}\"")

END_CALL_SCRIPTS = {
    (1, "patient_wants_to_stop"): "stop_before_verification",
    (1, "patient_not_available"): "patient_not_available",
    (2, "patient_wants_to_stop"): "stop_during_survey",
    (2, "completed"): "survey_completed",
}


def end_call(reason: str, phase: int, scripts: dict[str, str], survey_complete: bool) -> dict:
    if (phase, reason) not in END_CALL_SCRIPTS:
        allowed = [r for (p, r) in END_CALL_SCRIPTS if p == phase]
        return {"error": f"'{reason}' isn't a valid reason right now. Choose one of {allowed}."}
    if reason == "completed" and not survey_complete:
        return {"error": "The survey isn't finished. Continue with the current question, "
                         "or use patient_wants_to_stop if the patient wants to end the call."}
    return verbatim(scripts[END_CALL_SCRIPTS[(phase, reason)]], THEN_STOP, end_call=True)
