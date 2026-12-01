from datetime import date

import yaml

from call_tools import Guardrails, verbatim
from context import CallContext

RECHECK_WEIGHT_CHANGE_LB = 15


class SurveyEngine:
    def __init__(self, survey_path: str, ctx: CallContext, guardrails: Guardrails):
        spec = yaml.safe_load(open(survey_path))
        self.ctx = ctx
        self.guardrails = guardrails
        self.weight_rechecked = False
        self.max_clarifications = spec["max_clarifications"]
        self.common_options = list(spec["common_enum_options"])  # ["unclear", "declined"]
        self.items = [item for item in spec["items"] if item["enabled"]]
        self.index = 0
        self.attempt = 1
        self.answers = []

        new_meds = [m for m in ctx.medications if m.status in ("new", "changed")]
        self.placeholders = {
            "new_and_changed_meds_spoken": spoken_list(
                [m.name if m.plain_name in m.name else f"{m.name} (your {m.plain_name})" for m in new_meds]
            ),
            "new_and_changed_med_names": [m.name for m in new_meds],
        }

    def is_complete(self) -> bool:
        return self.index >= len(self.items)

    def current_question(self) -> dict:
        if self.is_complete():
            return {"complete": True}
        item = self.items[self.index]
        return {
            "question_id": item["id"],
            "progress": f"question {self.index + 1} of {len(self.items)}",
            "attempt": self.attempt,
            "ask": item["ask"].strip().format(**self.placeholders),
            "probes": item.get("probes", []),
            "hints": item.get("hints", ""),
            "fields": {name: self._field_spec(f) for name, f in item["fields"].items()},
            "max_clarifying_questions": self.max_clarifications,
        }

    def _field_spec(self, field: dict) -> dict:
        spec = {"type": field["type"]}
        options = self._allowed_options(field)
        if options is not None:
            spec["options"] = options
        if "hints" in field:
            spec["hints"] = field["hints"].strip()
        return spec

    def _allowed_options(self, field: dict):
        if field["type"] == "enum":
            return field["options"] + self.common_options
        if field["type"] == "multi":
            return field.get("options") or self.placeholders[field["options_from"]]
        return None

    def save_answer(self, question_id: str, fields: dict, note: str) -> dict:
        if self.is_complete():
            return {"error": "The survey is already complete.", "next_question": {"complete": True}}

        item = self.items[self.index]
        if question_id != item["id"]:
            return self._error(f"Wrong question_id '{question_id}'. The current question is '{item['id']}'.")

        problems = self._validate(item, fields)
        if problems:
            return self._error("Answer not saved. " + " ".join(problems))
        if question_id == "weight" and self._weight_needs_recheck(fields["weight_today_lb"]):
            return self._error("Not saved yet. Ask the patient to tell you their weight once more, "
                               "without commenting on the number, then save again.")

        answer = {"question_id": question_id, "attempt": self.attempt, "fields": fields, "note": note}
        self.answers.append(answer)

        if question_id == "weight":
            return self._after_weight(answer)
        if question_id == "teach_back":
            return self._after_teach_back(item, answer)
        if question_id == "appt_date":
            return self._after_appt_date(answer)
        if question_id == "appt_transport":
            return self._after_appt_transport(answer)
        return self._advance()

    def _validate(self, item: dict, fields: dict) -> list[str]:
        expected = set(item["fields"])
        problems = []
        if set(fields) != expected:
            problems.append(f"Provide exactly these fields: {sorted(expected)}.")
            return problems
        for name, value in fields.items():
            field = item["fields"][name]
            kind = field["type"]
            options = self._allowed_options(field)
            if kind == "enum" and value not in options:
                problems.append(f"{name} must be one of {options}.")
            elif kind == "multi" and (not isinstance(value, list) or any(v not in options for v in value)):
                problems.append(f"{name} must be a list using only {options}.")
            elif kind == "number" and value is not None and not isinstance(value, (int, float)):
                problems.append(f"{name} must be a number or null.")
            elif kind == "bool" and not isinstance(value, bool):
                problems.append(f"{name} must be true or false.")
            elif kind == "date" and value is not None:
                try:
                    date.fromisoformat(value)
                except (TypeError, ValueError):
                    problems.append(f"{name} must be a date as YYYY-MM-DD, or null.")
        return problems

    def _error(self, message: str) -> dict:
        return {"error": message, "next_question": self.current_question()}

    def _advance(self, say_verbatim: str | None = None) -> dict:
        self.index += 1
        self.attempt = 1
        result = {"saved": True}
        if say_verbatim:
            result.update(verbatim(say_verbatim, "Then ask next_question."))
        result["next_question"] = self.current_question()
        return result

    def _weight_needs_recheck(self, weight) -> bool:
        if weight is None or self.weight_rechecked:
            return False
        if abs(weight - self.ctx.baseline.discharge_weight_lb) <= RECHECK_WEIGHT_CHANGE_LB:
            return False
        self.weight_rechecked = True
        return True

    def _after_weight(self, answer: dict) -> dict:
        weight = answer["fields"]["weight_today_lb"]
        discharge = self.ctx.baseline.discharge_weight_lb
        if weight is None or weight - discharge < self.ctx.self_care.weight_gain_threshold_lb:
            return self._advance()
        alert = self.guardrails.trigger(
            "worsening_hf_symptoms",
            f"Weight {weight:g} lb, up {weight - discharge:g} lb from discharge. {answer['note']}",
            phase=2,
        )
        return self._advance(alert["say_verbatim"])

    def _after_teach_back(self, item: dict, answer: dict) -> dict:
        grade = grade_teach_back(answer["fields"])
        answer["grade"] = grade
        if grade == "complete" or self.attempt >= item["max_attempts"]:
            return self._advance()
        self.attempt += 1
        care = self.ctx.self_care
        signs = care.warning_signs_plain
        reteach = (
            "Thank you. Let me go over that once more. "
            f"If {', if '.join(signs[:-1])}, or if {signs[-1]}, {care.who_to_call_plain}. "
            "Now, just so I know I explained it clearly, can you tell me in your own words "
            "what you would watch for, and what you would do?"
        )
        return {
            "saved": True,
            **verbatim(reteach, "It already re-asks the question, so don't ask it again. "
                                "Wait for their answer and save it under the same question_id."),
            "next_question": self.current_question(),
        }

    def _after_appt_date(self, answer: dict) -> dict:
        if not self.ctx.follow_up:
            answer["matches_chart"] = None
            return self._advance("I don't see a follow-up appointment on your chart, so I'll let your care team know.")

        appt = self.ctx.follow_up[0]
        answer["matches_chart"] = answer["fields"]["stated_appt_date"] == appt.datetime.date().isoformat()
        details = (f"with {appt.provider} on {appt.datetime.strftime('%A, %B %-d at %-I:%M %p')}, "
                   f"at {appt.location}.")
        if answer["matches_chart"]:
            return self._advance(f"That's right. Your next appointment is {details}")
        return self._advance(f"Your next appointment is {details}")

    def _after_appt_transport(self, answer: dict) -> dict:
        if answer["fields"]["transport"] in ("no_ride", "unsure"):
            return self._advance("I'll let your care team know you may need help getting there.")
        return self._advance()


def grade_teach_back(fields: dict) -> str:
    signs = sum([fields["mentions_weight_gain"], fields["mentions_breathing"], fields["mentions_swelling"]])
    if signs >= 2 and fields["states_call_care_team"]:
        return "complete"
    if signs >= 1 or fields["states_call_care_team"]:
        return "partial"
    return "needs_reinforcement"


def spoken_list(things: list[str]) -> str:
    if len(things) <= 2:
        return " and ".join(things)
    return ", ".join(things[:-1]) + ", and " + things[-1]
