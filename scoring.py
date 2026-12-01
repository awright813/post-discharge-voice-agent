import json
import sys

from context import CallContext

NOT_ANSWERED = {"unclear", "declined", None}


def build_report(record: dict) -> dict:
    ctx = CallContext.model_validate(record["context"])
    answers = record["answers"]
    alerts = list(record["alerts"].values())

    def latest(question_id):
        found = [a for a in answers if a["question_id"] == question_id]
        return found[-1] if found else None

    def field(question_id, name):
        a = latest(question_id)
        return a["fields"].get(name) if a else None

    sections, incomplete = [], []
    routing = {"on-call clinician": [], "nurse": [], "provider": [], "scheduler": []}
    follow_up_needed = False

    for qid in record["questions"]:
        a = latest(qid)
        if a is None:
            incomplete.append(f"{qid}: not asked")
        else:
            incomplete += [f"{qid}.{k}: {v}" for k, v in a["fields"].items() if v in ("unclear", "declined")]

    # 1. New or worsening symptoms
    findings = []
    weight = field("weight", "weight_today_lb")
    discharge = ctx.baseline.discharge_weight_lb
    threshold = ctx.self_care.weight_gain_threshold_lb
    if weight is not None and weight - discharge >= threshold:
        findings.append(f"Weight up {weight - discharge:g} lb from discharge ({discharge:g} -> {weight:g} lb)")
    if field("breathing", "breathing_change") == "worse":
        findings.append("Breathing worse since discharge")
    if field("breathing", "orthopnea_pnd") == "yes":
        findings.append("Needs extra pillows or wakes up short of breath")
    if field("swelling", "swelling_change") == "worse":
        findings.append("Swelling worse since discharge")
    symptom_fields = [field("breathing", "breathing_change"), field("breathing", "orthopnea_pnd"),
                      field("swelling", "swelling_change")]
    if findings:
        zone = "YELLOW"
        routing["nurse"].append("Evaluate worsening heart-failure symptoms")
    elif weight is None or any(v in NOT_ANSWERED for v in symptom_fields):
        zone = "INCOMPLETE"
        findings = ["Not all symptom questions were answered"]
    else:
        zone = "GREEN"
        findings = ["No yellow-zone findings reported"]
    sections.append({"question": "New or worsening symptoms?", "answer": zone, "details": findings})

    # 2. Prescriptions filled
    filled = field("meds_filled", "filled")
    if filled == "all":
        rx = ("OK", ["Picked up all new and changed prescriptions"])
    elif filled in ("some", "none"):
        unfilled = ", ".join(field("meds_filled", "unfilled")) or "not specified"
        reason = field("meds_filled", "unfilled_reason")
        rx = ("PROBLEM", [f"Not picked up: {unfilled} (reason: {reason})"])
        routing["provider"].append(f"Unfilled prescriptions: {unfilled} ({reason})")
        follow_up_needed = True
    else:
        rx = ("UNKNOWN", ["Not answered"])
    sections.append({"question": "Prescriptions filled?", "answer": rx[0], "details": rx[1]})

    # 3. Understands follow-up steps
    tb = [a for a in answers if a["question_id"] == "teach_back"]
    appt = latest("appt_date")
    knows_date = appt.get("matches_chart") if appt else None
    if not tb or appt is None:
        understanding = ("UNKNOWN", ["Not answered"])
    else:
        grades = " -> ".join(a["grade"] for a in tb)
        details = [f"Teach-back on warning signs: {grades}" + (" (after re-teach)" if len(tb) > 1 else "")]
        if ctx.follow_up:
            chart_date = ctx.follow_up[0].datetime.date().isoformat()
            stated = appt["fields"]["stated_appt_date"] or "didn't know"
            details.append(f"Appointment date: said {stated}, chart has {chart_date}")
        if tb[-1]["grade"] == "complete" and knows_date:
            understanding = ("YES", details)
        else:
            understanding = ("NEEDS REINFORCEMENT", details)
            if tb[-1]["grade"] != "complete":
                routing["nurse"].append("Reinforce heart-failure warning signs and when to call")
            follow_up_needed = True
    sections.append({"question": "Understands follow-up steps?", "answer": understanding[0],
                     "details": understanding[1]})

    # 4. Appointment on track
    transport = field("appt_transport", "transport")
    if appt is None or transport is None:
        appt_status = ("UNKNOWN", ["Not answered"])
    else:
        problems = []
        if knows_date is False:
            problems.append("Didn't know the appointment date (told on the call)")
        if transport in ("no_ride", "unsure"):
            problems.append(f"Transportation: {transport}")
            routing["scheduler"].append("Arrange transportation to follow-up appointment")
        appt_status = ("AT RISK", problems) if problems else ("ON TRACK", ["Knows the date and has a ride"])
        follow_up_needed |= bool(problems)
    sections.append({"question": "Appointment on track?", "answer": appt_status[0], "details": appt_status[1]})

    # 5. Self-monitoring in place
    weighing = field("weight", "weighing")
    labels = {"daily": "Weighing daily", "some_days": "Weighing some days",
              "not_at_all": "Not weighing", "no_scale": "No working scale"}
    monitoring = "YES" if weighing == "daily" else ("UNKNOWN" if weighing in NOT_ANSWERED else "NO")
    if monitoring == "NO":
        routing["nurse"].append("Review daily weight monitoring")
        follow_up_needed = True
    sections.append({"question": "Self-monitoring in place?", "answer": monitoring,
                     "details": [labels.get(weighing, "Not answered")]})

    # 6. Alerts raised during the call
    for alert in alerts:
        who = "on-call clinician" if alert["tier"] == "emergency" else "nurse"
        routing[who].append(f"Alert: {alert['name']}")
    sections.append({
        "question": "Alerts raised during the call?",
        "answer": str(len(alerts)) if alerts else "NONE",
        "details": [f"[{a['tier']}] {a['name']}: " + " / ".join(f'"{q["quote"]}"' for q in a["quotes"])
                    for a in alerts],
    })

    # 7. Questions for the care team
    q = latest("questions")
    topics = field("questions", "topics") or []
    if topics:
        target = "provider" if "medications" in topics else "nurse"
        routing[target].append(f"Patient questions ({', '.join(topics)})")
        follow_up_needed = True
    answer = "NOT ASKED" if q is None else (", ".join(topics) or "NONE")
    sections.append({"question": "Questions for the care team?", "answer": answer,
                     "details": [q["note"]] if q and q["note"] else []})

    # Overall priority
    tiers = {a["tier"] for a in alerts}
    if "emergency" in tiers:
        priority = "EMERGENCY ALERT RAISED"
    elif "urgent" in tiers or zone == "YELLOW":
        priority = "SAME DAY"
    elif follow_up_needed or tiers or incomplete:
        priority = "ROUTINE FOLLOW-UP"
    else:
        priority = "NO ACTION NEEDED"

    return {
        "patient": f"{ctx.patient.first_name} {ctx.patient.last_name}",
        "discharged": ctx.encounter.discharge_date.isoformat(),
        "call_outcome": record["end_reason"],
        "priority": priority,
        "routing": {who: items for who, items in routing.items() if items},
        "sections": sections,
        "incomplete": incomplete,
    }


def render_text(report: dict) -> str:
    lines = [
        f"FOLLOW-UP CALL REPORT: {report['patient']} (discharged {report['discharged']})",
        f"Call outcome: {report['call_outcome']}",
        f"PRIORITY: {report['priority']}",
        "",
    ]
    for s in report["sections"]:
        lines.append(f"{s['question']}  {s['answer']}")
        lines += [f"    - {d}" for d in s["details"]]
    if report["routing"]:
        lines += ["", "ROUTE TO:"]
        for who, items in report["routing"].items():
            lines.append(f"  {who}: " + "; ".join(items))
    if report["incomplete"]:
        lines += ["", "Incomplete items: " + ", ".join(report["incomplete"])]
    return "\n".join(lines)


if __name__ == "__main__":
    record = json.load(open(sys.argv[1]))
    print(render_text(build_report(record)))
