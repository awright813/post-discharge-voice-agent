from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel


class CallInfo(BaseModel):
    program: str
    clinic_name: str
    nurse_line: str
    callback_number: str


class Patient(BaseModel):
    id: str
    first_name: str
    last_name: str
    preferred_name: str
    dob: date
    phone: str
    language: str = "en"


class Encounter(BaseModel):
    admit_date: date
    discharge_date: date
    disposition: str
    reason_plain: str


class Baseline(BaseModel):
    discharge_weight_lb: float


class SelfCare(BaseModel):
    weight_gain_threshold_lb: float
    sodium_limit_mg: int
    fluid_limit_l: float
    warning_signs_plain: list[str]
    who_to_call_plain: str


class Medication(BaseModel):
    name: str
    plain_name: str
    instructions_plain: str
    status: Literal["new", "changed", "continued", "stopped"]
    purpose_plain: str


class FollowUp(BaseModel):
    type: str
    provider: str
    datetime: datetime
    location: str


class CallContext(BaseModel):
    call: CallInfo
    patient: Patient
    encounter: Encounter
    baseline: Baseline
    self_care: SelfCare
    medications: list[Medication]
    follow_up: list[FollowUp]


def load_context(path: str | Path) -> CallContext:
    return CallContext.model_validate_json(Path(path).read_text())
