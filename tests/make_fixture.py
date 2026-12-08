"""Writes tests/fixture_mtsamples_format.csv: a SMALL GENERATED file in the same layout as the Kaggle
MTSamples CSV (unnamed first column, leading-space specialty, multi-line text, quotes, an empty
transcription and a duplicate). It is test data written by this script, NOT the real dataset."""
import csv
import random
from pathlib import Path

rng = random.Random(3)
SPEC = [" Cardiovascular / Pulmonary", " Orthopedic", " Neurology", " Gastroenterology", " Radiology", " Urology"]
COMPLAINT = ["chest pain on exertion", "left knee pain", "recurrent headaches", "abdominal pain", "shortness of breath",
             "difficulty urinating", "low back pain", "dizziness", "persistent cough", "numbness in the right hand"]
PMH = ["hypertension", "type 2 diabetes", "asthma", "no significant history", "hyperlipidemia", "prior appendectomy"]
PLAN = ["start medication and recheck", "order imaging", "refer to specialist", "physical therapy", "lifestyle changes"]
rows, seen = [], set()
while len(rows) < 36:
    age, c, p, pl = rng.randint(20, 85), rng.choice(COMPLAINT), rng.choice(PMH), rng.choice(PLAN)
    sp = rng.choice(SPEC)
    text = (f'SUBJECTIVE: This {age}-year-old patient presents with "{c}", worse over {rng.randint(2, 30)} days.\n'
            f"PAST MEDICAL HISTORY: {p}.\nEXAMINATION: vitals stable, {rng.choice(['mild tenderness', 'normal findings', 'reduced range of motion'])}.\n"
            f"ASSESSMENT AND PLAN: {pl}, follow up in {rng.randint(2, 8)} weeks.")
    if text in seen:
        continue
    seen.add(text)
    rows.append(["", f"A {age}-year-old with {c}.", sp, f" {c.title()} - Consult {len(rows)} ", text, f"{c}, {p}"])
rows.append(["", "Empty note", " Neurology", " Empty ", "", "none"])      # empty transcription: must be skipped
rows.append(list(rows[0]))                                               # exact duplicate: must be removed
out = Path(__file__).with_name("fixture_mtsamples_format.csv")
with open(out, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["", "description", "medical_specialty", "sample_name", "transcription", "keywords"])
    for i, r in enumerate(rows):
        w.writerow([i] + r[1:])
print("wrote", out, len(rows), "rows")
