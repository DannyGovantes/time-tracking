# Jira Activity CLI (Python)

Terminal-based workflow to:

1. Export your activities by date range (assigned and/or involved).
2. Create subtasks from a CSV.
3. Move created subtasks to In Progress then Done.

## 1) Install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## 2) Authentication (Jira Cloud)

### What you need from your account

- Jira URL, for example: https://your-company.atlassian.net
- Jira login email
- Atlassian API token

### Create API token

1. Open your Atlassian account security page.
2. Go to API tokens.
3. Create token.
4. Copy token once.

### Configure environment

Copy `.env.example` to `.env` and fill your values.

```powershell
Copy-Item .env.example .env
```

Then test auth:

```powershell
python -m jira_cli auth-check
```

## 3) Export activities by date

This supports:

- assigned: issues assigned to you in the date period
- involved: issues where you commented or changed something in the period
- both: union of both

```powershell
python -m jira_cli export-activities --from-date 2026-04-01 --to-date 2026-04-15 --mode both --out activities.csv
```

Optional project filter:

```powershell
python -m jira_cli export-activities --from-date 2026-04-01 --to-date 2026-04-15 --mode both --project ABC --out activities.csv
```

## 4) Create subtasks from CSV

Use `subtasks_template.csv` as reference. Required columns:

- parent_key
- summary
- description

Run:

```powershell
python -m jira_cli create-subtasks-from-csv --in subtasks_template.csv --out created_subtasks.csv
```

## 5) Move subtasks In Progress -> Done

```powershell
python -m jira_cli transition-subtasks --in created_subtasks.csv
```

If your workflow uses different names than In Progress/Done:

```powershell
python -m jira_cli transition-subtasks --in created_subtasks.csv --in-progress-name "Doing" --done-name "Closed"
```

## Notes

- Jira transitions are workflow-dependent. The command automatically discovers allowed transitions for each issue.
- CSV files are written in UTF-8 with BOM so Excel opens them cleanly on Windows.
- Make sure you have permissions to browse, create issues, and transition issues.
