"""Loader for the Kaggle 'Medical Transcriptions' (MTSamples) dataset.

Put the downloaded file at   data/mtsamples.csv   (or set the MTSAMPLES_CSV environment variable).
Expected columns (header names are matched case-insensitively):
    transcription       the clinical note text (required)
    medical_specialty   used as the department
    description         one-line summary, used as the diagnosis field
    sample_name         note title (fallback for the diagnosis field)
The unnamed first column and the 'keywords' column are ignored.

The notes are real (de-identified) text and are stored unchanged apart from collapsing
whitespace. The dataset has no patient identity, so the demo assigns synthetic patient names
(see world.py): the note text is real, the people are not.
"""
import csv
import os
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def mtsamples_path():
    return Path(os.getenv("MTSAMPLES_CSV") or DATA_DIR / "mtsamples.csv")


def mtsamples_available():
    return mtsamples_path().is_file()


def load_mtsamples(path=None):
    """Returns a list of {text, specialty, summary, title}: empty notes skipped, duplicates removed."""
    path = Path(path) if path else mtsamples_path()
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found. Download 'Medical Transcriptions' from Kaggle "
                                f"and save it as data/mtsamples.csv.")
    csv.field_size_limit(2 ** 30)                     # some notes are very long; stays valid on Windows
    rows, seen = [], set()
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            r = {k.strip().lower(): (v or "").strip()
                 for k, v in raw.items() if isinstance(k, str) and k.strip() and isinstance(v, (str, type(None)))}
            text = " ".join(r.get("transcription", "").split())
            if len(text) < 40 or text in seen:        # skip empty/very short notes and exact duplicates
                continue
            seen.add(text)
            rows.append({"text": text,
                         "specialty": r.get("medical_specialty", "") or "General",
                         "summary": " ".join(r.get("description", "").split()),
                         "title": r.get("sample_name", "")})
    if not rows:
        raise ValueError(f"No usable notes in {path}. Is this the MTSamples file "
                         f"(needs a 'transcription' column)?")
    return rows
