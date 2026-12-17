"""Local, read-only audit workbench for the cooperative auditor.

This is deliberately not an ACL clone.  It provides the same useful audit
workflow locally: project > dataset > repeatable test > exception > evidence.
Source data is never changed; SQLite stores only workspace metadata, findings,
and an audit trail.
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import struct
import subprocess
import uuid
from collections import Counter
from datetime import date, datetime
from pathlib import Path


class WorkspaceStore:
    def __init__(self, root: Path = Path(".audit_workspace")):
        self.root = root
        root.mkdir(exist_ok=True)
        self.db = root / "workbench.db"
        with self.connect() as conn:
            conn.executescript("""
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS projects (
                  id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT,
                  created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS datasets (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
                  source_path TEXT NOT NULL, columns_json TEXT NOT NULL, rows_json TEXT NOT NULL,
                  imported_at TEXT NOT NULL, FOREIGN KEY(project_id) REFERENCES projects(id));
                CREATE TABLE IF NOT EXISTS analyses (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, dataset_id TEXT NOT NULL,
                  test_name TEXT NOT NULL, parameters_json TEXT NOT NULL, result_json TEXT NOT NULL,
                  run_at TEXT NOT NULL, FOREIGN KEY(project_id) REFERENCES projects(id));
                CREATE TABLE IF NOT EXISTS exceptions_log (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, analysis_id TEXT,
                  severity TEXT NOT NULL, title TEXT NOT NULL, evidence_json TEXT NOT NULL,
                  status TEXT NOT NULL, owner TEXT, note TEXT, created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL, FOREIGN KEY(project_id) REFERENCES projects(id));
                CREATE TABLE IF NOT EXISTS schedules (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, dataset_id TEXT NOT NULL,
                  test_name TEXT NOT NULL, frequency TEXT NOT NULL, enabled INTEGER NOT NULL,
                  created_at TEXT NOT NULL, FOREIGN KEY(project_id) REFERENCES projects(id));
                CREATE TABLE IF NOT EXISTS scripts (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
                  definition_json TEXT NOT NULL, created_at TEXT NOT NULL,
                  FOREIGN KEY(project_id) REFERENCES projects(id));
                CREATE TABLE IF NOT EXISTS robots (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, script_id TEXT NOT NULL,
                  name TEXT NOT NULL, frequency TEXT NOT NULL, enabled INTEGER NOT NULL,
                  created_at TEXT NOT NULL, FOREIGN KEY(project_id) REFERENCES projects(id));
                CREATE TABLE IF NOT EXISTS robot_runs (
                  id TEXT PRIMARY KEY, robot_id TEXT NOT NULL, status TEXT NOT NULL,
                  detail TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
                  FOREIGN KEY(robot_id) REFERENCES robots(id));
                CREATE TABLE IF NOT EXISTS activity_log (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, action TEXT NOT NULL,
                  detail TEXT NOT NULL, happened_at TEXT NOT NULL);
            """)

    def connect(self):
        return sqlite3.connect(self.db)

    @staticmethod
    def now():
        return datetime.now().isoformat(timespec="seconds")

    def log(self, project_id, action, detail):
        with self.connect() as conn:
            conn.execute("INSERT INTO activity_log(project_id, action, detail, happened_at) VALUES(?,?,?,?)",
                         (project_id, action, detail, self.now()))

    def create_project(self, name, description=""):
        project_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("INSERT INTO projects VALUES(?,?,?,?)", (project_id, name.strip(), description.strip(), self.now()))
        self.log(project_id, "PROJECT_CREATED", name.strip())
        return project_id

    def projects(self):
        with self.connect() as conn:
            return conn.execute("SELECT id,name,description,created_at FROM projects ORDER BY created_at DESC").fetchall()

    def add_dataset(self, project_id, name, source_path, columns, rows):
        dataset_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("INSERT INTO datasets VALUES(?,?,?,?,?,?,?)", (dataset_id, project_id, name, str(source_path), json.dumps(columns, ensure_ascii=False), json.dumps(rows, ensure_ascii=False, default=str), self.now()))
        self.log(project_id, "DATASET_IMPORTED", "%s (%d records)" % (name, len(rows)))
        return dataset_id

    def datasets(self, project_id):
        with self.connect() as conn:
            return conn.execute("SELECT id,name,source_path,columns_json,rows_json,imported_at FROM datasets WHERE project_id=? ORDER BY imported_at DESC", (project_id,)).fetchall()

    def get_dataset(self, dataset_id):
        with self.connect() as conn:
            item = conn.execute("SELECT id,project_id,name,source_path,columns_json,rows_json FROM datasets WHERE id=?", (dataset_id,)).fetchone()
        if not item:
            return None
        return {"id": item[0], "project_id": item[1], "name": item[2], "source_path": item[3], "columns": json.loads(item[4]), "rows": json.loads(item[5])}

    def add_analysis(self, project_id, dataset_id, test_name, result):
        analysis_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("INSERT INTO analyses VALUES(?,?,?,?,?,?,?)", (analysis_id, project_id, dataset_id, test_name, "{}", json.dumps(result, ensure_ascii=False, default=str), self.now()))
        self.log(project_id, "TEST_RUN", "%s: %d exception(s)" % (test_name, len(result)))
        return analysis_id

    def add_exception(self, project_id, analysis_id, severity, title, evidence):
        exception_id = str(uuid.uuid4()); now = self.now()
        with self.connect() as conn:
            conn.execute("INSERT INTO exceptions_log VALUES(?,?,?,?,?,?,?,?,?,?,?)", (exception_id, project_id, analysis_id, severity, title, json.dumps(evidence, ensure_ascii=False, default=str), "Open", "", "", now, now))
        self.log(project_id, "EXCEPTION_CREATED", title)

    def exceptions(self, project_id):
        with self.connect() as conn:
            return conn.execute("SELECT id,severity,title,status,owner,note,created_at,evidence_json FROM exceptions_log WHERE project_id=? ORDER BY CASE severity WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, created_at DESC", (project_id,)).fetchall()

    def update_exception(self, exception_id, status, owner, note):
        with self.connect() as conn:
            row = conn.execute("SELECT project_id,title FROM exceptions_log WHERE id=?", (exception_id,)).fetchone()
            conn.execute("UPDATE exceptions_log SET status=?,owner=?,note=?,updated_at=? WHERE id=?", (status, owner, note, self.now(), exception_id))
        if row: self.log(row[0], "EXCEPTION_UPDATED", "%s -> %s" % (row[1], status))

    def recent_log(self, project_id):
        with self.connect() as conn:
            return conn.execute("SELECT happened_at,action,detail FROM activity_log WHERE project_id=? ORDER BY id DESC LIMIT 100", (project_id,)).fetchall()

    def add_schedule(self, project_id, dataset_id, test_name, frequency):
        with self.connect() as conn:
            conn.execute("INSERT INTO schedules VALUES(?,?,?,?,?,?,?)", (str(uuid.uuid4()), project_id, dataset_id, test_name, frequency, 1, self.now()))
        self.log(project_id, "SCHEDULE_CREATED", "%s (%s)" % (test_name, frequency))

    def schedules(self, project_id):
        with self.connect() as conn:
            return conn.execute("SELECT id,test_name,frequency,enabled,created_at FROM schedules WHERE project_id=? ORDER BY created_at DESC", (project_id,)).fetchall()

    def add_script(self, project_id, name, definition):
        script_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("INSERT INTO scripts VALUES(?,?,?,?,?)", (script_id, project_id, name, json.dumps(definition, ensure_ascii=False), self.now()))
        self.log(project_id, "SCRIPT_SAVED", name)
        return script_id

    def scripts(self, project_id):
        with self.connect() as conn:
            return conn.execute("SELECT id,name,definition_json,created_at FROM scripts WHERE project_id=? ORDER BY created_at DESC", (project_id,)).fetchall()

    def add_robot(self, project_id, script_id, name, frequency):
        robot_id = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("INSERT INTO robots VALUES(?,?,?,?,?,?,?)", (robot_id, project_id, script_id, name, frequency, 1, self.now()))
        self.log(project_id, "ROBOT_CREATED", name)
        return robot_id

    def robots(self, project_id):
        with self.connect() as conn:
            return conn.execute("SELECT id,script_id,name,frequency,enabled,created_at FROM robots WHERE project_id=? ORDER BY created_at DESC", (project_id,)).fetchall()

    def add_robot_run(self, robot_id, status, detail):
        run_id = str(uuid.uuid4()); now = self.now()
        with self.connect() as conn:
            conn.execute("INSERT INTO robot_runs VALUES(?,?,?,?,?,?)", (run_id, robot_id, status, detail, now, now))
        return run_id


def import_file(path: str):
    source = Path(path)
    if source.suffix.lower() == ".csv":
        for encoding in ("utf-8-sig", "utf-8", "cp874"):
            try:
                with source.open("r", encoding=encoding, newline="") as handle:
                    return _normalise_rows(list(csv.DictReader(handle)))
            except UnicodeDecodeError:
                continue
        raise ValueError("ไม่สามารถอ่าน encoding ของ CSV ได้")
    if source.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        book = load_workbook(source, read_only=True, data_only=True)
        sheet = book.active
        values = sheet.iter_rows(values_only=True)
        headers = [str(value).strip() if value is not None else "" for value in next(values, ())]
        rows = [{headers[index]: value for index, value in enumerate(row) if headers[index]} for row in values]
        return _normalise_rows(rows)
    raise ValueError("รองรับเฉพาะ CSV, XLSX และ XLSM")


def import_odbc(connection_string, query, username="", password="", limit=100000):
    """Read a result set from any ODBC data source into a local analysis copy.

    Only a single SELECT or WITH query is accepted. Credentials are appended to
    the in-memory connection string only, and are never persisted.
    """
    try:
        import pyodbc
    except ImportError as exc:
        raise RuntimeError("ต้องติดตั้ง pyodbc และ ODBC driver ของแหล่งข้อมูลก่อน") from exc
    if not connection_string.strip():
        raise ValueError("กรุณาระบุ DSN หรือ ODBC connection string")
    clean_query = query.strip().rstrip(";")
    if not clean_query or not clean_query.casefold().startswith(("select", "with")):
        raise ValueError("อนุญาตเฉพาะคำสั่ง SELECT หรือ WITH ... SELECT")
    if any(token in clean_query.casefold() for token in (";", " insert ", " update ", " delete ", " drop ", " alter ", " create ", " truncate ", " exec ")):
        raise ValueError("คำสั่ง ODBC ต้องเป็น read-only SELECT เพียงคำสั่งเดียว")
    if limit < 1 or limit > 1000000:
        raise ValueError("จำนวนแถวต้องอยู่ระหว่าง 1 ถึง 1,000,000")
    secure_connection = connection_string.strip().rstrip(";") + ";"
    if username or password:
        if not username or not password: raise ValueError("กรุณาระบุทั้ง Username และ Password")
        secure_connection += "UID=%s;PWD=%s;" % (username, password)
    connection = pyodbc.connect(secure_connection, timeout=20)
    try:
        cursor = connection.cursor()
        cursor.execute(clean_query)
        columns = [item[0] for item in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchmany(limit)]
    finally:
        connection.close()
    return _normalise_rows(rows)


def _odbc_connect(connection_string, username="", password="", database=""):
    try:
        import pyodbc
    except ImportError as exc:
        raise RuntimeError("ต้องติดตั้ง pyodbc และ ODBC driver ของแหล่งข้อมูลก่อน") from exc
    source = connection_string.strip().rstrip(";")
    if not source:
        raise ValueError("กรุณาเลือกชื่อ ODBC/DSN")
    if database:
        if ";" in database: raise ValueError("ชื่อฐานข้อมูลไม่ถูกต้อง")
        source += ";DATABASE=" + database
    if username or password:
        if not username or not password: raise ValueError("กรุณาระบุทั้ง Username และ Password")
        source += ";UID=%s;PWD=%s" % (username, password)
    return pyodbc.connect(source + ";", timeout=20)


def list_odbc_sources():
    try:
        import pyodbc
    except ImportError as exc:
        raise RuntimeError("ต้องติดตั้ง pyodbc ก่อน") from exc
    sources = pyodbc.dataSources()
    return sorted(sources.items(), key=lambda item: item[0].casefold())


def odbc_runtime_bitness():
    """ODBC DSNs are isolated by process bitness on Windows."""
    return struct.calcsize("P") * 8


def list_odbc_databases(connection_string, username="", password=""):
    """Return catalogs exposed by an ODBC driver; empty means current catalog."""
    connection = _odbc_connect(connection_string, username, password)
    try:
        try:
            catalogs = sorted({str(row.table_cat) for row in connection.cursor().catalogs() if row.table_cat}, key=str.casefold)
        except Exception:
            catalogs = []
    finally:
        connection.close()
    return catalogs


def import_all_odbc_tables(connection_string, database="", username="", password="", limit=100000, progress=None):
    """Import every regular table surfaced by an ODBC catalog, read-only."""
    if limit < 1 or limit > 1000000: raise ValueError("จำนวนแถวต้องอยู่ระหว่าง 1 ถึง 1,000,000")
    connection = _odbc_connect(connection_string, username, password, database)
    try:
        cursor = connection.cursor()
        tables = []
        for row in cursor.tables(catalog=database or None, tableType="TABLE"):
            name = str(row.table_name)
            if name and not name.startswith("sqlite_"):
                tables.append((str(row.table_cat or ""), str(row.table_schem or ""), name))
        datasets = []
        if progress: progress(0, len(tables), "", "listing")
        for index, (catalog, schema, table) in enumerate(tables, 1):
            parts = [part for part in (catalog, schema, table) if part]
            table_name = ".".join(parts)
            if progress: progress(index - 1, len(tables), table_name, "reading")
            quoted = ".".join('"' + part.replace('"', '""') + '"' for part in parts)
            try:
                table_cursor = connection.cursor(); table_cursor.execute("SELECT * FROM " + quoted)
                columns = [item[0] for item in table_cursor.description]
                rows = [dict(zip(columns, row)) for row in table_cursor.fetchmany(limit)]
                clean_columns, clean_rows = _normalise_rows(rows)
                datasets.append((table_name, clean_columns, clean_rows))
                if progress: progress(index, len(tables), table_name, "done")
            except Exception as exc:
                # One inaccessible or driver-specific table must not prevent the
                # rest of the selected catalog being imported.
                datasets.append((table_name, None, "ERROR: " + str(exc)))
                if progress: progress(index, len(tables), table_name, "error")
        return datasets
    finally:
        connection.close()


def _normalise_rows(rows):
    columns = list(dict.fromkeys(key for row in rows for key in row))
    clean = [{column: "" if row.get(column) is None else str(row.get(column)) for column in columns} for row in rows]
    return columns, clean


def run_test(test_name, columns, rows, selected_column=""):
    """Return portable evidence dictionaries; input rows are never altered."""
    findings = []
    if test_name == "Duplicate records":
        column = selected_column or (columns[0] if columns else "")
        groups = {}
        for index, row in enumerate(rows, 1):
            value = row.get(column, "").strip()
            if value: groups.setdefault(value, []).append(index)
        for value, indexes in groups.items():
            if len(indexes) > 1:
                findings.append({"severity": "High", "title": "Duplicate %s: %s" % (column, value), "evidence": {"column": column, "value": value, "row_numbers": indexes}})
    elif test_name == "Missing values":
        column = selected_column or (columns[0] if columns else "")
        indexes = [index for index, row in enumerate(rows, 1) if not row.get(column, "").strip()]
        if indexes: findings.append({"severity": "Medium", "title": "Missing values in %s" % column, "evidence": {"column": column, "row_numbers": indexes}})
    elif test_name == "Negative amounts":
        column = selected_column or (columns[0] if columns else "")
        indexes = []
        for index, row in enumerate(rows, 1):
            try:
                if float(row.get(column, "").replace(",", "")) < 0: indexes.append(index)
            except ValueError:
                pass
        if indexes: findings.append({"severity": "Medium", "title": "Negative amounts in %s" % column, "evidence": {"column": column, "row_numbers": indexes}})
    elif test_name == "Future dates":
        column = selected_column or (columns[0] if columns else "")
        indexes = []
        for index, row in enumerate(rows, 1):
            raw = row.get(column, "").strip()
            for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%Y %H:%M:%S"):
                try:
                    if datetime.strptime(raw, pattern).date() > date.today(): indexes.append(index)
                    break
                except ValueError:
                    continue
        if indexes: findings.append({"severity": "Low", "title": "Future dates in %s" % column, "evidence": {"column": column, "row_numbers": indexes}})
    return findings


def launch_workbench(parent=None):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    store = WorkspaceStore()
    root = parent or tk.Tk()
    window = tk.Toplevel(root) if parent else root
    window.title("Audit Workbench | Local read-only analytics")
    window.geometry("1240x760"); window.minsize(1000, 620)
    window.configure(bg="#F3F6F9")
    state = {"project_id": None, "dataset_id": None, "exception_id": None}
    style = ttk.Style(window)
    try: style.theme_use("clam")
    except tk.TclError: pass
    style.configure("Workbench.Treeview", rowheight=29, font=("Segoe UI", 10), background="white", fieldbackground="white")
    style.configure("Workbench.Treeview.Heading", background="#163A5F", foreground="white", font=("Segoe UI", 10, "bold"))

    header = tk.Frame(window, bg="#102A43", padx=24, pady=14); header.pack(fill="x")
    tk.Label(header, text="AUDIT WORKBENCH", bg="#102A43", fg="white", font=("Segoe UI", 19, "bold")).pack(side="left")
    tk.Label(header, text="Read-only data analysis • evidence • exception workflow • audit trail", bg="#102A43", fg="#B9D6EA", font=("Segoe UI", 10)).pack(side="left", padx=18)
    body = ttk.Notebook(window); body.pack(fill="both", expand=True, padx=18, pady=16)
    dashboard, data_tab, tests_tab, exceptions_tab, automation_tab, log_tab, script_tab, robot_tab, assistant_tab = (ttk.Frame(body) for _ in range(9))
    for page, title in ((dashboard,"Dashboard"),(data_tab,"Datasets"),(tests_tab,"Tests"),(script_tab,"Script Studio"),(robot_tab,"Robots"),(exceptions_tab,"Results"),(automation_tab,"Automation"),(assistant_tab,"Data Assistant"),(log_tab,"Audit trail")): body.add(page, text=title)

    def current_project_required():
        if not state["project_id"]: messagebox.showwarning("Audit Workbench", "กรุณาสร้างหรือเลือกโครงการก่อน"); return False
        return True

    # Dashboard
    project_var = tk.StringVar(); project_picker = ttk.Combobox(dashboard, textvariable=project_var, state="readonly", width=46)
    ttk.Label(dashboard, text="โครงการตรวจสอบ", font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20, pady=(20,5)); project_picker.pack(anchor="w", padx=20)
    cards = tk.Frame(dashboard, bg="#F3F6F9"); cards.pack(fill="x", padx=20, pady=20)
    card_vars = [tk.StringVar(value="0") for _ in range(4)]
    for idx, title in enumerate(("Datasets", "Open exceptions", "High risk", "Tests run")):
        card = tk.Frame(cards, bg="white", padx=20, pady=15, highlightbackground="#D5DFE8", highlightthickness=1); card.grid(row=0,column=idx,sticky="ew",padx=5); cards.grid_columnconfigure(idx, weight=1)
        tk.Label(card,textvariable=card_vars[idx],bg="white",fg="#1769AA",font=("Segoe UI",24,"bold")).pack(anchor="w"); tk.Label(card,text=title,bg="white",fg="#627D98",font=("Segoe UI",10,"bold")).pack(anchor="w")
    ttk.Label(dashboard, text="เริ่มงาน: สร้างโครงการ → นำเข้า CSV/XLSX → เลือก test → ติดตาม exception", foreground="#627D98").pack(anchor="w", padx=20)

    # Dataset tab
    dataset_bar = ttk.Frame(data_tab); dataset_bar.pack(fill="x", padx=14, pady=12)
    ttk.Button(dataset_bar,text="นำเข้า CSV / Excel",command=lambda: import_dataset()).pack(side="left")
    ttk.Button(dataset_bar,text="ดึงจาก ODBC",command=lambda: import_odbc_dataset()).pack(side="left",padx=6)
    ttk.Button(dataset_bar,text="ดูตัวอย่างข้อมูล",command=lambda: preview_dataset()).pack(side="left",padx=6)
    datasets_tree = ttk.Treeview(data_tab,columns=("name","source","records","imported"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("name","Dataset",240),("source","Source (read-only)",420),("records","Records",100),("imported","Imported",180)): datasets_tree.heading(key,text=title); datasets_tree.column(key,width=width)
    datasets_tree.pack(fill="both",expand=True,padx=14,pady=(0,14))

    # Tests tab
    test_bar = ttk.Frame(tests_tab); test_bar.pack(fill="x", padx=14, pady=12)
    test_var=tk.StringVar(value="Duplicate records"); column_var=tk.StringVar()
    ttk.Label(test_bar,text="Test").pack(side="left"); ttk.Combobox(test_bar,textvariable=test_var,state="readonly",values=("Duplicate records","Missing values","Negative amounts","Future dates"),width=22).pack(side="left",padx=5)
    ttk.Label(test_bar,text="Column").pack(side="left",padx=(14,0)); column_picker=ttk.Combobox(test_bar,textvariable=column_var,state="readonly",width=26); column_picker.pack(side="left",padx=5)
    ttk.Button(test_bar,text="Run test",command=lambda: execute_test()).pack(side="left",padx=8)
    ttk.Button(test_bar,text="Create schedule",command=lambda: create_schedule()).pack(side="left")
    results_tree=ttk.Treeview(tests_tab,columns=("severity","finding","evidence"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("severity","Risk",110),("finding","Finding",420),("evidence","Evidence",550)): results_tree.heading(key,text=title); results_tree.column(key,width=width)
    results_tree.pack(fill="both",expand=True,padx=14,pady=(0,14))

    # Exceptions
    exception_bar=ttk.Frame(exceptions_tab); exception_bar.pack(fill="x",padx=14,pady=12)
    status_var=tk.StringVar(value="Open"); owner_var=tk.StringVar(); note_var=tk.StringVar()
    ttk.Label(exception_bar,text="Status").grid(row=0,column=0); ttk.Combobox(exception_bar,textvariable=status_var,state="readonly",values=("Open","In review","Resolved","Closed"),width=13).grid(row=0,column=1,padx=4)
    ttk.Label(exception_bar,text="Owner").grid(row=0,column=2,padx=(15,0)); ttk.Entry(exception_bar,textvariable=owner_var,width=18).grid(row=0,column=3,padx=4)
    ttk.Label(exception_bar,text="Note").grid(row=0,column=4,padx=(15,0)); ttk.Entry(exception_bar,textvariable=note_var,width=35).grid(row=0,column=5,padx=4)
    ttk.Button(exception_bar,text="Update selected",command=lambda: update_exception()).grid(row=0,column=6,padx=8)
    exceptions_tree=ttk.Treeview(exceptions_tab,columns=("severity","title","status","owner","created"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("severity","Risk",100),("title","Exception",480),("status","Status",110),("owner","Owner",140),("created","Created",160)): exceptions_tree.heading(key,text=title); exceptions_tree.column(key,width=width)
    exceptions_tree.pack(fill="both",expand=True,padx=14,pady=(0,14))

    # Automation & audit log
    ttk.Label(automation_tab,text="Saved schedules are an auditable run plan. They do not alter source data.",foreground="#627D98").pack(anchor="w",padx=14,pady=12)
    schedules_tree=ttk.Treeview(automation_tab,columns=("test","frequency","enabled","created"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("test","Test",260),("frequency","Frequency",160),("enabled","Enabled",100),("created","Created",180)): schedules_tree.heading(key,text=title); schedules_tree.column(key,width=width)
    schedules_tree.pack(fill="both",expand=True,padx=14,pady=(0,14))
    log_tree=ttk.Treeview(log_tab,columns=("when","action","detail"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("when","Timestamp",180),("action","Action",180),("detail","Detail",700)): log_tree.heading(key,text=title); log_tree.column(key,width=width)
    log_tree.pack(fill="both",expand=True,padx=14,pady=14)

    # Script Studio uses a deliberately small JSON-like test definition rather
    # than running arbitrary code. It is portable, reviewable, and safe.
    script_bar=ttk.Frame(script_tab); script_bar.pack(fill="x",padx=14,pady=12)
    ttk.Button(script_bar,text="Save current test as script",command=lambda: save_current_script()).pack(side="left")
    ttk.Button(script_bar,text="Run selected script",command=lambda: run_selected_script()).pack(side="left",padx=6)
    ttk.Button(script_bar,text="Create robot from script",command=lambda: create_robot()).pack(side="left",padx=6)
    scripts_tree=ttk.Treeview(script_tab,columns=("name","definition","created"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("name","Script",220),("definition","Test definition",530),("created","Created",180)): scripts_tree.heading(key,text=title); scripts_tree.column(key,width=width)
    scripts_tree.pack(fill="both",expand=True,padx=14,pady=(0,14))
    robot_bar=ttk.Frame(robot_tab); robot_bar.pack(fill="x",padx=14,pady=12)
    ttk.Button(robot_bar,text="Run selected robot now",command=lambda: run_selected_robot()).pack(side="left")
    robots_tree=ttk.Treeview(robot_tab,columns=("name","frequency","enabled","created"),show="headings",style="Workbench.Treeview")
    for key,title,width in (("name","Robot",300),("frequency","Frequency",180),("enabled","Enabled",100),("created","Created",180)): robots_tree.heading(key,text=title); robots_tree.column(key,width=width)
    robots_tree.pack(fill="both",expand=True,padx=14,pady=(0,14))
    assistant_text=tk.StringVar(value="เลือก Dataset แล้วกดสร้างคำแนะนำ เพื่อเลือก test ที่เหมาะกับคอลัมน์ข้อมูล")
    ttk.Label(assistant_tab,text="Local Data Assistant",font=("Segoe UI",14,"bold")).pack(anchor="w",padx=16,pady=(18,6))
    ttk.Label(assistant_tab,text="สร้างคำแนะนำจากชื่อคอลัมน์และชนิดข้อมูลในเครื่องเท่านั้น ไม่ส่งข้อมูลออกภายนอก",foreground="#627D98").pack(anchor="w",padx=16)
    ttk.Button(assistant_tab,text="Generate test recommendations",command=lambda: recommend_tests()).pack(anchor="w",padx=16,pady=14)
    ttk.Label(assistant_tab,textvariable=assistant_text,justify="left",wraplength=900).pack(anchor="w",padx=16)

    def refresh_projects():
        records=store.projects(); names=["%s  |  %s"%(row[1],row[0]) for row in records]; project_picker.configure(values=names)
        if records and not state["project_id"]: project_picker.current(0); select_project()

    def refresh_all():
        project_id=state["project_id"]
        for tree in (datasets_tree,exceptions_tree,schedules_tree,log_tree,scripts_tree,robots_tree): tree.delete(*tree.get_children())
        if not project_id: return
        datasets=store.datasets(project_id)
        for item in datasets:
            datasets_tree.insert("","end",iid=item[0],values=(item[1],item[2],len(json.loads(item[4])),item[5]))
        exceptions=store.exceptions(project_id); counts=Counter(row[3] for row in exceptions)
        high=sum(1 for row in exceptions if row[1]=="High")
        card_vars[0].set(str(len(datasets))); card_vars[1].set(str(counts.get("Open",0))); card_vars[2].set(str(high))
        with store.connect() as conn: card_vars[3].set(str(conn.execute("SELECT count(*) FROM analyses WHERE project_id=?",(project_id,)).fetchone()[0]))
        for item in exceptions: exceptions_tree.insert("","end",iid=item[0],values=(item[1],item[2],item[3],item[4],item[6]))
        for item in store.schedules(project_id): schedules_tree.insert("","end",iid=item[0],values=(item[1],item[2],"Yes" if item[3] else "No",item[4]))
        for item in store.scripts(project_id): scripts_tree.insert("","end",iid=item[0],values=(item[1],item[2],item[3]))
        for item in store.robots(project_id): robots_tree.insert("","end",iid=item[0],values=(item[2],item[3],"Yes" if item[4] else "No",item[5]))
        for item in store.recent_log(project_id): log_tree.insert("","end",values=item)

    def select_project(_event=None):
        if not project_picker.get(): return
        state["project_id"]=project_picker.get().rsplit(" | ",1)[1]; state["dataset_id"]=None
        results_tree.delete(*results_tree.get_children()); refresh_all()

    def create_project():
        name=simpledialog.askstring("New audit project","ชื่อโครงการตรวจสอบ:",parent=window)
        if not name: return
        description=simpledialog.askstring("New audit project","ขอบเขต/วัตถุประสงค์ (ไม่บังคับ):",parent=window) or ""
        state["project_id"]=store.create_project(name,description); refresh_projects(); project_var.set("%s  |  %s"%(name,state["project_id"])); refresh_all()

    def import_dataset():
        if not current_project_required(): return
        path=filedialog.askopenfilename(parent=window,filetypes=[("Data files","*.csv *.xlsx *.xlsm"), ("CSV","*.csv"), ("Excel","*.xlsx *.xlsm")])
        if not path: return
        try:
            columns,rows=import_file(path)
            if not columns: raise ValueError("ไม่พบหัวคอลัมน์หรือข้อมูล")
            dataset_id=store.add_dataset(state["project_id"],Path(path).stem,path,columns,rows)
            state["dataset_id"]=dataset_id; column_picker.configure(values=columns); column_var.set(columns[0]); refresh_all(); messagebox.showinfo("Imported","นำเข้า %d รายการแล้ว\nเก็บสำเนาเพื่อวิเคราะห์ใน workspace เท่านั้น"%len(rows))
        except Exception as exc: messagebox.showerror("Import failed",str(exc))

    def import_odbc_dataset():
        if not current_project_required(): return
        dialog=tk.Toplevel(window); dialog.title("ดึงทุกตารางจาก ODBC (read-only)"); dialog.transient(window); dialog.grab_set()
        dialog.configure(bg="#F3F6F9"); form=ttk.Frame(dialog,padding=20); form.pack(fill="both",expand=True)
        try:
            sources=list_odbc_sources()
        except Exception as exc:
            messagebox.showerror("ODBC",str(exc),parent=dialog); dialog.destroy(); return
        values={key: tk.StringVar(value=value) for key,value in (("connection",("DSN="+sources[0][0]+";") if sources else "DSN=YOUR_DSN;"),("database",""),("username",""),("limit","100000"))}
        password=tk.StringVar()
        ttk.Label(form,text="ชื่อ ODBC / DSN:").grid(row=0,column=0,sticky="w",pady=4)
        dsn_picker=ttk.Combobox(form,textvariable=values["connection"],values=["DSN="+source[0]+";" for source in sources],width=42); dsn_picker.grid(row=0,column=1,sticky="ew",pady=4)
        ttk.Label(form,text="Database / Catalog:").grid(row=1,column=0,sticky="w",pady=4)
        database_picker=ttk.Combobox(form,textvariable=values["database"],width=42); database_picker.grid(row=1,column=1,sticky="ew",pady=4)
        for row,(key,label) in enumerate((("limit","จำนวนแถวสูงสุดต่อตาราง"),),start=2):
            ttk.Label(form,text=label+":").grid(row=row,column=0,sticky="w",pady=4)
            ttk.Entry(form,textvariable=values[key],width=42).grid(row=row,column=1,sticky="ew",pady=4)
        ttk.Label(form,text="Username (optional):").grid(row=3,column=0,sticky="w",pady=4); ttk.Entry(form,textvariable=values["username"],width=42).grid(row=3,column=1,sticky="ew",pady=4)
        ttk.Label(form,text="Password (optional):").grid(row=4,column=0,sticky="w",pady=4); ttk.Entry(form,textvariable=password,show="*",width=42).grid(row=4,column=1,sticky="ew",pady=4)
        info=tk.StringVar(value="เลือกชื่อ ODBC แล้วกด ‘อ่านรายชื่อฐานข้อมูล’; รหัสผ่านไม่ถูกบันทึก")
        ttk.Label(form,textvariable=info,foreground="#627D98",wraplength=560).grid(row=5,column=0,columnspan=2,sticky="w",pady=(8,12))
        progress_value=tk.IntVar(value=0)
        progress_bar=ttk.Progressbar(form,variable=progress_value,maximum=1,mode="determinate")
        progress_bar.grid(row=6,column=0,columnspan=2,sticky="ew",pady=(0,8))
        def load_databases():
            try:
                catalogs=list_odbc_databases(values["connection"].get(),values["username"].get(),password.get())
                database_picker.configure(values=catalogs)
                if catalogs: values["database"].set(catalogs[0]); info.set("พบ %d ฐานข้อมูล/แค็ตตาล็อก เลือกหนึ่งรายการ แล้วดึงทุกตาราง"%len(catalogs))
                else: info.set("Driver ไม่ส่งรายชื่อ Catalog; เว้นว่างเพื่อใช้ฐานข้อมูลที่กำหนดไว้ใน DSN")
            except Exception as exc: messagebox.showerror("ODBC",str(exc),parent=dialog)
        def choose_odbc_source():
            """DSN picker styled after the Windows ODBC Data Source Administrator."""
            picker=tk.Toplevel(dialog); picker.title("ODBC Data Sources"); picker.transient(dialog); picker.geometry("620x420"); picker.minsize(520,340)
            shell=ttk.Frame(picker,padding=14); shell.pack(fill="both",expand=True)
            ttk.Label(shell,text="Available ODBC Data Sources",font=("Segoe UI",12,"bold")).pack(anchor="w",pady=(0,2))
            ttk.Label(shell,text="โปรแกรมกำลังใช้ ODBC %d-bit — จะแสดงเฉพาะ DSN และ driver %d-bit" % (odbc_runtime_bitness(), odbc_runtime_bitness()),foreground="#627D98").pack(anchor="w",pady=(0,8))
            tree=ttk.Treeview(shell,columns=("name","driver"),show="headings",style="Workbench.Treeview")
            tree.heading("name",text="Name"); tree.heading("driver",text="Driver"); tree.column("name",width=220); tree.column("driver",width=340)
            tree.pack(fill="both",expand=True)
            def populate():
                tree.delete(*tree.get_children())
                for name,driver in list_odbc_sources(): tree.insert("","end",values=(name,driver))
            def use_selected(_event=None):
                selected=tree.selection()
                if not selected: return
                values["connection"].set("DSN="+tree.item(selected[0],"values")[0]+";"); picker.destroy()
            controls=ttk.Frame(shell); controls.pack(fill="x",pady=(10,0))
            ttk.Button(controls,text="Refresh",command=populate).pack(side="left")
            ttk.Button(controls,text="Cancel",command=picker.destroy).pack(side="right")
            ttk.Button(controls,text="Use selected",command=use_selected).pack(side="right",padx=6)
            tree.bind("<Double-1>",use_selected); populate()
            if not tree.get_children():
                ttk.Label(shell,text="ไม่พบ DSN: สร้าง System DSN %d-bit หรือใช้ Python %d-bit ให้ตรงกัน" % (odbc_runtime_bitness(), odbc_runtime_bitness()),foreground="#B42318").pack(anchor="w",pady=(8,0))
        def open_odbc_administrator(bits):
            windows_dir = Path(os.environ.get("WINDIR", r"C:\Windows"))
            folder = "SysWOW64" if bits == 32 else "System32"
            executable = windows_dir / folder / "odbcad32.exe"
            if not executable.exists():
                messagebox.showerror("ODBC", "ไม่พบ " + str(executable), parent=dialog); return
            try:
                subprocess.Popen([str(executable)])
                info.set("สร้าง System DSN ใน ODBC Administrator แล้วกลับมากด ‘เลือก ODBC...’ > Refresh")
            except OSError as exc:
                messagebox.showerror("ODBC", str(exc), parent=dialog)
        def pull_all():
            try:
                def update_progress(current, total, table_name, event):
                    progress_bar.configure(maximum=max(total, 1)); progress_value.set(current)
                    if event == "listing": info.set("กำลังอ่านรายชื่อตารางจาก ODBC...")
                    elif event == "reading": info.set("กำลังดึงตาราง %s  (%d/%d)" % (table_name, current + 1, total))
                    elif event == "done": info.set("ดึงตาราง %s สำเร็จ  (%d/%d)" % (table_name, current, total))
                    else: info.set("ข้ามตาราง %s เนื่องจากอ่านไม่ได้  (%d/%d)" % (table_name, current, total))
                    dialog.update_idletasks()
                datasets=import_all_odbc_tables(values["connection"].get(),values["database"].get(),values["username"].get(),password.get(),int(values["limit"].get()),update_progress)
                imported=0; errors=[]; first_id=None
                for name,columns,rows in datasets:
                    if columns is None: errors.append(name+"\n"+rows); continue
                    dataset_id=store.add_dataset(state["project_id"],name,"ODBC table (connection details not saved)",columns,rows)
                    first_id=first_id or dataset_id; imported+=1
                state["dataset_id"]=first_id; password.set(""); dialog.destroy(); refresh_all()
                messagebox.showinfo("ODBC import","ดึง %d ตารางแล้ว%s"%(imported,("\nข้าม %d ตารางที่อ่านไม่ได้"%len(errors)) if errors else ""))
            except Exception as exc: messagebox.showerror("ODBC import",str(exc),parent=dialog)
        actions=ttk.Frame(form); actions.grid(row=7,column=0,columnspan=2,sticky="e",pady=(4,0)); ttk.Button(actions,text="ยกเลิก",command=dialog.destroy).pack(side="right"); ttk.Button(actions,text="ดึงทุกตารางแบบ Read-only",command=pull_all).pack(side="right",padx=6); ttk.Button(actions,text="อ่านรายชื่อฐานข้อมูล",command=load_databases).pack(side="right",padx=6); ttk.Button(actions,text="เลือก ODBC...",command=choose_odbc_source).pack(side="left"); ttk.Button(actions,text="สร้าง ODBC 32-bit...",command=lambda: open_odbc_administrator(32)).pack(side="left",padx=6); ttk.Button(actions,text="สร้าง ODBC 64-bit...",command=lambda: open_odbc_administrator(64)).pack(side="left")
        form.grid_columnconfigure(1,weight=1)

    def select_dataset(_event=None):
        selected=datasets_tree.selection()
        if not selected: return
        state["dataset_id"]=selected[0]; dataset=store.get_dataset(selected[0]); column_picker.configure(values=dataset["columns"]); column_var.set(dataset["columns"][0] if dataset["columns"] else "")

    def preview_dataset():
        if not state["dataset_id"]: messagebox.showwarning("Audit Workbench","เลือก Dataset ก่อน"); return
        dataset=store.get_dataset(state["dataset_id"]); preview=tk.Toplevel(window); preview.title("Preview | "+dataset["name"]); preview.geometry("1000x520")
        tree=ttk.Treeview(preview,columns=dataset["columns"],show="headings",style="Workbench.Treeview")
        for col in dataset["columns"]: tree.heading(col,text=col); tree.column(col,width=150)
        for row in dataset["rows"][:500]: tree.insert("","end",values=[row.get(col,"") for col in dataset["columns"]])
        tree.pack(fill="both",expand=True,padx=10,pady=10)

    def execute_test():
        if not state["dataset_id"]: messagebox.showwarning("Audit Workbench","เลือก Dataset ก่อน"); return
        dataset=store.get_dataset(state["dataset_id"]); findings=run_test(test_var.get(),dataset["columns"],dataset["rows"],column_var.get())
        analysis_id=store.add_analysis(state["project_id"],dataset["id"],test_var.get(),findings)
        results_tree.delete(*results_tree.get_children())
        for finding in findings:
            results_tree.insert("","end",values=(finding["severity"],finding["title"],json.dumps(finding["evidence"],ensure_ascii=False)))
            store.add_exception(state["project_id"],analysis_id,finding["severity"],finding["title"],finding["evidence"])
        refresh_all(); messagebox.showinfo("Test complete","%s: พบ %d ข้อยกเว้น"%(test_var.get(),len(findings)))

    def save_current_script():
        if not state["dataset_id"]: messagebox.showwarning("Script Studio","เลือก Dataset และตั้งค่า test ก่อน"); return
        name=simpledialog.askstring("Save script","ชื่อ script:",parent=window)
        if not name: return
        store.add_script(state["project_id"],name,{"dataset_id":state["dataset_id"],"test_name":test_var.get(),"column":column_var.get()}); refresh_all()

    def run_script_definition(definition):
        dataset=store.get_dataset(definition["dataset_id"])
        if not dataset: raise ValueError("ไม่พบ Dataset ของ script นี้")
        findings=run_test(definition["test_name"],dataset["columns"],dataset["rows"],definition.get("column",""))
        analysis_id=store.add_analysis(state["project_id"],dataset["id"],definition["test_name"],findings)
        for finding in findings: store.add_exception(state["project_id"],analysis_id,finding["severity"],finding["title"],finding["evidence"])
        return len(findings)

    def run_selected_script():
        selected=scripts_tree.selection()
        if not selected: messagebox.showwarning("Script Studio","เลือก script ก่อน"); return
        item=next((row for row in store.scripts(state["project_id"]) if row[0]==selected[0]),None)
        try:
            count=run_script_definition(json.loads(item[2])); refresh_all(); messagebox.showinfo("Script Studio","รัน %s เสร็จสิ้น: %d ข้อยกเว้น"%(item[1],count))
        except Exception as exc: messagebox.showerror("Script Studio",str(exc))

    def create_robot():
        selected=scripts_tree.selection()
        if not selected: messagebox.showwarning("Robots","เลือก script ก่อน"); return
        script=next((row for row in store.scripts(state["project_id"]) if row[0]==selected[0]),None)
        frequency=simpledialog.askstring("Create robot","ความถี่ เช่น Daily / Weekly / Monthly:",parent=window)
        if frequency: store.add_robot(state["project_id"],script[0],script[1]+" robot",frequency); refresh_all()

    def run_selected_robot():
        selected=robots_tree.selection()
        if not selected: messagebox.showwarning("Robots","เลือก robot ก่อน"); return
        robot=next((row for row in store.robots(state["project_id"]) if row[0]==selected[0]),None)
        script=next((row for row in store.scripts(state["project_id"]) if row[0]==robot[1]),None)
        try:
            count=run_script_definition(json.loads(script[2])); store.add_robot_run(robot[0],"Completed","%d exception(s)"%count); store.log(state["project_id"],"ROBOT_RUN",robot[2]+": %d exception(s)"%count); refresh_all(); messagebox.showinfo("Robots","รัน %s เสร็จสิ้น"%robot[2])
        except Exception as exc:
            store.add_robot_run(robot[0],"Failed",str(exc)); messagebox.showerror("Robots",str(exc))

    def recommend_tests():
        if not state["dataset_id"]: messagebox.showwarning("Data Assistant","เลือก Dataset ก่อน"); return
        dataset=store.get_dataset(state["dataset_id"]); columns=dataset["columns"]
        normalized=" ".join(columns).casefold(); recommendations=[]
        if any(token in normalized for token in ("id","code","เลข", "no")): recommendations.append("Duplicate records — ตรวจรหัส/เลขที่เอกสารซ้ำ")
        if any(token in normalized for token in ("amount","balance","amt","เงิน", "ยอด")): recommendations.append("Negative amounts — ตรวจยอดติดลบ")
        if any(token in normalized for token in ("date","date", "วันที่")): recommendations.append("Future dates และ Aging — ตรวจวันที่ผิดงวด")
        recommendations.append("Missing values — เลือกคอลัมน์สำคัญเพื่อตรวจข้อมูลว่าง")
        assistant_text.set("Dataset: %s\n\nคำแนะนำ:\n• %s"%(dataset["name"],"\n• ".join(recommendations)))

    def create_schedule():
        if not state["dataset_id"]: messagebox.showwarning("Automation","เลือก Dataset และ test ก่อน"); return
        frequency=simpledialog.askstring("Create schedule","ความถี่ เช่น Daily, Weekly, Monthly:",parent=window)
        if frequency: store.add_schedule(state["project_id"],state["dataset_id"],test_var.get(),frequency); refresh_all()

    def select_exception(_event=None):
        selected=exceptions_tree.selection()
        if not selected: return
        state["exception_id"]=selected[0]
        for row in store.exceptions(state["project_id"]):
            if row[0]==selected[0]: status_var.set(row[3]); owner_var.set(row[4] or ""); note_var.set(row[5] or ""); break

    def update_exception():
        if not state["exception_id"]: messagebox.showwarning("Exceptions","เลือก exception ก่อน"); return
        store.update_exception(state["exception_id"],status_var.get(),owner_var.get().strip(),note_var.get().strip()); refresh_all()

    project_picker.bind("<<ComboboxSelected>>",select_project); datasets_tree.bind("<<TreeviewSelect>>",select_dataset); exceptions_tree.bind("<<TreeviewSelect>>",select_exception)
    ttk.Button(dashboard,text="+ New audit project",command=create_project).pack(anchor="w",padx=20,pady=12)
    refresh_projects()
    return window

