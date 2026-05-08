from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


SESSION_FILE = ".jira_session.json"
ACTIVITIES_CSV = "activities.csv"
SUBTASKS_INPUT_CSV = "subtasks_input.csv"
SUBTASKS_CREATED_CSV = "subtasks_created.csv"
TRANSITION_RESULTS_CSV = "transition_results.csv"
SUMMARY_CSV = "summary.csv"


def suggest_run_folder_name(from_date: date, to_date: date) -> str:
    return f"{from_date.isoformat()}_{to_date.isoformat()}"


def _parse_session_dates(session: Dict[str, Any]) -> Optional[tuple[date, date]]:
    try:
        return (
            date.fromisoformat(session["from_date"]),
            date.fromisoformat(session["to_date"]),
        )
    except (KeyError, ValueError):
        return None


def _dates_overlap(a_start: date, a_end: date, b_start: date, b_end: date) -> bool:
    return a_start <= b_end and b_start <= a_end


def detect_existing_runs(base_path: Path, from_date: date, to_date: date) -> List[Path]:
    """Return a list of run folders inside base_path whose date range overlaps with the given range."""
    overlapping: List[Path] = []
    for candidate in base_path.iterdir():
        if not candidate.is_dir():
            continue
        session_file = candidate / SESSION_FILE
        if not session_file.exists():
            continue
        try:
            session = json.loads(session_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        dates = _parse_session_dates(session)
        if dates and _dates_overlap(dates[0], dates[1], from_date, to_date):
            overlapping.append(candidate)
    return overlapping


def load_session(run_path: Path) -> Dict[str, Any]:
    session_file = run_path / SESSION_FILE
    if not session_file.exists():
        return {}
    return json.loads(session_file.read_text(encoding="utf-8"))


def save_session(run_path: Path, metadata: Dict[str, Any]) -> None:
    session_file = run_path / SESSION_FILE
    session_file.write_text(
        json.dumps(metadata, indent=2, default=str),
        encoding="utf-8",
    )


def create_run_folder(base_path: Path, name: str) -> Path:
    run_path = base_path / name
    run_path.mkdir(parents=True, exist_ok=True)
    return run_path


def create_day_folder(run_path: Path, day: date) -> Path:
    day_path = run_path / day.isoformat()
    day_path.mkdir(parents=True, exist_ok=True)
    return day_path


def get_day_folders(run_path: Path) -> List[Path]:
    """Return existing dated subfolders inside run_path, sorted chronologically."""
    folders = []
    for candidate in run_path.iterdir():
        if not candidate.is_dir():
            continue
        try:
            date.fromisoformat(candidate.name)
            folders.append(candidate)
        except ValueError:
            continue
    return sorted(folders, key=lambda p: p.name)
