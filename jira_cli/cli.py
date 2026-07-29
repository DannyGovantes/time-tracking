from __future__ import annotations

import csv
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import requests
import typer
from dotenv import load_dotenv

from .folders import (
    SESSION_FILE,
    ACTIVITIES_CSV,
    SUBTASKS_INPUT_CSV,
    SUBTASKS_CREATED_CSV,
    TRANSITION_RESULTS_CSV,
    SUMMARY_CSV,
    suggest_run_folder_name,
    detect_existing_runs,
    load_session,
    save_session,
    create_run_folder,
    create_day_folder,
    get_day_folders,
)

app = typer.Typer(no_args_is_help=True, add_completion=False)


@dataclass
class Settings:
    base_url: str
    email: str
    api_token: str


def to_adf(text: str) -> Dict[str, Any]:
    lines = [line.rstrip() for line in text.splitlines()]
    paragraphs: List[Dict[str, Any]] = []

    for line in lines:
        if not line.strip():
            continue
        paragraphs.append(
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": line}],
            }
        )

    if not paragraphs:
        paragraphs = [{"type": "paragraph", "content": [{"type": "text", "text": " "}]}]

    return {"type": "doc", "version": 1, "content": paragraphs}


def normalize_status_name(name: str) -> str:
    return " ".join(name.strip().lower().split())


def parse_jira_datetime(raw: str) -> datetime:
    value = raw.replace("Z", "+00:00")
    if len(value) >= 5 and (value[-5] in {"+", "-"}) and value[-3] != ":":
        # Jira can emit timezone offsets like -0600; fromisoformat expects -06:00.
        value = f"{value[:-2]}:{value[-2:]}"
    return datetime.fromisoformat(value)


def within_date_range(raw: str, start: date, end: date) -> bool:
    event_date = parse_jira_datetime(raw).date()
    return start <= event_date <= end


def parse_iso_date(value: str, option_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter(f"{option_name} must be in YYYY-MM-DD format") from exc


def classify_issue(issuetype_name: str) -> str:
    n = issuetype_name.strip().lower()
    if n in {"bug", "defect", "incident", "problem"}:
        return "issue"
    if n in {"story", "user story", "feature", "epic"}:
        return "user_story"
    if n in {"improvement", "task", "chore", "refactor", "technical debt"}:
        return "improvement"
    return "other"


def _extract_comment_text(comment: Any) -> str:
    """Extract plain text from a Jira ADF comment, if possible."""
    if not comment:
        return ""
    if isinstance(comment, str):
        return comment
    if isinstance(comment, dict):
        # Try ADF format
        content = comment.get("content", [])
        texts: List[str] = []
        for node in content:
            if isinstance(node, dict):
                node_content = node.get("content", [])
                for leaf in node_content:
                    if isinstance(leaf, dict) and leaf.get("type") == "text":
                        texts.append(leaf.get("text", ""))
        return " ".join(texts).strip()
    return str(comment)


def sanitize_label(label: str) -> str:
    cleaned = label.strip().lower().replace(" ", "-")
    return "".join(ch for ch in cleaned if ch.isalnum() or ch in {"-", "_"})


def load_settings() -> Settings:
    load_dotenv()
    base_url = os.getenv("JIRA_BASE_URL", "").strip().rstrip("/")
    email = os.getenv("JIRA_EMAIL", "").strip()
    api_token = os.getenv("JIRA_API_TOKEN", "").strip()

    missing = [
        key
        for key, val in {
            "JIRA_BASE_URL": base_url,
            "JIRA_EMAIL": email,
            "JIRA_API_TOKEN": api_token,
        }.items()
        if not val
    ]
    if missing:
        for key in missing:
            typer.secho(f"Missing environment variable: {key}", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    return Settings(base_url=base_url, email=email, api_token=api_token)


class JiraClient:
    def __init__(self, settings: Settings) -> None:
        self.base_url = settings.base_url
        self.session = requests.Session()
        self.session.auth = (settings.email, settings.api_token)
        self.session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}{path}"
        max_attempts = 4
        retryable_statuses = {429, 500, 502, 503, 504}

        for attempt in range(1, max_attempts + 1):
            try:
                response = self.session.request(method, url, timeout=30, **kwargs)
            except requests.RequestException as exc:
                if attempt >= max_attempts:
                    raise RuntimeError(f"{method} {path} failed after retries: {exc}") from exc
                time.sleep(min(2 ** (attempt - 1), 8))
                continue

            if response.status_code < 400:
                if response.text:
                    return response.json()
                return {}

            if response.status_code in retryable_statuses and attempt < max_attempts:
                retry_after = response.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = min(int(retry_after), 30)
                else:
                    delay = min(2 ** (attempt - 1), 8)
                time.sleep(delay)
                continue

            msg = f"{method} {path} failed ({response.status_code}): {response.text[:400]}"
            raise RuntimeError(msg)

        raise RuntimeError(f"{method} {path} failed after retries")

    def current_user(self) -> Dict[str, Any]:
        return self._request("GET", "/rest/api/3/myself")

    def search_issues(self, jql: str, fields: Iterable[str], max_results: int = 500) -> List[Dict[str, Any]]:
        issues: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()
        start_at = 0
        next_page_token: Optional[str] = None
        page_size = 50
        selected_request: Optional[Dict[str, str]] = None

        search_candidates = [
            {
                "method": "POST",
                "path": "/rest/api/3/search/jql",
                "payload": "json",
                "pagination": "nextPageToken",
            },
            {
                "method": "GET",
                "path": "/rest/api/3/search/jql",
                "payload": "params",
                "pagination": "nextPageToken",
            },
            {
                "method": "POST",
                "path": "/rest/api/3/search",
                "payload": "json",
                "pagination": "startAt",
            },
            {
                "method": "GET",
                "path": "/rest/api/3/search",
                "payload": "params",
                "pagination": "startAt",
            },
        ]

        while True:
            payload = {
                "jql": jql,
                "maxResults": min(page_size, max_results - len(issues)),
                "fields": list(fields),
            }
            current_mode = selected_request["pagination"] if selected_request else None
            if current_mode == "startAt":
                payload["startAt"] = start_at
            elif current_mode == "nextPageToken" and next_page_token:
                payload["nextPageToken"] = next_page_token

            if selected_request is None:
                data = None
                last_error: Optional[Exception] = None

                for candidate in search_candidates:
                    try:
                        trial_payload = dict(payload)
                        if candidate["pagination"] == "startAt":
                            trial_payload["startAt"] = start_at
                        elif candidate["pagination"] == "nextPageToken":
                            trial_payload.pop("startAt", None)
                            if next_page_token:
                                trial_payload["nextPageToken"] = next_page_token
                        kwargs = {candidate["payload"]: payload}
                        kwargs = {candidate["payload"]: trial_payload}
                        data = self._request(candidate["method"], candidate["path"], **kwargs)
                        selected_request = candidate
                        break
                    except Exception as exc:  # pylint: disable=broad-except
                        last_error = exc

                if data is None:
                    if last_error:
                        raise last_error
                    raise RuntimeError("Unable to query Jira search API")
            else:
                request_payload = dict(payload)
                if selected_request["pagination"] == "nextPageToken":
                    request_payload.pop("startAt", None)
                    if next_page_token:
                        request_payload["nextPageToken"] = next_page_token
                kwargs = {selected_request["payload"]: payload}
                kwargs = {selected_request["payload"]: request_payload}
                data = self._request(selected_request["method"], selected_request["path"], **kwargs)

            batch = data.get("issues", [])
            added_in_batch = 0
            for issue in batch:
                key = issue.get("key")
                if key and key in seen_keys:
                    continue
                if key:
                    seen_keys.add(key)
                issues.append(issue)
                added_in_batch += 1

            if not batch or added_in_batch == 0 or len(issues) >= max_results:
                break
            if selected_request and selected_request["pagination"] == "nextPageToken":
                next_page_token = data.get("nextPageToken")
                if not next_page_token or data.get("isLast") is True:
                    break
            else:
                start_at += len(batch)

        return issues[:max_results]

    def get_issue_comments(self, issue_key: str) -> List[Dict[str, Any]]:
        comments: List[Dict[str, Any]] = []
        start_at = 0
        page_size = 100

        while True:
            data = self._request(
                "GET",
                f"/rest/api/3/issue/{issue_key}/comment",
                params={"startAt": start_at, "maxResults": page_size},
            )
            batch = data.get("comments", [])
            comments.extend(batch)
            if not batch or start_at + len(batch) >= data.get("total", 0):
                break
            start_at += len(batch)

        return comments

    def get_issue_changelog(self, issue_key: str) -> List[Dict[str, Any]]:
        histories: List[Dict[str, Any]] = []
        start_at = 0
        page_size = 100

        while True:
            data = self._request(
                "GET",
                f"/rest/api/3/issue/{issue_key}/changelog",
                params={"startAt": start_at, "maxResults": page_size},
            )
            batch = data.get("values", [])
            histories.extend(batch)
            if not batch or start_at + len(batch) >= data.get("total", 0):
                break
            start_at += len(batch)

        return histories

    def create_subtask(
        self,
        parent_key: str,
        summary: str,
        description: str,
        subtask_issue_type: str = "Sub-task",
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        parent = self._request("GET", f"/rest/api/3/issue/{parent_key}")
        project_key = parent["fields"]["project"]["key"]

        payload: Dict[str, Any] = {
            "fields": {
                "project": {"key": project_key},
                "parent": {"key": parent_key},
                "summary": summary,
                "description": to_adf(description),
                "issuetype": {"name": subtask_issue_type},
            }
        }
        if labels:
            payload["fields"]["labels"] = labels

        return self._request("POST", "/rest/api/3/issue", json=payload)

    def get_transitions(self, issue_key: str) -> List[Dict[str, Any]]:
        data = self._request("GET", f"/rest/api/3/issue/{issue_key}/transitions")
        return data.get("transitions", [])

    def transition_issue(self, issue_key: str, transition_id: str) -> None:
        self._request(
            "POST",
            f"/rest/api/3/issue/{issue_key}/transitions",
            json={"transition": {"id": transition_id}},
        )

    def get_worklogs(self, issue_key: str) -> List[Dict[str, Any]]:
        """Get all work logs for a given issue."""
        worklogs: List[Dict[str, Any]] = []
        start_at = 0
        page_size = 100

        while True:
            data = self._request(
                "GET",
                f"/rest/api/3/issue/{issue_key}/worklog",
                params={"startAt": start_at, "maxResults": page_size},
            )
            batch = data.get("worklogs", [])
            worklogs.extend(batch)
            if not batch or start_at + len(batch) >= data.get("total", 0):
                break
            start_at += len(batch)

        return worklogs

    def get_worklogs_bulk(self, issue_ids: List[str]) -> List[Dict[str, Any]]:
        """Get work logs for a list of **issue IDs** (POST /rest/api/3/worklog/list).
        Note: this endpoint actually accepts worklog IDs, not issue IDs.
        We fall back to a worklog ID approach or just return empty.
        """
        # This endpoint accepts worklog IDs, not issue IDs.
        # We use it via worklog/updated flow or just return empty.
        return []


def find_transition_id(transitions: List[Dict[str, Any]], target_name: str) -> Optional[str]:
    normalized_target = normalize_status_name(target_name)

    for transition in transitions:
        name = normalize_status_name(transition.get("name", ""))
        if name == normalized_target:
            return transition.get("id")

    for transition in transitions:
        name = normalize_status_name(transition.get("name", ""))
        if normalized_target in name or name in normalized_target:
            return transition.get("id")

    return None


@app.command("auth-check")
def auth_check() -> None:
    """Verify Jira credentials and print current account info."""
    client = JiraClient(load_settings())
    user = client.current_user()
    typer.secho("Authentication OK", fg=typer.colors.GREEN)
    typer.echo(f"Display name: {user.get('displayName', 'n/a')}")
    typer.echo(f"Email: {user.get('emailAddress', 'n/a')}")
    typer.echo(f"Account ID: {user.get('accountId', 'n/a')}")


def _prompt_if_none(value: Optional[str], prompt_text: str, default: Optional[str] = None) -> str:
    """Return value if set, otherwise prompt the user. Falls back to default if provided."""
    if value:
        return value
    if default:
        return typer.prompt(prompt_text, default=default)
    return typer.prompt(prompt_text)


def _build_activity_rows(
    issues: List[Dict[str, Any]],
    my_account_id: str,
    assigned_keys: set,
    selected_mode: str,
    start_date: date,
    end_date: date,
    client: "JiraClient",
    base_url: str,
) -> List[Dict[str, Any]]:
    """Process raw Jira issues into activity rows using explicit action criteria."""
    rows: List[Dict[str, Any]] = []
    warnings_emitted = 0

    for issue in issues:
        key = issue.get("key", "")
        issue_fields = issue.get("fields", {})
        assignee = issue_fields.get("assignee") or {}
        assigned_to_me = key in assigned_keys or assignee.get("accountId") == my_account_id

        commented_by_me = False
        assigned_by_me = False
        status_changed_by_me = False

        try:
            comments = client.get_issue_comments(key)
        except Exception as exc:  # pylint: disable=broad-except
            comments = []
            if warnings_emitted < 5:
                typer.secho(
                    f"Warning: failed to load comments for {key}. Continuing without comments. Error: {exc}",
                    fg=typer.colors.YELLOW,
                )
                warnings_emitted += 1

        try:
            changelog = client.get_issue_changelog(key)
        except Exception as exc:  # pylint: disable=broad-except
            changelog = []
            if warnings_emitted < 5:
                typer.secho(
                    f"Warning: failed to load changelog for {key}. Continuing without changelog. Error: {exc}",
                    fg=typer.colors.YELLOW,
                )
                warnings_emitted += 1

        commented_by_me = any(
            c.get("author", {}).get("accountId") == my_account_id
            and c.get("created")
            and within_date_range(c.get("created"), start_date, end_date)
            for c in comments
        )

        for history in changelog:
            if history.get("author", {}).get("accountId") != my_account_id:
                continue
            created = history.get("created")
            if not created or not within_date_range(created, start_date, end_date):
                continue

            for item in history.get("items", []):
                field_name = str(item.get("field", "")).strip().lower()
                if field_name == "assignee":
                    assigned_by_me = True
                if field_name == "status":
                    status_changed_by_me = True

        if selected_mode == "assigned":
            include = assigned_to_me
        elif selected_mode == "involved":
            include = commented_by_me or assigned_by_me or status_changed_by_me
        else:
            include = assigned_to_me or commented_by_me or assigned_by_me or status_changed_by_me

        if not include:
            continue

        issuetype_name = (issue_fields.get("issuetype") or {}).get("name", "")
        updated_raw = issue_fields.get("updated", "")

        rows.append(
            {
                "issue_key": key,
                "summary": issue_fields.get("summary", ""),
                "issue_type": issuetype_name,
                "category": classify_issue(issuetype_name),
                "status": (issue_fields.get("status") or {}).get("name", ""),
                "assignee": assignee.get("displayName", ""),
                "updated": updated_raw,
                "assigned_to_me": str(assigned_to_me).lower(),
                "assigned_by_me": str(assigned_by_me).lower(),
                "status_changed_by_me": str(status_changed_by_me).lower(),
                "commented_by_me": str(commented_by_me).lower(),
                "browse_url": f"{base_url}/browse/{key}",
            }
        )

    return rows


def _deduplicate_activity_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate by issue_key while preserving the first row order and OR-ing action flags."""
    deduped: Dict[str, Dict[str, Any]] = {}
    ordered_keys: List[str] = []

    def _as_bool(value: Any) -> bool:
        return str(value).strip().lower() == "true"

    for row in rows:
        key = str(row.get("issue_key", "")).strip()
        if not key:
            continue
        if key not in deduped:
            deduped[key] = dict(row)
            ordered_keys.append(key)
            continue

        existing = deduped[key]
        for flag in ["assigned_to_me", "assigned_by_me", "status_changed_by_me", "commented_by_me"]:
            existing[flag] = str(_as_bool(existing.get(flag)) or _as_bool(row.get(flag))).lower()

    return [deduped[k] for k in ordered_keys]


ACTIVITY_FIELDNAMES = [
    "issue_key",
    "summary",
    "issue_type",
    "category",
    "status",
    "assignee",
    "updated",
    "assigned_to_me",
    "assigned_by_me",
    "status_changed_by_me",
    "commented_by_me",
    "browse_url",
]

SUBTASK_INPUT_FIELDNAMES = [
    "parent_key",
    "create_subtask",
    "summary",
    "description",
    "category",
    "labels",
    "subtask_issue_type",
]


def _write_csv(path: Path, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _write_subtask_template(path: Path, activities: List[Dict[str, Any]]) -> None:
    """Write a pre-populated subtasks_input.csv template from activities rows."""
    seen_parent_keys: set[str] = set()
    template_rows = [
        {
            "parent_key": row["issue_key"],
            "create_subtask": "no",
            "summary": f"[Subtask] {row['summary']}",
            "description": "",
            "category": row["category"],
            "labels": row["category"],
            "subtask_issue_type": "Sub-task",
        }
        for row in activities
        if row.get("issue_key") and row["issue_key"] not in seen_parent_keys and not seen_parent_keys.add(row["issue_key"])
    ]
    _write_csv(path, SUBTASK_INPUT_FIELDNAMES, template_rows)


def _resolve_run_folder(
    base_path_str: Optional[str],
    from_date: date,
    to_date: date,
    interactive: bool,
) -> Path:
    """
    Resolve or create the run folder. Handles:
    - Prompting for base_path if not provided.
    - Suggesting a folder name.
    - Detecting overlapping existing sessions.
    - Returning the chosen run folder Path.
    """
    base_path_val = _prompt_if_none(
        base_path_str,
        "Base path to store exports",
        default=str(Path.cwd()),
    )
    base_path = Path(base_path_val).expanduser().resolve()
    base_path.mkdir(parents=True, exist_ok=True)

    suggested_name = suggest_run_folder_name(from_date, to_date)

    if interactive:
        folder_name = typer.prompt("Run folder name", default=suggested_name)
    else:
        folder_name = suggested_name
        typer.echo(f"Run folder: {folder_name}")

    # Detect overlapping existing sessions
    overlapping = detect_existing_runs(base_path, from_date, to_date)

    if overlapping:
        typer.secho(
            f"\nFound {len(overlapping)} existing run(s) with overlapping dates:",
            fg=typer.colors.YELLOW,
        )
        for p in overlapping:
            sess = load_session(p)
            typer.echo(f"  {p.name}  ({sess.get('from_date')} → {sess.get('to_date')})")

        typer.echo("\nOptions:")
        typer.echo("  [m] Merge — add new day subfolders into an existing run")
        typer.echo("  [n] New sibling — create a new folder alongside")
        typer.echo("  [c] Cancel")
        choice = typer.prompt("Choice", default="n").strip().lower()

        if choice == "c":
            typer.secho("Cancelled.", fg=typer.colors.YELLOW)
            raise typer.Exit(code=0)
        elif choice == "m":
            if len(overlapping) == 1:
                run_path = overlapping[0]
            else:
                typer.echo("Multiple overlapping runs found. Select one:")
                for i, p in enumerate(overlapping):
                    typer.echo(f"  [{i}] {p.name}")
                idx = int(typer.prompt("Index", default="0"))
                run_path = overlapping[idx]
            typer.secho(f"Merging into: {run_path}", fg=typer.colors.CYAN)
            return run_path

    run_path = create_run_folder(base_path, folder_name)
    typer.secho(f"Run folder: {run_path}", fg=typer.colors.CYAN)
    return run_path


@app.command("export-activities")
def export_activities(
    from_date: Optional[str] = typer.Option(None, "--from-date", help="Start date (YYYY-MM-DD)."),
    to_date: Optional[str] = typer.Option(None, "--to-date", help="End date (YYYY-MM-DD)."),
    base_path: Optional[str] = typer.Option(None, "--base-path", help="Root folder to store exports."),
    mode: Optional[str] = typer.Option(None, "--mode", help="assigned, involved, or both."),
    project: Optional[str] = typer.Option(None, "--project", help="Optional Jira project key filter."),
    max_results: int = typer.Option(500, "--max-results", help="Max issues to inspect."),
    interactive: bool = typer.Option(False, "--interactive", help="Wizard mode: prompt for all values."),
) -> None:
    """Export activities by date range into a structured folder per day."""
    from_date_str = _prompt_if_none(from_date, "From date (YYYY-MM-DD)")
    to_date_str = _prompt_if_none(to_date, "To date (YYYY-MM-DD)")
    start_date = parse_iso_date(from_date_str, "from-date")
    end_date = parse_iso_date(to_date_str, "to-date")

    if end_date < start_date:
        typer.secho("to-date must be >= from-date", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    mode_str = _prompt_if_none(mode if not interactive else None, "Mode (assigned/involved/both)", default="both")
    selected_mode = mode_str.strip().lower()
    if selected_mode not in {"assigned", "involved", "both"}:
        typer.secho("mode must be one of: assigned, involved, both", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    run_path = _resolve_run_folder(base_path, start_date, end_date, interactive)

    client = JiraClient(load_settings())
    me = client.current_user()
    my_account_id = me.get("accountId", "")

    updated_window = f'updated >= "{start_date.isoformat()}" AND updated <= "{end_date.isoformat()}"'
    assigned_clause = (
        "(assignee = currentUser() "
        f'OR assignee WAS currentUser() DURING ("{start_date.isoformat()}","{end_date.isoformat()}"))'
    )

    # The commented() function uses "before" semantics. Move to next day to include end_date.
    end_date_plus_one = date.fromordinal(end_date.toordinal() + 1)
    comment_clause = (
        "issue in commented(" 
        f'"by currentUser() after {start_date.isoformat()} before {end_date_plus_one.isoformat()}"'
        ")"
    )
    assigned_by_me_clause = (
        f'assignee changed BY currentUser() DURING ("{start_date.isoformat()}","{end_date.isoformat()}")'
    )
    status_changed_clause = (
        f'status changed BY currentUser() DURING ("{start_date.isoformat()}","{end_date.isoformat()}")'
    )

    if selected_mode == "assigned":
        activity_clause = assigned_clause
    elif selected_mode == "involved":
        activity_clause = f"({assigned_by_me_clause} OR {status_changed_clause} OR {comment_clause})"
    else:
        activity_clause = (
            f"({assigned_clause} OR {assigned_by_me_clause} OR {status_changed_clause} OR {comment_clause})"
        )

    jql_parts = [updated_window, activity_clause]
    if project:
        jql_parts.append(f"project = {project}")
    jql = " AND ".join(jql_parts) + " ORDER BY updated DESC"

    # Collect all keys that were assigned to user (to mark assigned_to_me correctly)
    assigned_keys: set[str] = set()
    assigned_jql = " AND ".join(
        [updated_window, assigned_clause] + ([f"project = {project}"] if project else [])
    )
    for item in client.search_issues(jql=assigned_jql, fields=["summary"], max_results=max_results):
        key = item.get("key")
        if key:
            assigned_keys.add(key)

    typer.echo(f"Running JQL: {jql}")
    issues = client.search_issues(jql=jql, fields=["summary", "issuetype", "status", "assignee", "updated", "created"], max_results=max_results)
    typer.echo(f"Found {len(issues)} candidate issues")

    all_rows = _build_activity_rows(
        issues=issues,
        my_account_id=my_account_id,
        assigned_keys=assigned_keys,
        selected_mode=selected_mode,
        start_date=start_date,
        end_date=end_date,
        client=client,
        base_url=client.base_url,
    )
    all_rows = _deduplicate_activity_rows(all_rows)

    # Group rows by the date portion of the updated field
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for row in all_rows:
        try:
            day_key = parse_jira_datetime(row["updated"]).date().isoformat()
        except (ValueError, KeyError):
            day_key = "unknown"
        by_day.setdefault(day_key, []).append(row)

    # Write per-day files
    days_written = 0
    for day_key, day_rows in sorted(by_day.items()):
        try:
            day = date.fromisoformat(day_key)
        except ValueError:
            day_path = run_path / day_key
            day_path.mkdir(parents=True, exist_ok=True)
        else:
            day_path = create_day_folder(run_path, day)

        activities_path = day_path / ACTIVITIES_CSV
        _write_csv(activities_path, ACTIVITY_FIELDNAMES, day_rows)

        subtasks_path = day_path / SUBTASKS_INPUT_CSV
        if not subtasks_path.exists():
            _write_subtask_template(subtasks_path, day_rows)
            typer.echo(f"  {day_key}: {len(day_rows)} activities → {activities_path.name}, template → {subtasks_path.name}")
        else:
            typer.echo(f"  {day_key}: {len(day_rows)} activities → {activities_path.name} (subtasks_input.csv already exists, skipped)")
        days_written += 1

    # Write summary CSV at run folder root
    summary_path = run_path / SUMMARY_CSV
    _write_csv(summary_path, ACTIVITY_FIELDNAMES, all_rows)

    # Save session metadata
    save_session(
        run_path,
        {
            "from_date": start_date.isoformat(),
            "to_date": end_date.isoformat(),
            "mode": selected_mode,
            "project": project,
            "account_id": my_account_id,
            "display_name": me.get("displayName", ""),
            "jira_base_url": client.base_url,
            "exported_at": datetime.now().isoformat(),
            "total_activities": len(all_rows),
        },
    )

    typer.secho(
        f"\nExported {len(all_rows)} activities across {days_written} day(s) → {run_path}",
        fg=typer.colors.GREEN,
    )


@app.command("create-subtasks-from-csv")
def create_subtasks_from_csv(
    run_folder: Optional[str] = typer.Option(None, "--run-folder", help="Run folder produced by export-activities."),
    in_file: Optional[str] = typer.Option(None, "--in", help="Single input CSV (ignored when --run-folder is used)."),
    out: Optional[str] = typer.Option(None, "--out", help="Single output CSV (ignored when --run-folder is used)."),
    default_subtask_issue_type: str = typer.Option("Sub-task", "--default-subtask-issue-type"),
    force: bool = typer.Option(False, "--force", help="Recreate subtasks even if subtasks_created.csv already exists for a day."),
    interactive: bool = typer.Option(False, "--interactive", help="Wizard mode."),
) -> None:
    """Create subtasks from subtasks_input.csv in each day subfolder (or from a single CSV)."""
    client = JiraClient(load_settings())

    # ---- Folder-aware mode ----
    if run_folder or (not in_file and not out):
        folder_str = _prompt_if_none(run_folder, "Run folder path")
        run_path = Path(folder_str).expanduser().resolve()
        if not run_path.exists():
            typer.secho(f"Run folder not found: {run_path}", fg=typer.colors.RED)
            raise typer.Exit(code=1)

        day_folders = get_day_folders(run_path)
        if not day_folders:
            typer.secho("No day subfolders found in run folder.", fg=typer.colors.YELLOW)
            raise typer.Exit(code=0)

        total_success = 0
        total_skipped = 0

        for day_path in day_folders:
            input_csv = day_path / SUBTASKS_INPUT_CSV
            if not input_csv.exists():
                typer.secho(f"  {day_path.name}: no {SUBTASKS_INPUT_CSV}, skipping", fg=typer.colors.YELLOW)
                total_skipped += 1
                continue

            output_csv = day_path / SUBTASKS_CREATED_CSV
            if output_csv.exists() and not force:
                typer.secho(
                    f"  {day_path.name}: {SUBTASKS_CREATED_CSV} already exists, skipping (use --force to recreate)",
                    fg=typer.colors.YELLOW,
                )
                total_skipped += 1
                continue

            created_rows = _process_subtask_csv(client, input_csv, default_subtask_issue_type, day_path.name)
            _write_csv(output_csv, ["issue_key", "parent_key", "summary", "category", "status"], created_rows)

            day_success = sum(1 for r in created_rows if r["issue_key"])
            total_success += day_success
            typer.echo(f"  {day_path.name}: created {day_success}/{len(created_rows)} subtasks → {SUBTASKS_CREATED_CSV}")

        typer.secho(f"\nTotal: {total_success} subtasks created, {total_skipped} day(s) skipped.", fg=typer.colors.GREEN)
        return

    # ---- Single-file legacy mode ----
    in_path = _prompt_if_none(in_file, "Input CSV path")
    out_path = out or "created_subtasks.csv"

    created_rows = _process_subtask_csv(client, Path(in_path), default_subtask_issue_type)
    _write_csv(Path(out_path), ["issue_key", "parent_key", "summary", "category", "status"], created_rows)
    success_count = sum(1 for r in created_rows if r["issue_key"])
    typer.secho(f"Created {success_count} subtasks. Results written to {out_path}", fg=typer.colors.GREEN)


def _process_subtask_csv(
    client: "JiraClient",
    csv_path: Path,
    default_subtask_issue_type: str,
    day_label: str = "",
) -> List[Dict[str, Any]]:
    """Read a subtasks_input.csv and create subtasks in Jira. Returns created-row dicts."""
    created_rows: List[Dict[str, Any]] = []

    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        required = {"parent_key", "summary", "description"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            typer.secho(
                f"  {day_label}: input CSV missing columns: {', '.join(sorted(missing))} — skipping",
                fg=typer.colors.RED,
            )
            return []

        for index, row in enumerate(reader, start=2):
            create_subtask_raw = (row.get("create_subtask") or "").strip().lower()
            if create_subtask_raw and create_subtask_raw not in {"1", "true", "yes", "y", "si", "s"}:
                continue

            parent_key = (row.get("parent_key") or "").strip()
            summary = (row.get("summary") or "").strip()
            description = (row.get("description") or "").strip()
            category = (row.get("category") or "").strip()
            issue_type = (row.get("subtask_issue_type") or "").strip() or default_subtask_issue_type

            if not parent_key or not summary or not description:
                typer.secho(
                    f"  {day_label} row {index}: missing parent_key, summary, or description — skipping",
                    fg=typer.colors.YELLOW,
                )
                continue

            labels: List[str] = []
            csv_labels = (row.get("labels") or "").strip()
            if csv_labels:
                labels.extend(sanitize_label(x) for x in csv_labels.split(",") if x.strip())
            if category:
                labels.append(sanitize_label(category))
            labels = [lbl for lbl in sorted(set(labels)) if lbl]

            effective_description = f"Category: {category}\n\n{description}" if category else description

            try:
                created = client.create_subtask(
                    parent_key=parent_key,
                    summary=summary,
                    description=effective_description,
                    subtask_issue_type=issue_type,
                    labels=labels or None,
                )
                subtask_key = created.get("key", "")
                typer.echo(f"    Created {subtask_key} under {parent_key}")
                created_rows.append({"issue_key": subtask_key, "parent_key": parent_key, "summary": summary, "category": category, "status": "created"})
            except Exception as exc:  # pylint: disable=broad-except
                typer.secho(f"    Failed row {index} ({parent_key}): {exc}", fg=typer.colors.RED)
                created_rows.append({"issue_key": "", "parent_key": parent_key, "summary": summary, "category": category, "status": f"failed: {exc}"})


    return created_rows


@app.command("transition-subtasks")
def transition_subtasks(
    run_folder: Optional[str] = typer.Option(None, "--run-folder", help="Run folder produced by export-activities."),
    in_file: Optional[str] = typer.Option(None, "--in", help="Single input CSV (ignored when --run-folder is used)."),
    key_column: str = typer.Option("issue_key", "--key-column", help="CSV column containing issue keys."),
    in_progress_name: str = typer.Option("In Progress", "--in-progress-name"),
    done_name: str = typer.Option("Done", "--done-name"),
    skip_in_progress: bool = typer.Option(False, "--skip-in-progress", help="Skip the in-progress transition."),
    interactive: bool = typer.Option(False, "--interactive", help="Wizard mode."),
) -> None:
    """Transition subtasks from In Progress to Done for each day in a run folder (or single CSV)."""
    client = JiraClient(load_settings())

    # ---- Folder-aware mode ----
    if run_folder or not in_file:
        folder_str = _prompt_if_none(run_folder, "Run folder path")
        run_path = Path(folder_str).expanduser().resolve()
        if not run_path.exists():
            typer.secho(f"Run folder not found: {run_path}", fg=typer.colors.RED)
            raise typer.Exit(code=1)

        day_folders = get_day_folders(run_path)
        if not day_folders:
            typer.secho("No day subfolders found in run folder.", fg=typer.colors.YELLOW)
            raise typer.Exit(code=0)

        total_success = 0
        total_skipped = 0

        for day_path in day_folders:
            input_csv = day_path / SUBTASKS_CREATED_CSV
            if not input_csv.exists():
                typer.secho(f"  {day_path.name}: no {SUBTASKS_CREATED_CSV}, skipping", fg=typer.colors.YELLOW)
                total_skipped += 1
                continue

            results = _process_transitions(
                client, input_csv, key_column, in_progress_name, done_name, skip_in_progress, day_path.name
            )
            output_csv = day_path / TRANSITION_RESULTS_CSV
            _write_csv(output_csv, ["issue_key", "status", "detail"], results)

            day_success = sum(1 for r in results if r["status"] == "done")
            total_success += day_success
            typer.echo(f"  {day_path.name}: transitioned {day_success}/{len(results)} → {TRANSITION_RESULTS_CSV}")

        typer.secho(f"\nTotal: {total_success} transitioned, {total_skipped} day(s) skipped.", fg=typer.colors.GREEN)
        return

    # ---- Single-file legacy mode ----
    results = _process_transitions(client, Path(in_file), key_column, in_progress_name, done_name, skip_in_progress)
    success = sum(1 for r in results if r["status"] == "done")
    typer.secho(f"Transitioned {success}/{len(results)} issues", fg=typer.colors.GREEN)


def _process_transitions(
    client: "JiraClient",
    csv_path: Path,
    key_column: str,
    in_progress_name: str,
    done_name: str,
    skip_in_progress: bool,
    day_label: str = "",
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []

    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        headers = set(reader.fieldnames or [])

        effective_key_column = key_column
        if effective_key_column not in headers and "key" in headers:
            effective_key_column = "key"

        if effective_key_column not in headers:
            typer.secho(
                f"  {day_label}: key column '{key_column}' not found in headers: {sorted(headers)} — skipping",
                fg=typer.colors.RED,
            )
            return []

        for index, row in enumerate(reader, start=2):
            issue_key = (row.get(effective_key_column) or "").strip()
            if not issue_key:
                continue

            try:
                transitions = client.get_transitions(issue_key)

                if not skip_in_progress:
                    in_progress_id = find_transition_id(transitions, in_progress_name)
                    if not in_progress_id:
                        raise RuntimeError(
                            f"No transition matching '{in_progress_name}'. "
                            f"Available: {[t.get('name') for t in transitions]}"
                        )
                    client.transition_issue(issue_key, in_progress_id)
                    transitions = client.get_transitions(issue_key)

                done_id = find_transition_id(transitions, done_name)
                if not done_id:
                    raise RuntimeError(
                        f"No transition matching '{done_name}'. "
                        f"Available: {[t.get('name') for t in transitions]}"
                    )
                client.transition_issue(issue_key, done_id)
                typer.echo(f"    Transitioned {issue_key}")
                results.append({"issue_key": issue_key, "status": "done", "detail": ""})
            except Exception as exc:  # pylint: disable=broad-except
                typer.secho(f"    Failed {issue_key}: {exc}", fg=typer.colors.RED)
                results.append({"issue_key": issue_key, "status": "failed", "detail": str(exc)})

    return results


@app.command("time-report")
def time_report(
    from_date: Optional[str] = typer.Option(None, "--from-date", help="Start date (YYYY-MM-DD)."),
    to_date: Optional[str] = typer.Option(None, "--to-date", help="End date (YYYY-MM-DD)."),
    project: Optional[str] = typer.Option(None, "--project", help="Optional Jira project key filter."),
    base_path: Optional[str] = typer.Option(None, "--base-path", help="Root folder to store exports."),
    max_results: int = typer.Option(500, "--max-results", help="Max issues to inspect."),
    interactive: bool = typer.Option(False, "--interactive", help="Wizard mode: prompt for all values."),
    workers: int = typer.Option(10, "--workers", help="Number of parallel threads for fetching worklogs."),
) -> None:
    """
    Export your logged work hours (work logs) by date range.

    Finds issues you were involved with, then fetches work logs concurrently.
    Outputs:
      - Detailed CSV (one row per work log entry)
      - Summary CSV (total hours per day)
      - Total CSV (grand total)
    """
    from_date_str = _prompt_if_none(from_date, "From date (YYYY-MM-DD)")
    to_date_str = _prompt_if_none(to_date, "To date (YYYY-MM-DD)")
    start_date = parse_iso_date(from_date_str, "from-date")
    end_date = parse_iso_date(to_date_str, "to-date")

    if end_date < start_date:
        typer.secho("to-date must be >= from-date", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    run_path = _resolve_run_folder(base_path, start_date, end_date, interactive)

    # ------------------------------------------------------------------ #
    # Step 1: Find issues the user was involved with                     #
    # ------------------------------------------------------------------ #
    client = JiraClient(load_settings())
    me = client.current_user()
    my_account_id = me.get("accountId", "")
    my_display_name = me.get("displayName", "")

    end_date_plus_one = date.fromordinal(end_date.toordinal() + 1)

    assigned_clause = (
        "(assignee = currentUser() "
        f'OR assignee WAS currentUser() DURING ("{start_date.isoformat()}","{end_date.isoformat()}"))'
    )
    comment_clause = (
        "issue in commented("
        f'"by currentUser() after {start_date.isoformat()} before {end_date_plus_one.isoformat()}"'
        ")"
    )
    assigned_by_me_clause = (
        f'assignee changed BY currentUser() DURING ("{start_date.isoformat()}","{end_date.isoformat()}")'
    )
    status_changed_clause = (
        f'status changed BY currentUser() DURING ("{start_date.isoformat()}","{end_date.isoformat()}")'
    )

    activity_clause = (
        f"({assigned_clause} OR {assigned_by_me_clause} OR {status_changed_clause} OR {comment_clause})"
    )

    jql_parts = [activity_clause]
    if project:
        jql_parts.append(f"project = {project}")
    jql = " AND ".join(jql_parts) + " ORDER BY updated DESC"

    typer.echo(f"Finding issues...")
    issues = client.search_issues(
        jql=jql,
        fields=["summary", "issuetype", "project", "status"],
        max_results=max_results,
    )
    total_issues = len(issues)
    typer.echo(f"Found {total_issues} issues to check for work logs")

    if not issues:
        typer.secho("No issues found. Try a wider date range.", fg=typer.colors.YELLOW)
        raise typer.Exit(code=0)

    # ------------------------------------------------------------------ #
    # Step 2: Concurrently fetch worklogs for each issue                 #
    # ------------------------------------------------------------------ #
    # Pre-build issue field cache
    issue_fields: Dict[str, Dict[str, str]] = {}
    issue_keys: List[str] = []
    for issue in issues:
        key = issue.get("key", "")
        if not key:
            continue
        issue_keys.append(key)
        flds = issue.get("fields", {})
        issue_fields[key] = {
            "summary": flds.get("summary", ""),
            "issue_type": (flds.get("issuetype") or {}).get("name", ""),
            "project": (flds.get("project") or {}).get("key", ""),
            "status": (flds.get("status") or {}).get("name", ""),
        }

    # Shared result list (thread-safe via append)
    all_found: List[Dict[str, Any]] = []
    processed_count = 0

    def _fetch_key_worklogs(issue_key: str) -> List[Dict[str, Any]]:
        """Fetch and filter worklogs for a single issue key."""
        results: List[Dict[str, Any]] = []
        try:
            wls = client.get_worklogs(issue_key)
        except Exception:
            return results

        fields = issue_fields.get(issue_key, {})
        for wl in wls:
            author = wl.get("author", {}) or {}
            if author.get("accountId") != my_account_id:
                continue
            started_raw = wl.get("started", "")
            if not started_raw:
                continue
            try:
                started_dt = parse_jira_datetime(started_raw)
                started_date = started_dt.date()
            except (ValueError, TypeError):
                continue
            if not (start_date <= started_date <= end_date):
                continue
            time_sec = wl.get("timeSpentSeconds", 0) or 0
            results.append(
                {
                    "issue_key": issue_key,
                    "summary": fields.get("summary", ""),
                    "issue_type": fields.get("issue_type", ""),
                    "project": fields.get("project", ""),
                    "status": fields.get("status", ""),
                    "started": started_raw,
                    "started_date": started_date.isoformat(),
                    "time_spent_seconds": time_sec,
                    "time_spent_hours": round(time_sec / 3600.0, 2),
                    "description": _extract_comment_text(wl.get("comment", "")),
                    "author": my_display_name,
                }
            )
        return results

    with typer.progressbar(
        length=len(issue_keys),
        label="Fetching worklogs",
        item_show_func=lambda k: k or "",
    ) as bar:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_fetch_key_worklogs, key): key for key in issue_keys
            }
            for future in as_completed(futures):
                key = futures[future]
                try:
                    batch = future.result()
                    all_found.extend(batch)
                except Exception:
                    pass
                bar.update(1, key)

    detail_rows = all_found
    typer.echo(f"Found {len(detail_rows)} work log entries by you across {total_issues} issues")

    if not detail_rows:
        typer.secho(
            f"No work logs found for you ({my_display_name}) in this date range.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=0)

    # ------------------------------------------------------------------ #
    # Step 3: Write outputs                                              #
    # ------------------------------------------------------------------ #
    detail_rows.sort(key=lambda r: (r["started_date"], r["issue_key"]))

    detail_fieldnames = [
        "started_date",
        "issue_key",
        "project",
        "summary",
        "issue_type",
        "status",
        "time_spent_hours",
        "time_spent_seconds",
        "description",
        "author",
    ]
    detail_path = run_path / "time_details.csv"
    _write_csv(detail_path, detail_fieldnames, detail_rows)

    # Build summary per day
    by_day: Dict[str, Dict[str, Any]] = {}
    for row in detail_rows:
        day = row["started_date"]
        if day not in by_day:
            by_day[day] = {"date": day, "total_hours": 0.0, "total_seconds": 0, "entry_count": 0}
        by_day[day]["total_hours"] += row["time_spent_hours"]
        by_day[day]["total_seconds"] += row["time_spent_seconds"]
        by_day[day]["entry_count"] += 1

    summary_rows = sorted(by_day.values(), key=lambda r: r["date"])
    grand_total_hours = sum(r["total_hours"] for r in summary_rows)
    grand_total_seconds = sum(r["total_seconds"] for r in summary_rows)

    summary_fieldnames = ["date", "total_hours", "total_seconds", "entry_count"]
    summary_path = run_path / "time_summary.csv"
    _write_csv(summary_path, summary_fieldnames, summary_rows)

    total_rows = [
        {
            "period": f"{start_date.isoformat()} to {end_date.isoformat()}",
            "total_hours": round(grand_total_hours, 2),
            "total_seconds": grand_total_seconds,
            "total_entries": len(detail_rows),
            "days_with_time": len(summary_rows),
        }
    ]
    total_fieldnames = ["period", "total_hours", "total_seconds", "total_entries", "days_with_time"]
    total_path = run_path / "time_total.csv"
    _write_csv(total_path, total_fieldnames, total_rows)

    # Save session metadata
    save_session(
        run_path,
        {
            "from_date": start_date.isoformat(),
            "to_date": end_date.isoformat(),
            "project": project,
            "account_id": my_account_id,
            "display_name": my_display_name,
            "jira_base_url": client.base_url,
            "exported_at": datetime.now().isoformat(),
            "total_worklogs": len(detail_rows),
            "grand_total_hours": round(grand_total_hours, 2),
        },
    )

    # Console output
    typer.secho(f"\n{'='*55}", fg=typer.colors.CYAN)
    typer.secho(f"  TIME REPORT: {start_date.isoformat()} to {end_date.isoformat()}", fg=typer.colors.CYAN, bold=True)
    typer.secho(f"{'='*55}", fg=typer.colors.CYAN)

    for sr in summary_rows:
        typer.echo(f"  {sr['date']}: {sr['total_hours']:.2f}h ({sr['entry_count']} entries)")

    typer.secho(f"  {'='*40}", fg=typer.colors.CYAN)
    typer.secho(f"  TOTAL: {grand_total_hours:.2f} hours ({grand_total_seconds} seconds)", fg=typer.colors.GREEN, bold=True)
    typer.secho(f"  Across {len(summary_rows)} day(s), {len(detail_rows)} work log entries", fg=typer.colors.GREEN)
    typer.secho(f"{'='*60}\n", fg=typer.colors.CYAN)

    typer.secho(f"Files written:", fg=typer.colors.CYAN)
    typer.echo(f"  Details: {detail_path}")
    typer.echo(f"  Summary: {summary_path}")
    typer.echo(f"  Total:   {total_path}")
    typer.secho(f"\n-> {run_path}", fg=typer.colors.GREEN)


if __name__ == "__main__":
    app()
