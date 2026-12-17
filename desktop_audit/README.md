# Cooperative Audit Desktop

## Run
`py -m pip install -r requirements.txt` then `py main_window.py`.

The app stages files locally in `workspace/audit_staging.duckdb`; source files and source databases are never modified.

## Package EXE
`py -m pip install pyinstaller`

`pyinstaller --noconsole --name CooperativeAuditDesktop --collect-all duckdb main_window.py`

The output is in `dist/CooperativeAuditDesktop/`. Package a Python/ODBC architecture that matches the required database driver (both 64-bit is recommended).
