# Cooperative SQL Server Auditor

Read-only Python tool for Microsoft SQL Server 2008 and later. It uses only the tables and accounting columns permitted in `config.json`, and it never selects PII columns.

## Install

Install a Microsoft SQL Server ODBC driver (ODBC Driver 17 is the default) and then:

```powershell
python -m pip install -r requirements.txt
```

## Run

### Classic Windows desktop application (MDI design prototype)

```powershell
python coop_auditor.py --mdi-shell
```

This launches the MDI-style Windows desktop shell with the top MenuStrip and left ToolStrip.

### Connection window

Open a form to enter SQL Server settings, test the connection, and save a reusable profile:

```powershell
python coop_auditor.py --gui
```

### Audit Workbench

From the connection window, select **Audit Workbench** to use the local,
read-only analytics workflow. It supports audit projects, CSV/XLSX imports,
or selecting an ODBC DSN, choosing its database/catalog, and importing every
regular table available from that database. ODBC passwords are used only in
memory and are never saved. The import has a configurable maximum-record limit
per table (100,000 by default). It also supports
duplicate/missing/negative/future-date tests, exception ownership and status,
an audit trail, and saved run schedules. Workspace metadata and imported
analysis copies are stored in `.audit_workspace/workbench.db`; source files
and SQL Server data are never modified.

The password is only used for the connection test and is never saved in `server_profiles.json`.

For the `LOAN` database, the **ฐานข้อมูล LOAN** menu provides separate checks for
**โปรแกรมสมาชิกและหุ้น** and **โปรแกรมเงินให้กู้**. Each creates CSV and JSON reports in `reports/`.

### SQL_MEM-01 share-movement preview

The **โปรแกรมสมาชิกและหุ้น** card runs `SQL_MEM-01 รายการเคลื่อนไหวทุนเรือนหุ้น` through the SQL Server
connection entered by the user in the desktop application. The selected Buddhist-era period is converted to
`YYYYMMDD` AD parameters before the query runs. The AI never accesses the database; the filtered results in the
local application can be exported to Excel or PDF.

Windows authentication:

```powershell
python coop_auditor.py --server "SERVER\\INSTANCE" --database COOPDB --trusted-connection
```

SQL authentication (prefer environment variables so the password is not retained in shell history):

```powershell
$env:SQLSERVER_USERNAME = "audit_readonly"
$env:SQLSERVER_PASSWORD = "your-password"
python coop_auditor.py --server "SERVER\\INSTANCE" --database COOPDB
```

The database account should have `SELECT` rights only. Reports are saved under `reports/` as UTF-8 CSV and JSON. Use `--schema` if tables are not in `dbo`.

## Save server name and description

Save a reusable connection profile. The generated `server_profiles.json` retains the server name, database, description and authentication preference, but **never stores a password**.

```powershell
python coop_auditor.py --save-server-profile --profile-name "สำนักงานใหญ่" --description "ฐานข้อมูลผลิตจริง" --server "SERVER\INSTANCE" --database COOPDB --trusted-connection
```

View profiles, then use one for an audit:

```powershell
python coop_auditor.py --list-server-profiles
python coop_auditor.py --profile "สำนักงานใหญ่"
```

For SQL authentication, set `SQLSERVER_PASSWORD` immediately before running the audit. A profile can be removed with `--delete-server-profile "สำนักงานใหญ่"`.

## Audit multiple databases at once

Provide all target database names after `--databases`. The tool creates a separate read-only connection per database and audits them concurrently. The combined CSV and JSON reports include a `database` field.

```powershell
python coop_auditor.py --server "SERVER\INSTANCE" --databases COOPDB_สำนักงานใหญ่ COOPDB_สาขา1 COOPDB_สาขา2 --trusted-connection --workers 3
```

`--workers` limits concurrent database connections (default: 4). You can combine `--profile "สำนักงานใหญ่"` with `--databases` to reuse its server and authentication settings while choosing different databases.
