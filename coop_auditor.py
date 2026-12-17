#!/usr/bin/env python3
"""Read-only accounting checks for cooperative data on Microsoft SQL Server 2008+."""
import argparse
import csv
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

try:
    import pyodbc
except ImportError:
    pyodbc = None

IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# SQL_MEM-01 is executed only by the desktop app, through the connection supplied
# by its user.  Parameters are the selected raw-database dates (YYYYMMDD), never
# interpolated text.
SQL_MEM_01_QUERY = r"""
WITH ShareMovement AS (
 SELECT TRY_CAST(H.STMN_MEMB_NO AS INT) AS memb_no,
  SUM(CASE WHEN TRIM(CAST(H.STMN_CODE AS VARCHAR(10)))='5' THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_AMT2,0),NULLIF(D.STMN_OLD_BAL,0),NULLIF(H.STMN_SHR_AMT,0),0)) ELSE 0 END) AS opening_value,
  SUM(CASE WHEN TRIM(CAST(H.STMN_CODE AS VARCHAR(10))) IN ('2','3','4') THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_AMT2,0),NULLIF(H.STMN_SHR_AMT,0),0)) ELSE 0 END) AS added_value,
  SUM(CASE WHEN TRIM(CAST(H.STMN_CODE AS VARCHAR(10)))='0' THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_AMT2,0),NULLIF(H.STMN_SHR_AMT,0),NULLIF(H.STMN_EXP_AMT,0),NULLIF(H.STMN_CASH_AMT,0),NULLIF(H.STMN_TRF_AMT,0),NULLIF(H.STMN_CHQ_AMT,0),NULLIF(H.STMN_NET_AMT1,0),NULLIF(H.STMN_NET_AMT2,0),NULLIF(H.STMN_NET_RECV_AMT,0),NULLIF(H.STMN_DOC_AMT,0),NULLIF(D.STMN_OLD_BAL,0),0)) ELSE 0 END) AS withdrawn_value,
  MAX(CASE WHEN TRIM(CAST(H.STMN_CODE AS VARCHAR(10)))='0' THEN H.STMN_DATE END) AS withdraw_date
 FROM FLOMSTMN_H H LEFT JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID
 WHERE H.STMN_DATE BETWEEN ? AND ? AND ISNULL(H.STMN_IS_CANCEL,'')<>'1'
  AND (ISNULL(TRY_CAST(D.STMN_PROM_TYPE AS INT),0)=0 OR TRIM(CAST(H.STMN_CODE AS VARCHAR(10)))='0')
 GROUP BY TRY_CAST(H.STMN_MEMB_NO AS INT)
), CalcShare AS (
 SELECT M.MAST_MEMB_NO AS member_no, TRIM(M.MAST_NAME) AS first_name, TRIM(M.MAST_FNAME) AS last_name,
  CONCAT(TRIM(M.MAST_MEMB_DEPT),' - ',TRIM(DP.DEPT_NAME)) AS department,
  COALESCE(TRIM(ST.STS_TYPE_DESC),TRIM(MG.GRP_DESC),CASE WHEN ISNULL(M.MAST_OUT_STS,'')='1' OR ISNULL(M.MAST_YMD_OUT,'')<>'' THEN N'ลาออก/พ้นสภาพ' ELSE N'สมาชิกปกติ' END) AS member_status,
  CASE WHEN ISNULL(S.opening_value,0)>0 THEN S.opening_value WHEN M.MAST_YMD_IN>=? THEN 0 ELSE (ISNULL(M.MAST_PAID_SHR,0)*10.0)-ISNULL(S.added_value,0)+ISNULL(S.withdrawn_value,0) END AS opening_value,
  ISNULL(S.added_value,0) AS added_value, ISNULL(S.withdrawn_value,0) AS withdrawn_value, ISNULL(S.withdraw_date,'-') AS withdraw_date,
  ISNULL(M.MAST_PAID_SHR,0) AS registered_shares
 FROM FLOMMAST M LEFT JOIN FLOPDEPT DP ON TRIM(CAST(M.MAST_MEMB_DEPT AS VARCHAR(20)))=TRIM(CAST(DP.DEPT_NO AS VARCHAR(20)))
 LEFT JOIN FLOPSTATUS ST ON TRIM(CAST(M.MAST_REC_STS AS VARCHAR(20)))=TRIM(CAST(ST.STS_CODE AS VARCHAR(20)))
 LEFT JOIN FLOPMEMB_GROUP MG ON TRIM(CAST(M.MAST_MEMB_TYPE AS VARCHAR(20)))=TRIM(CAST(MG.GRP_ID AS VARCHAR(20)))
 LEFT JOIN ShareMovement S ON TRY_CAST(M.MAST_MEMB_NO AS INT)=S.memb_no
 WHERE ISNULL(M.MAST_PAID_SHR,0)>0 OR ISNULL(S.added_value,0)>0 OR ISNULL(S.withdrawn_value,0)>0 OR M.MAST_YMD_IN BETWEEN ? AND ? OR M.MAST_YMD_OUT BETWEEN ? AND ?
)
SELECT member_no,first_name,last_name,department,member_status,opening_value/10.0 AS opening_shares,opening_value,added_value/10.0 AS added_shares,added_value,withdrawn_value/10.0 AS withdrawn_shares,withdrawn_value,withdraw_date,(opening_value+added_value-withdrawn_value)/10.0 AS balance_shares,(opening_value+added_value-withdrawn_value) AS balance_value,registered_shares,registered_shares*10.0 AS registered_value,(opening_value+added_value-withdrawn_value)-(registered_shares*10.0) AS difference FROM CalcShare ORDER BY member_no
"""


def safe_identifier(value):
    """Return a safely quoted SQL Server identifier; never interpolate arbitrary input."""
    if not IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid database identifier: %r" % value)
    return "[%s]" % value


def load_config(path):
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
    scope = config.get("audit_scope", {})
    tables = scope.get("allowed_tables_whitelist", [])
    if not tables or not all(isinstance(x, str) and IDENTIFIER.fullmatch(x) for x in tables):
        raise ValueError("audit_scope.allowed_tables_whitelist must contain valid table names")
    return config


def load_profiles(path):
    """Load local connection profiles. Passwords are deliberately never stored."""
    profile_path = Path(path)
    if not profile_path.exists():
        return {"server_profiles": []}
    with profile_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    profiles = data.get("server_profiles", [])
    if not isinstance(profiles, list):
        raise ValueError("Invalid server profiles file")
    return {"server_profiles": profiles}


def save_profiles(path, data):
    profile_path = Path(path)
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = profile_path.with_suffix(profile_path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(str(temporary), str(profile_path))


def profile_by_name(profiles, name):
    for profile in profiles["server_profiles"]:
        if profile.get("name", "").casefold() == name.casefold():
            return profile
    return None


def save_server_profile(args):
    if not args.profile_name or not args.profile_name.strip():
        raise ValueError("--profile-name is required when saving a server profile")
    if not args.server or not args.database:
        raise ValueError("--server and --database are required when saving a server profile")
    profile = {
        "name": args.profile_name.strip(),
        "description": (args.description or "").strip(),
        "server": args.server.strip(),
        "database": args.database.strip(),
        "schema": args.schema,
        "driver": args.driver or "ODBC Driver 17 for SQL Server",
        "trusted_connection": bool(args.trusted_connection),
        "username": (args.username or "").strip()
    }
    # No password is persisted. Supply it at run time via SQLSERVER_PASSWORD or --password.
    profiles = load_profiles(args.profiles_file)
    current = profile_by_name(profiles, profile["name"])
    if current:
        profiles["server_profiles"].remove(current)
    profiles["server_profiles"].append(profile)
    save_profiles(args.profiles_file, profiles)
    print("Saved server profile: " + profile["name"])


def apply_server_profile(args):
    if not args.profile:
        return
    profile = profile_by_name(load_profiles(args.profiles_file), args.profile)
    if not profile:
        raise ValueError("Server profile not found: " + args.profile)
    # Explicit command-line values take precedence over the saved profile.
    for field in ("server", "database", "driver", "username"):
        if not getattr(args, field) and profile.get(field):
            setattr(args, field, profile[field])
    if args.schema == "dbo" and profile.get("schema"):
        args.schema = profile["schema"]
    if profile.get("trusted_connection"):
        args.trusted_connection = True


def connect(args):
    if pyodbc is None:
        raise RuntimeError("Missing dependency: install pyodbc with `pip install -r requirements.txt`.")
    driver = args.driver or os.getenv("SQLSERVER_DRIVER", "ODBC Driver 17 for SQL Server")
    server = args.server or os.getenv("SQLSERVER_SERVER")
    database = args.database or os.getenv("SQLSERVER_DATABASE")
    if not server or not database:
        raise ValueError("Specify --server and --database (or SQLSERVER_SERVER/SQLSERVER_DATABASE).")
    parts = ["DRIVER={%s}" % driver, "SERVER=%s" % server, "DATABASE=%s" % database]
    if args.trusted_connection:
        parts.append("Trusted_Connection=yes")
    else:
        username = args.username or os.getenv("SQLSERVER_USERNAME")
        password = args.password or os.getenv("SQLSERVER_PASSWORD")
        if not username or not password:
            raise ValueError("Use --trusted-connection or provide username/password via arguments or environment.")
        parts.extend(["UID=%s" % username, "PWD=%s" % password])
    return pyodbc.connect(";".join(parts), autocommit=True, timeout=args.timeout)


def working_day_status(args, control_table):
    """Read a control-table work date without assuming a site-specific column name."""
    try:
        connection = connect(args)
        try:
            cursor = connection.cursor()
            row = cursor.execute("SELECT TOP 1 * FROM " + safe_identifier(control_table)).fetchone()
            if not row:
                return "ไม่พบข้อมูลวันทำการ"
            names = [item[0] for item in cursor.description]
            preferred = next((index for index, name in enumerate(names)
                              if any(word in name.upper() for word in ("WORK", "DATE", "YMD", "DAY"))), 0)
            return "%s: %s" % (names[preferred], row[preferred])
        finally:
            connection.close()
    except Exception as exc:
        return "อ่านวันทำการไม่ได้: " + str(exc)


def available_columns(cursor, schema, table):
    rows = cursor.execute(
        "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?", schema, table
    ).fetchall()
    return {row[0].upper(): (row[0], row[1].lower()) for row in rows}


def scalar(cursor, query):
    value = cursor.execute(query).fetchone()[0]
    return value


def finding(table, check, severity, count, detail):
    return {"table": table, "check": check, "severity": severity, "count": int(count or 0), "detail": detail}


def table_checks(cursor, schema, table, targets):
    cols = available_columns(cursor, schema, table)
    qtable = safe_identifier(schema) + "." + safe_identifier(table)
    found = []
    found.append(finding(table, "row_count", "info", scalar(cursor, "SELECT COUNT_BIG(*) FROM " + qtable), "Total records"))

    numeric_types = {"bigint", "int", "smallint", "tinyint", "decimal", "numeric", "money", "smallmoney", "float", "real"}
    date_types = {"date", "datetime", "datetime2", "smalldatetime", "datetimeoffset"}
    for target in targets:
        info = cols.get(target.upper())
        if not info:
            continue
        name, datatype = info
        qcol = safe_identifier(name)
        if datatype in numeric_types:
            nulls = scalar(cursor, "SELECT COUNT_BIG(*) FROM " + qtable + " WHERE " + qcol + " IS NULL")
            negatives = scalar(cursor, "SELECT COUNT_BIG(*) FROM " + qtable + " WHERE " + qcol + " < 0")
            found.append(finding(table, "null_amount", "warning", nulls, "Null values in " + name))
            found.append(finding(table, "negative_amount", "warning", negatives, "Negative values in " + name))
        elif datatype in date_types:
            future = scalar(cursor, "SELECT COUNT_BIG(*) FROM " + qtable + " WHERE " + qcol + " > GETDATE()")
            found.append(finding(table, "future_date", "warning", future, "Future dates in " + name))

    # Business-rule comparisons only run where both columns are physically present.
    pairs = [("LOANAPPROVE_AMT", "LOANREQUEST_AMT", "approved_amount_exceeds_request"),
             ("DEPTCLOSE_DATE", "DEPTOPEN_DATE", "close_date_before_open_date")]
    for left, right, check in pairs:
        if left in cols and right in cols:
            count = scalar(cursor, "SELECT COUNT_BIG(*) FROM " + qtable + " WHERE " + safe_identifier(cols[left][0]) + " < " + safe_identifier(cols[right][0]))
            # Loan approval is the opposite comparison.
            if check == "approved_amount_exceeds_request":
                count = scalar(cursor, "SELECT COUNT_BIG(*) FROM " + qtable + " WHERE " + safe_identifier(cols[left][0]) + " > " + safe_identifier(cols[right][0]))
            found.append(finding(table, check, "high", count, left + " conflicts with " + right))
    return found


def serialize(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def write_report(findings, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = output_dir / ("audit_report_" + stamp + ".json")
    csv_path = output_dir / ("audit_report_" + stamp + ".csv")
    report = {"generated_at": datetime.now().isoformat(), "findings": findings}
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=serialize)
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["database", "table", "check", "severity", "count", "detail"])
        writer.writeheader(); writer.writerows(findings)
    return json_path, csv_path


def audit_database(args, tables, targets, database):
    """Audit one database in an isolated connection; safe to call from a worker thread."""
    connection_args = copy(args)
    connection_args.database = database
    connection = connect(connection_args)
    try:
        cursor = connection.cursor()
        findings = []
        for table in tables:
            if available_columns(cursor, args.schema, table):
                table_findings = table_checks(cursor, args.schema, table, targets)
            else:
                table_findings = [finding(table, "table_missing", "high", 1,
                                          "Table not found in schema " + args.schema)]
            for item in table_findings:
                item["database"] = database
            findings.extend(table_findings)
        return findings
    finally:
        connection.close()


def launch_connection_window(profiles_file="server_profiles.json"):
    """Show a small local form for testing and saving SQL Server connections.

    Passwords are used only for the current connection test and are never written
    to the saved profile file.
    """
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError as exc:
        raise RuntimeError("The connection window requires Tkinter.") from exc

    root = tk.Tk()
    program_title = "ระบบตรวจสอบบัญชีโปรแกรมที่พัฒนาโดย สอ.มอ. โดย สตส.สงขลา"
    root.title(program_title)
    # Audit workspaces prioritize long table-reading sessions: neutral surfaces
    # and high contrast, with colour reserved for state and risk.
    palette = {
        "navy": "#102A43", "navy_2": "#163A5F", "canvas": "#F3F6F9",
        "surface": "#FFFFFF", "line": "#D5DFE8", "text": "#243B53",
        "muted": "#627D98", "primary": "#1769AA", "primary_active": "#0F568F",
        "success": "#167A5B", "warning": "#B7791F", "danger": "#B42318",
        "selected": "#DDEEF9",
    }
    root.configure(bg=palette["canvas"])
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TFrame", background=palette["canvas"])
    style.configure("TLabel", background=palette["canvas"], foreground=palette["text"], font=("Segoe UI", 10))
    style.configure("TButton", foreground=palette["text"], background="#E7EEF5", font=("Segoe UI", 10, "bold"), padding=(14, 8), borderwidth=0)
    style.map("TButton", background=[("active", "#D6E4F0"), ("pressed", "#C6D8E7")])
    style.configure("Primary.TButton", foreground="white", background=palette["primary"], font=("Segoe UI", 10, "bold"), padding=(14, 8), borderwidth=0)
    style.map("Primary.TButton", background=[("active", palette["primary_active"]), ("pressed", "#0C4C7D")])
    style.configure("TEntry", fieldbackground=palette["surface"], padding=7, bordercolor=palette["line"])
    style.configure("TCombobox", fieldbackground=palette["surface"], padding=6, bordercolor=palette["line"])
    style.configure("TLabelframe", background=palette["surface"], bordercolor=palette["line"], relief="solid")
    style.configure("TLabelframe.Label", background=palette["surface"], foreground=palette["text"], font=("Segoe UI", 10, "bold"))
    style.configure("Treeview", background=palette["surface"], fieldbackground=palette["surface"], foreground=palette["text"], rowheight=32, font=("Segoe UI", 10), bordercolor=palette["line"])
    style.configure("Treeview.Heading", background=palette["navy_2"], foreground="white", font=("Segoe UI", 10, "bold"), relief="flat", padding=(8, 9))
    style.map("Treeview", background=[("selected", palette["selected"])], foreground=[("selected", palette["navy"])])
    # The main launcher is a compact centred form. Report pages switch to
    # full-screen after the user has selected a database and audit period.
    root.minsize(760, 650)
    root.update_idletasks()
    launcher_width, launcher_height = 820, 720
    launcher_x = max(0, (root.winfo_screenwidth() - launcher_width) // 2)
    launcher_y = max(0, (root.winfo_screenheight() - launcher_height) // 2)
    root.geometry(f"{launcher_width}x{launcher_height}+{launcher_x}+{launcher_y}")

    def block_window_close():
        messagebox.showinfo("ปิดโปรแกรม", "กรุณาใช้ปุ่ม “ปิดโปรแกรม” หรือ “ออกจากโปรแกรม” ภายในระบบ")

    root.protocol("WM_DELETE_WINDOW", block_window_close)

    def toggle_fullscreen(_event=None):
        root.attributes("-fullscreen", not root.attributes("-fullscreen"))

    root.bind("<F11>", lambda _event: "break")
    root.bind("<Escape>", lambda _event: "break")
    root.brand_image = None
    try:
        from PIL import Image, ImageTk
        logo = Image.open(Path("media/logo.png"))
        logo.thumbnail((140, 100))
        root.brand_image = ImageTk.PhotoImage(logo)
        root.iconphoto(True, root.brand_image)
    except Exception:
        pass

    share_report_columns = [
        ("member_no", "รหัสสมาชิก"), ("first_name", "ชื่อ"), ("last_name", "สกุล"),
        ("department", "หน่วย"), ("member_status", "สถานะสมาชิก"),
        ("opening_shares", "หุ้นยกมา"), ("opening_value", "มูลค่ายกมา (บาท)"),
        ("added_shares", "หุ้นเพิ่ม"), ("added_value", "มูลค่าเพิ่ม (บาท)"),
        ("withdrawn_shares", "หุ้นถอน"), ("withdrawn_value", "มูลค่าถอน (บาท)"),
        ("withdraw_date", "วันที่ถอนหุ้น"), ("balance_shares", "หุ้นคงเหลือ"),
        ("balance_value", "มูลค่าคงเหลือ (บาท)"), ("registered_shares", "หุ้นตามทะเบียน"),
        ("registered_value", "มูลค่าตามทะเบียน (บาท)"), ("difference", "ผลต่าง (บาท)"),
    ]
    # Test-only preview data. It mirrors the output fields and calculations in SQL_MEM-01;
    # nothing in this report calls SQL Server.
    share_report_rows = [
        {"member_no": "10001", "first_name": "สมชาย", "last_name": "ใจดี", "department": "001 - สำนักงานใหญ่", "member_status": "สมาชิกปกติ", "opening_shares": 120, "opening_value": 1200, "added_shares": 12, "added_value": 120, "withdrawn_shares": 0, "withdrawn_value": 0, "withdraw_date": "-", "balance_shares": 132, "balance_value": 1320, "registered_shares": 132, "registered_value": 1320, "difference": 0},
        {"member_no": "10002", "first_name": "สุดา", "last_name": "มั่นคง", "department": "002 - ฝ่ายสินเชื่อ", "member_status": "สมาชิกปกติ", "opening_shares": 80, "opening_value": 800, "added_shares": 10, "added_value": 100, "withdrawn_shares": 5, "withdrawn_value": 50, "withdraw_date": "15/05/2026", "balance_shares": 85, "balance_value": 850, "registered_shares": 85, "registered_value": 850, "difference": 0},
        {"member_no": "10003", "first_name": "วิชัย", "last_name": "พัฒนา", "department": "003 - ฝ่ายการเงิน", "member_status": "ลาออก/พ้นสภาพ", "opening_shares": 50, "opening_value": 500, "added_shares": 0, "added_value": 0, "withdrawn_shares": 50, "withdrawn_value": 500, "withdraw_date": "30/09/2026", "balance_shares": 0, "balance_value": 0, "registered_shares": 0, "registered_value": 0, "difference": 0},
    ]

    def open_share_movement_report(host=None):
        """Run SQL_MEM-01 locally with the user's app connection, then display it."""
        try:
            values = form_args()
            validate_connection_values(values)
            if not audit_period:
                raise ValueError("กรุณากำหนดช่วงตรวจสอบก่อน")
            status.set("กำลังดึงรายงาน SQL_MEM-01..."); root.update_idletasks()
            connection = connect(values)
            try:
                cursor = connection.cursor()
                params = (audit_period["start_ad"], audit_period["end_ad"], audit_period["start_ad"], audit_period["start_ad"], audit_period["end_ad"], audit_period["start_ad"], audit_period["end_ad"])
                rows = cursor.execute(SQL_MEM_01_QUERY, params).fetchall()
                result_keys = [column[0] for column in cursor.description]
                report_rows = [dict(zip(result_keys, row)) for row in rows]
            finally:
                connection.close()
            status.set("ดึงรายงาน SQL_MEM-01 สำเร็จ")
        except Exception as exc:
            status.set("ดึงรายงาน SQL_MEM-01 ไม่สำเร็จ")
            messagebox.showerror("SQL_MEM-01", str(exc))
            return
        if host is None:
            report = tk.Toplevel(root)
            report.title("SQL_MEM-01 | รายการเคลื่อนไหวทุนเรือนหุ้น")
            report.configure(bg="#f3f7fb")
            report.state("zoomed")
            report.bind("<F11>", lambda _event: report.attributes("-fullscreen", not report.attributes("-fullscreen")))
            report.bind("<Escape>", lambda _event: report.attributes("-fullscreen", False))
            content = tk.Frame(report, bg="#f3f7fb", padx=30, pady=24)
            content.pack(fill="both", expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report = root; content = host
        header = tk.Frame(content, bg="#12355b", padx=24, pady=18); header.pack(fill="x")
        tk.Label(header, text="SQL_MEM-01  |  รายการเคลื่อนไหวทุนเรือนหุ้น", bg="#12355b", fg="white",
                 font=("Segoe UI", 21, "bold")).pack(anchor="w")
        tk.Label(header, text="ตรวจสอบ ค้นหา และส่งออกข้อมูลการเคลื่อนไหวทุนเรือนหุ้น", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))
        tk.Label(content, text="งวดตรวจสอบ: " + audit_period.get("display", "ไม่ได้กำหนด"),
                 bg="#f3f7fb", fg="#1677b8", font=("Segoe UI", 11, "bold")).pack(anchor="e", pady=(12, 8))
        toolbar = tk.Frame(content, bg="#f3f7fb")
        toolbar.pack(fill="x", pady=(0, 12))
        tk.Label(toolbar, text="ค้นหา", bg="#f3f7fb", font=("Segoe UI", 12, "bold")).pack(side="left")
        query = tk.StringVar()
        search = ttk.Entry(toolbar, textvariable=query, width=42)
        search.pack(side="left", padx=8)
        tk.Label(toolbar, text="ค้นหารหัสสมาชิก ชื่อ สกุล หรือหน่วย", bg="#f3f7fb", fg="#647a90",
                 font=("Segoe UI", 10)).pack(side="left")
        table_frame = tk.Frame(content, bg="white", highlightbackground="#d9e3ee", highlightthickness=1)
        table_frame.pack(fill="both", expand=True)
        keys = [key for key, _ in share_report_columns]
        tree = ttk.Treeview(table_frame, columns=keys, show="headings", height=18)
        for key, heading in share_report_columns:
            tree.heading(key, text=heading)
            tree.column(key, width=135 if key not in ("department", "member_status") else 185, minwidth=90, anchor="center")
        xscroll = ttk.Scrollbar(table_frame, orient="horizontal", command=tree.xview)
        yscroll = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
        tree.configure(xscrollcommand=xscroll.set, yscrollcommand=yscroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        table_frame.grid_rowconfigure(0, weight=1); table_frame.grid_columnconfigure(0, weight=1)
        visible_rows = []

        def format_value(key, value):
            return f"{value:,.2f}" if key.endswith(("_value", "difference")) else str(value)

        def refresh(*_):
            term = query.get().strip().casefold()
            visible_rows[:] = [row for row in report_rows if not term or term in " ".join(str(row.get(k, "")) for k in keys).casefold()]
            tree.delete(*tree.get_children())
            for row in visible_rows:
                tree.insert("", "end", values=[format_value(key, row.get(key, "")) for key in keys])
            count.set(f"พบ {len(visible_rows)} รายการ")

        def export_excel():
            try:
                from openpyxl import Workbook
                from tkinter import filedialog
                destination = filedialog.asksaveasfilename(title="ส่งออก Excel", defaultextension=".xlsx",
                    initialfile="SQL_MEM-01_รายการเคลื่อนไหวทุนเรือนหุ้น.xlsx", filetypes=[("Excel Workbook", "*.xlsx")])
                if not destination:
                    return
                workbook = Workbook(); sheet = workbook.active; sheet.title = "SQL_MEM-01"
                sheet.append([heading for _, heading in share_report_columns])
                for row in visible_rows:
                    sheet.append([row[key] for key, _ in share_report_columns])
                sheet.freeze_panes = "A2"; sheet.auto_filter.ref = sheet.dimensions
                for column in sheet.columns:
                    sheet.column_dimensions[column[0].column_letter].width = min(max(len(str(cell.value or "")) for cell in column) + 2, 28)
                workbook.save(destination)
                messagebox.showinfo("ส่งออก Excel", "บันทึกไฟล์ Excel แล้ว\n" + destination)
            except Exception as exc:
                messagebox.showerror("ส่งออก Excel ไม่สำเร็จ", str(exc))

        def export_pdf():
            try:
                from tkinter import filedialog
                from reportlab.lib import colors
                from reportlab.lib.pagesizes import landscape, A3
                from reportlab.lib.styles import getSampleStyleSheet
                from reportlab.pdfbase import pdfmetrics
                from reportlab.pdfbase.ttfonts import TTFont
                from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
                destination = filedialog.asksaveasfilename(title="ส่งออก PDF", defaultextension=".pdf",
                    initialfile="SQL_MEM-01_รายการเคลื่อนไหวทุนเรือนหุ้น.pdf", filetypes=[("PDF", "*.pdf")])
                if not destination:
                    return
                data = [[heading for _, heading in share_report_columns]] + [[format_value(key, row[key]) for key, _ in share_report_columns] for row in visible_rows]
                document = SimpleDocTemplate(destination, pagesize=landscape(A3), leftMargin=18, rightMargin=18, topMargin=18, bottomMargin=18)
                thai_font = "THSarabunNew"
                pdfmetrics.registerFont(TTFont(thai_font, r"C:\Windows\Fonts\THSarabunNew.ttf"))
                table = Table(data, repeatRows=1)
                table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#163e66")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, -1), thai_font), ("FONTSIZE", (0, 0), (-1, -1), 9), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#c9d5e0")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
                title_style = getSampleStyleSheet()["Title"]; title_style.fontName = thai_font; title_style.fontSize = 20
                document.build([Paragraph("SQL_MEM-01 รายการเคลื่อนไหวทุนเรือนหุ้น (ข้อมูลตัวอย่าง)", title_style), Spacer(1, 10), table])
                messagebox.showinfo("ส่งออก PDF", "บันทึกไฟล์ PDF แล้ว\n" + destination)
            except Exception as exc:
                messagebox.showerror("ส่งออก PDF ไม่สำเร็จ", str(exc))

        actions = tk.Frame(content, bg="#f3f7fb"); actions.pack(fill="x", pady=(12, 0))
        tk.Button(actions, text="ส่งออก Excel", command=export_excel, bg="#16846b", fg="white", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=16, pady=8).pack(side="right", padx=(8, 0))
        tk.Button(actions, text="ส่งออก PDF", command=export_pdf, bg="#c65435", fg="white", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=16, pady=8).pack(side="right")
        count = tk.StringVar()
        tk.Label(content, textvariable=count, bg="#f3f7fb", fg="#587088", font=("Segoe UI", 10)).pack(anchor="w", pady=(10, 0))
        query.trace_add("write", refresh)
        refresh(); search.focus()

    def open_member_share_detail_report(host=None):
        """SQL_MEM-04: one row per member, with an as-of-date share statement."""
        if not audit_period:
            messagebox.showerror("SQL_MEM-04", "กรุณากำหนดช่วงตรวจสอบก่อน")
            return
        if host is None:
            report = tk.Toplevel(root); report.title("SQL_MEM-04 | รายการเคลื่อนไหวหุ้นแบบละเอียด")
            report.state("zoomed"); report.configure(bg="#f3f7fb")
            body = tk.Frame(report, bg="#f3f7fb", padx=30, pady=24); body.pack(fill="both", expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report = root; body = host
        header = tk.Frame(body, bg="#12355b", padx=24, pady=18); header.pack(fill="x")
        tk.Label(header, text="SQL_MEM-04 | รายการเคลื่อนไหวหุ้นแบบละเอียดรายคน", bg="#12355b", fg="white", font=("Segoe UI", 21, "bold")).pack(anchor="w")
        tk.Label(header, text="ยอดหุ้นคงเหลือ ณ วันที่เลือก • แถวสีแดงคือสมาชิกลาออก • เลือกแถวแล้วกดดูรายละเอียด", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))
        controls = tk.Frame(body, bg="#f3f7fb"); controls.pack(fill="x", pady=14)
        as_of = tk.StringVar(value=audit_period["end_ad"])
        keyword = tk.StringVar()
        tk.Label(controls, text="ดูย้อนหลัง ณ วันที่ (YYYYMMDD)", bg="#f3f7fb", font=("Segoe UI", 11, "bold")).pack(side="left")
        date_entry = ttk.Entry(controls, textvariable=as_of, width=12); date_entry.pack(side="left", padx=(8, 18))
        tk.Label(controls, text="ค้นหา", bg="#f3f7fb", font=("Segoe UI", 11, "bold")).pack(side="left")
        ttk.Entry(controls, textvariable=keyword, width=34).pack(side="left", padx=8)
        columns = ("member_no", "member_since", "rank", "full_name", "member_status", "age", "resign_date", "balance_shares")
        headings = ("เลขสมาชิก", "วันที่เป็นสมาชิก", "ยศ", "ชื่อ-สกุล", "สถานะ", "อายุ", "วันที่ลาออก", "หุ้นคงเหลือ")
        wrap = tk.Frame(body, bg="white", highlightbackground="#d9e3ee", highlightthickness=1); wrap.pack(fill="both", expand=True)
        tree = ttk.Treeview(wrap, columns=columns, show="headings")
        for key, title in zip(columns, headings):
            tree.heading(key, text=title); tree.column(key, width=150 if key != "full_name" else 260, anchor="center", stretch=False)
        tree.tag_configure("resigned", background="#fff1f1", foreground="#b42318")
        ybar = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview); xbar = ttk.Scrollbar(wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        tree.grid(row=0, column=0, sticky="nsew"); ybar.grid(row=0, column=1, sticky="ns"); xbar.grid(row=1, column=0, sticky="ew")
        wrap.grid_rowconfigure(0, weight=1); wrap.grid_columnconfigure(0, weight=1)
        rows, visible = [], []
        summary = tk.StringVar(); tk.Label(body, textvariable=summary, bg="#f3f7fb", fg="#587088", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(8, 0))

        def member_columns(cursor):
            names = {str(row[0]).upper() for row in cursor.execute("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME='FLOMMAST'").fetchall()}
            def first(*choices): return next((name for name in choices if name in names), None)
            return first("MAST_RANK", "MAST_TITLE", "MAST_PREFIX"), first("MAST_BIRTHDATE", "MAST_BIRTH_DAY", "MAST_YMD_BIRTH", "MAST_BIRTH_YMD")

        def load_rows():
            selected = as_of.get().strip()
            if not re.fullmatch(r"\d{8}", selected):
                messagebox.showerror("SQL_MEM-04", "วันที่ต้องเป็นรูปแบบ YYYYMMDD", parent=report); return
            try:
                values = form_args(); validate_connection_values(values); status.set("กำลังดึง SQL_MEM-04..."); root.update_idletasks()
                con = connect(values)
                try:
                    cur = con.cursor(); rank_col, birth_col = member_columns(cur)
                    rank_sql = "LTRIM(RTRIM(CAST(M.[%s] AS VARCHAR(80))))" % rank_col if rank_col else "N'-'"
                    # Thai cooperative databases vary in birth-date column names.  Show '-' when unavailable.
                    age_sql = "N'-'"
                    if birth_col:
                        birth_text = "CASE WHEN LEFT(CAST(M.[%s] AS VARCHAR(20)),4)>'2400' THEN CAST(CAST(LEFT(CAST(M.[%s] AS VARCHAR(20)),4) AS INT)-543 AS VARCHAR(4))+SUBSTRING(CAST(M.[%s] AS VARCHAR(20)),5,4) ELSE LEFT(CAST(M.[%s] AS VARCHAR(20)),8) END" % (birth_col, birth_col, birth_col, birth_col)
                        # SQL Server 2008 has no TRY_CONVERT.  ISDATE plus a safe fallback
                        # keeps invalid/missing birthdays from breaking the whole report.
                        date_sql = "CONVERT(DATETIME,CASE WHEN ISDATE(%s)=1 THEN %s ELSE '19000101' END,112)" % (birth_text, birth_text)
                        age_sql = "CASE WHEN ISDATE(%s)=0 THEN N'-' ELSE CAST(DATEDIFF(year,%s,CONVERT(DATETIME,?,112))-CASE WHEN DATEADD(year,DATEDIFF(year,%s,CONVERT(DATETIME,?,112)),%s)>CONVERT(DATETIME,?,112) THEN 1 ELSE 0 END AS VARCHAR(10)) END" % (birth_text, date_sql, date_sql, date_sql)
                    sql = """
WITH Movements AS (
 SELECT H.STMN_MEMB_NO,
  SUM(CASE WHEN ISNULL(H.STMN_IS_CANCEL,'')='1' THEN 0 WHEN LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10))))='0' THEN -ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(H.STMN_SHR_AMT,0),NULLIF(H.STMN_NET_AMT1,0),0))
      WHEN LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10)))) IN ('2','3','4','5') THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(H.STMN_SHR_AMT,0),0)) ELSE 0 END) balance_value
 FROM FLOMSTMN_H H LEFT JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID
 WHERE H.STMN_DATE<=? AND (D.STMN_PROM_TYPE IS NULL OR LTRIM(RTRIM(CAST(D.STMN_PROM_TYPE AS VARCHAR(10)))) IN ('','0','00') OR H.STMN_CODE='0')
 GROUP BY H.STMN_MEMB_NO
)
SELECT CAST(M.MAST_MEMB_NO AS VARCHAR(20)), ISNULL(CAST(M.MAST_YMD_IN AS VARCHAR(8)),''), %s,
 LTRIM(RTRIM(ISNULL(M.MAST_FNAME,'')))+' '+LTRIM(RTRIM(ISNULL(M.MAST_NAME,''))),
 CASE WHEN ISNULL(M.MAST_OUT_STS,'')='1' OR LEN(ISNULL(CAST(M.MAST_YMD_OUT AS VARCHAR(8)),''))=8 THEN N'ลาออก' ELSE N'ปกติ' END,
 %s, ISNULL(CAST(M.MAST_YMD_OUT AS VARCHAR(8)),''), CAST(ISNULL(MV.balance_value,ISNULL(M.MAST_PAID_SHR,0)*10.0)/10.0 AS DECIMAL(18,2))
FROM FLOMMAST M LEFT JOIN Movements MV ON CAST(M.MAST_MEMB_NO AS VARCHAR(20))=CAST(MV.STMN_MEMB_NO AS VARCHAR(20))
WHERE M.MAST_YMD_IN<=? OR ISNULL(M.MAST_PAID_SHR,0)>0 OR MV.STMN_MEMB_NO IS NOT NULL
ORDER BY M.MAST_MEMB_NO""" % (rank_sql, age_sql)
                    params = [selected] + ([selected, selected, selected] if birth_col else []) + [selected]
                    rows[:] = [tuple(row) for row in cur.execute(sql, params).fetchall()]
                finally: con.close()
                refresh(); status.set("เปิด SQL_MEM-04 สำเร็จ")
            except Exception as exc:
                status.set("เปิด SQL_MEM-04 ไม่สำเร็จ"); messagebox.showerror("SQL_MEM-04", str(exc), parent=report)

        def refresh(*_):
            term = keyword.get().casefold(); visible[:] = [row for row in rows if not term or term in " ".join(str(v or "") for v in row).casefold()]
            tree.delete(*tree.get_children())
            for row in visible:
                exited = str(row[4]) == "ลาออก"
                values = list(row); values[-1] = f"{float(values[-1] or 0):,.2f}"
                tree.insert("", "end", values=values, tags=("resigned",) if exited else ())
            summary.set("แสดง %d คน | ณ วันที่ %s | สีแดง = ลาออก" % (len(visible), as_of.get()))

        def show_statement(_event=None):
            selected_items = tree.selection()
            if not selected_items:
                messagebox.showinfo("SQL_MEM-04", "กรุณาเลือกสมาชิก 1 รายการก่อน", parent=report); return
            member_no = tree.item(selected_items[0], "values")[0]
            try:
                values = form_args(); validate_connection_values(values); con = connect(values)
                try:
                    stmt = con.cursor().execute("""
SELECT H.STMN_DATE, CASE WHEN H.STMN_CODE='0' THEN N'ถอนหุ้น' WHEN H.STMN_CODE='2' THEN N'เพิ่มหุ้น (หักรายเดือน)' WHEN H.STMN_CODE='3' THEN N'เพิ่มหุ้น (เงินสด)' WHEN H.STMN_CODE='4' THEN N'เพิ่มหุ้น (โอน/อื่น ๆ)' WHEN H.STMN_CODE='5' THEN N'หุ้นยกมา' ELSE N'อื่น ๆ' END,
 ISNULL(D.STMN_PERD,0), CASE WHEN H.STMN_CODE='0' THEN -ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(H.STMN_SHR_AMT,0),0)) ELSE ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(H.STMN_SHR_AMT,0),0)) END, H.STMN_DOC_NO, H.STMN_IS_CANCEL
FROM FLOMSTMN_H H LEFT JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID WHERE CAST(H.STMN_MEMB_NO AS VARCHAR(20))=? AND H.STMN_DATE BETWEEN ? AND ? ORDER BY H.STMN_DATE,H.STMN_ID""", (str(member_no), audit_period["start_ad"], as_of.get())).fetchall()
                finally: con.close()
            except Exception as exc: messagebox.showerror("SQL_MEM-04", str(exc), parent=report); return
            win = tk.Toplevel(report); win.title("Statement หุ้น | %s" % member_no); win.geometry("900x520")
            tk.Label(win, text="Statement หุ้นสมาชิก %s ตั้งแต่ %s ถึง %s" % (member_no, audit_period["start_ad"], as_of.get()), font=("Segoe UI", 14, "bold")).pack(anchor="w", padx=18, pady=16)
            grid = ttk.Treeview(win, columns=("date","type","period","amount","balance","doc","cancel"), show="headings")
            for key, title in zip(("date","type","period","amount","balance","doc","cancel"), ("วันที่","ประเภทรายการ","งวด","จำนวนเงิน","หุ้นคงเหลือ","เลขที่เอกสาร","ยกเลิก")):
                grid.heading(key, text=title); grid.column(key, width=140, anchor="center")
            running = 0.0
            for row in stmt:
                amount = float(row[3] or 0) if str(row[5] or "") != "1" else 0.0
                running += amount
                grid.insert("", "end", values=(row[0],row[1],row[2],f"{amount:,.2f}",f"{running / 10.0:,.2f}",row[4],row[5]))
            grid.pack(fill="both", expand=True, padx=18, pady=(0,18))

        tk.Button(controls, text="แสดงรายงาน", command=load_rows, bg="#1677b8", fg="white", relief="flat", padx=14, pady=6).pack(side="left", padx=8)
        tk.Button(controls, text="ดูรายละเอียดหุ้น", command=show_statement, bg="#16846b", fg="white", relief="flat", padx=14, pady=6).pack(side="right")
        keyword.trace_add("write", refresh); tree.bind("<Double-1>", show_statement); date_entry.bind("<Return>", lambda _event: load_rows())
        load_rows()

    def run_loan_module(module_name, tables):
        """Run one permitted LOAN module after the user has tested its connection."""
        values = form_args()
        try:
            validate_connection_values(values)
            if values.database.casefold() != "loan":
                raise ValueError("เมนูนี้ใช้กับฐานข้อมูล LOAN เท่านั้น (กรุณากรอก LOAN ในช่องฐานข้อมูล)")
            config = load_config("config.json")
            permitted = config["audit_scope"]["allowed_tables_whitelist"]
            selected_tables = [table for table in tables if table in permitted]
            if not selected_tables:
                raise ValueError("ยังไม่ได้กำหนดตารางที่อนุญาตสำหรับเมนู " + module_name)
            status.set("กำลังตรวจสอบ " + module_name + "...")
            root.update_idletasks()
            findings = audit_database(values, selected_tables,
                                      config["audit_scope"]["target_accounting_columns"], values.database)
            json_path, csv_path = write_report(findings, Path("reports"))
            status.set("ตรวจสอบ " + module_name + " เสร็จแล้ว")
            messagebox.showinfo("ตรวจสอบเสร็จแล้ว",
                                "ตรวจสอบ " + module_name + " เสร็จแล้ว\n\nรายงาน:\n%s\n%s" %
                                (json_path, csv_path))
        except Exception as exc:
            status.set("ตรวจสอบไม่สำเร็จ")
            messagebox.showerror("ตรวจสอบไม่สำเร็จ", str(exc))

    def open_loan_guarantee_report(host=None):
        """SQL_LOAN-01: active loan guarantees in the selected audit period."""
        try:
            values=form_args(); validate_connection_values(values); status.set("กำลังดึงรายงาน SQL_LOAN-01..."); root.update_idletasks()
            con=connect(values)
            try:
                rows=con.cursor().execute("""
SELECT ISNULL(LTRIM(RTRIM(CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20)))),'-'),CASE WHEN G.GUAR_GUAR_MEMBNO IS NULL THEN N'(ไม่มีผู้ค้ำประกัน)' ELSE CONCAT(LTRIM(RTRIM(MG.MAST_FNAME)),' ',LTRIM(RTRIM(MG.MAST_NAME))) END,
 CASE WHEN G.GUAR_GUAR_MEMBNO IS NULL THEN 0 ELSE COUNT(G.GUAR_GUAR_MEMBNO) OVER (PARTITION BY G.GUAR_GUAR_MEMBNO) END,
 CONCAT(CASE LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20)))) WHEN '1' THEN N'สม' WHEN '2' THEN N'ฉฉ' WHEN '3' THEN N'พศ' WHEN '4' THEN N'สท' WHEN '5' THEN N'สพ' WHEN '6' THEN N'สห' WHEN '7' THEN N'สอ' ELSE LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20)))) END,'-',RIGHT('00000'+LTRIM(RTRIM(CAST(P.PROM_NO AS VARCHAR(10)))),5),'-',CASE WHEN TRY_CAST(P.PROM_YY AS INT)<2500 THEN CAST(TRY_CAST(P.PROM_YY AS INT)+543 AS VARCHAR(4)) ELSE LTRIM(RTRIM(CAST(P.PROM_YY AS VARCHAR(4)))) END),
 CASE LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20)))) WHEN '1' THEN N'1 - เงินกู้สามัญ' WHEN '2' THEN N'2 - เงินกู้ฉุกเฉิน' WHEN '3' THEN N'3 - เงินกู้พิเศษ' ELSE N'ประเภท '+LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20)))) END,ISNULL(LTRIM(RTRIM(RC.RATE_DESC)),N'-'),
 P.PROM_LOAN_YMD,G.GUAR_MEMB_NO,CONCAT(LTRIM(RTRIM(MB.MAST_FNAME)),' ',LTRIM(RTRIM(MB.MAST_NAME))),ISNULL(P.PROM_LOAN_AMT,0),ISNULL(P.PROM_PAID_AMT,0),ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0),ISNULL(G.GUAR_GUAR_AMT,0)
FROM FLOMPROM P LEFT JOIN FLOMGUAR G ON LTRIM(RTRIM(ISNULL(CAST(G.GUAR_PROM_TYPE AS VARCHAR(20)),'')))=LTRIM(RTRIM(ISNULL(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20)),''))) AND LTRIM(RTRIM(ISNULL(CAST(G.GUAR_PROM_YY AS VARCHAR(10)),'')))=LTRIM(RTRIM(ISNULL(CAST(P.PROM_YY AS VARCHAR(10)),''))) AND RIGHT('0000000000'+LTRIM(RTRIM(ISNULL(CAST(G.GUAR_PROM_NO AS VARCHAR(20)),''))),10)=RIGHT('0000000000'+LTRIM(RTRIM(ISNULL(CAST(P.PROM_NO AS VARCHAR(20)),''))),10) AND LTRIM(RTRIM(ISNULL(CAST(G.GUAR_PROM_BRH AS VARCHAR(20)),'')))=LTRIM(RTRIM(ISNULL(CAST(P.PROM_LOAN_BRH AS VARCHAR(20)),'')))
LEFT JOIN FLOPRATE_CODE RC ON LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20))))=LTRIM(RTRIM(CAST(RC.RATE_CODE AS VARCHAR(20))))
LEFT JOIN FLOMMAST MG ON G.GUAR_GUAR_MEMBNO=MG.MAST_MEMB_NO LEFT JOIN FLOMMAST MB ON G.GUAR_MEMB_NO=MB.MAST_MEMB_NO
WHERE P.PROM_LOAN_YMD BETWEEN ? AND ? AND ISNULL(P.PROM_IS_CANCEL,'')<>'1' AND ISNULL(P.PROM_LOAN_AMT,0)>ISNULL(P.PROM_PAID_AMT,0)
ORDER BY COUNT(*) OVER (PARTITION BY G.GUAR_GUAR_MEMBNO) DESC,G.GUAR_GUAR_MEMBNO,P.PROM_LOAN_YMD""",(audit_period["start_ad"],audit_period["end_ad"])).fetchall()
            finally: con.close()
        except Exception as exc: status.set("เปิด SQL_LOAN-01 ไม่สำเร็จ"); messagebox.showerror("SQL_LOAN-01",str(exc)); return
        if host is None:
            report=tk.Toplevel(root); report.title("SQL_LOAN-01 | ตรวจสอบการค้ำประกันเงินกู้"); report.state("zoomed"); report.configure(bg="#f3f7fb"); box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report=root; box=host
        header=tk.Frame(box,bg="#12355b",padx=24,pady=18); header.pack(fill="x")
        tk.Label(header,text="SQL_LOAN-01  |  ตรวจสอบการค้ำประกันเงินกู้",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w")
        tk.Label(header,text="แสดงสัญญาเงินกู้คงเหลือและวงเงินค้ำประกันตามงวดตรวจสอบ",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        bar=tk.Frame(box,bg="#f3f7fb"); bar.pack(fill="x",pady=14); tk.Label(bar,text="ค้นหาผู้ค้ำ / ผู้กู้ / เลขที่สัญญา",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left",padx=(0,8)); search=tk.StringVar(); ttk.Entry(bar,textvariable=search,width=32,font=("Segoe UI",12)).pack(side="left")
        loan_type=tk.StringVar(value="ทั้งหมด"); ttk.Combobox(bar,textvariable=loan_type,state="readonly",width=28,values=["ทั้งหมด"]+sorted({str(row[4]) for row in rows})).pack(side="left",padx=10)
        headings=("รหัสผู้ค้ำ","ชื่อ-สกุลผู้ค้ำ","จำนวนสัญญาที่ค้ำ","เลขที่สัญญา","ประเภทสัญญา","ชื่อโครงการ/ประเภทเงินกู้","วันที่ทำสัญญา","รหัสผู้กู้","ชื่อ-สกุลผู้กู้","วงเงินกู้","ชำระเงินต้นแล้ว","เงินต้นคงเหลือ","วงเงินค้ำประกัน")
        wrap=tk.Frame(box,bg="white",highlightbackground="#d9e3ee",highlightthickness=1); wrap.pack(fill="both",expand=True); tree=ttk.Treeview(wrap,columns=tuple(range(13)),show="headings")
        for i,title in enumerate(headings): tree.heading(i,text=title); tree.column(i,width=155,anchor="center")
        y=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview); x=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview); tree.configure(yscrollcommand=y.set,xscrollcommand=x.set); tree.grid(row=0,column=0,sticky="nsew"); y.grid(row=0,column=1,sticky="ns"); x.grid(row=1,column=0,sticky="ew"); wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        visible=[]; summary=tk.StringVar(); tk.Label(box,textvariable=summary,bg="#f3f7fb",fg="#1677b8",font=("Segoe UI",11,"bold")).pack(anchor="e",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold(); selected=loan_type.get(); visible[:]=[r for r in rows if (selected=="ทั้งหมด" or str(r[4])==selected) and (not term or term in " ".join(str(v or "") for v in r).casefold())]; tree.delete(*tree.get_children())
            for r in visible: tree.insert("","end",values=tuple(f"{float(v):,.2f}" if i in (9,10,11,12) else v for i,v in enumerate(r)))
            summary.set("พบ %d สัญญา | เงินต้นคงเหลือรวม %s บาท"%(len(visible),f"{sum(float(r[11] or 0) for r in visible):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_LOAN-01_การค้ำประกันเงินกู้.xlsx")
            if not path:return
            try:
                book=Workbook(); sheet=book.active; sheet.title="SQL_LOAN-01"; sheet.append(["SQL_LOAN-01 ตรวจสอบการค้ำประกันเงินกู้"]); sheet.append(["งวดตรวจสอบ: "+audit_period.get("display","")]); sheet.append(list(headings))
                for r in visible: sheet.append(list(r))
                sheet.freeze_panes="A4"; sheet.auto_filter.ref="A3:M%d"%sheet.max_row; book.save(path); messagebox.showinfo("ส่งออก Excel","บันทึกไฟล์แล้ว\n"+path,parent=report)
            except Exception as exc: messagebox.showerror("ส่งออก Excel ไม่สำเร็จ",str(exc),parent=report)
        def show_guarantee_details(event):
            item = tree.identify_row(event.y)
            column = tree.identify_column(event.x)
            # The third column is the guarantee-count column.  A row click is
            # also accepted so the detail remains accessible on touch devices.
            if not item or column not in ("#3", ""):
                return
            guarantor_id = str(tree.item(item, "values")[0])
            contracts = [row for row in rows if str(row[0]) == guarantor_id]
            detail = tk.Toplevel(report); detail.title("รายละเอียดสัญญาที่ค้ำประกัน"); detail.configure(bg="#f3f7fb"); detail.geometry("920x500")
            body = tk.Frame(detail, bg="#f3f7fb", padx=22, pady=20); body.pack(fill="both", expand=True)
            head = tk.Frame(body, bg="#12355b", padx=18, pady=14); head.pack(fill="x")
            tk.Label(head, text="รายละเอียดสัญญาที่ค้ำประกัน", bg="#12355b", fg="white", font=("Segoe UI", 17, "bold")).pack(anchor="w")
            tk.Label(head, text="ผู้ค้ำ: %s  |  %s" % (guarantor_id, contracts[0][1] if contracts else ""), bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(4, 0))
            columns = ("contract", "borrower", "loan", "balance", "guarantee")
            grid_wrap = tk.Frame(body, bg="white", highlightbackground="#d9e3ee", highlightthickness=1); grid_wrap.pack(fill="both", expand=True, pady=(14, 0))
            grid = ttk.Treeview(grid_wrap, columns=columns, show="headings")
            for key, title, width in zip(columns, ("เลขที่สัญญา", "ชื่อผู้กู้", "วงเงินกู้", "เงินต้นคงเหลือ", "วงเงินค้ำประกัน"), (170, 240, 150, 150, 170)):
                grid.heading(key, text=title); grid.column(key, width=width, anchor="center")
            scroll = ttk.Scrollbar(grid_wrap, orient="vertical", command=grid.yview); grid.configure(yscrollcommand=scroll.set)
            grid.grid(row=0, column=0, sticky="nsew"); scroll.grid(row=0, column=1, sticky="ns"); grid_wrap.grid_rowconfigure(0, weight=1); grid_wrap.grid_columnconfigure(0, weight=1)
            for row in contracts:
                grid.insert("", "end", values=(row[3], row[8], f"{float(row[9] or 0):,.2f}", f"{float(row[11] or 0):,.2f}", f"{float(row[12] or 0):,.2f}"))
            total = sum(float(row[12] or 0) for row in contracts)
            tk.Label(body, text="รวม %d สัญญา  |  วงเงินค้ำประกันรวม %s บาท" % (len(contracts), f"{total:,.2f}"), bg="#f3f7fb", fg="#1677b8", font=("Segoe UI", 11, "bold")).pack(anchor="e", pady=(10, 0))
        tree.bind("<Button-1>", show_guarantee_details)
        actions=tk.Frame(box,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0)); tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",padx=16,pady=8).pack(side="right")
        search.trace_add("write",refresh); loan_type.trace_add("write",refresh); refresh(); status.set("เปิด SQL_LOAN-01 สำเร็จ")

    def open_loan_movement_report(host=None):
        """SQL_LOAN-02: loan opening, additions, repayments and balances."""
        try:
            values=form_args(); validate_connection_values(values); status.set("กำลังดึงรายงาน SQL_LOAN-02..."); root.update_idletasks(); con=connect(values)
            try:
                rows=con.cursor().execute("""
WITH PayInPeriod AS (
 SELECT D.PAY_PROM_BRH,D.PAY_PROM_TYPE,D.PAY_PROM_YY,D.PAY_PROM_NO,SUM(ISNULL(D.PAY_RECV_AMT1,0)) paid_period
 FROM FLOMPAY_D D INNER JOIN FLOMPAY_H H ON D.PAY_ID=H.PAY_ID WHERE H.PAY_DATE BETWEEN ? AND ? GROUP BY D.PAY_PROM_BRH,D.PAY_PROM_TYPE,D.PAY_PROM_YY,D.PAY_PROM_NO
)
SELECT P.PROM_MEMB_NO,CONCAT(LTRIM(RTRIM(M.MAST_FNAME)),' ',LTRIM(RTRIM(M.MAST_NAME))),COALESCE(RC.RATE_DESC,LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20)))),LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20))))),
 CONCAT(COALESCE(LTRIM(RTRIM(RC.RATE_CODE)),LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20)))),LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20))))),'-',RIGHT('00000'+LTRIM(RTRIM(CAST(P.PROM_NO AS VARCHAR(10)))),5),'-',CASE WHEN TRY_CAST(P.PROM_YY AS INT)<2500 THEN CAST(TRY_CAST(P.PROM_YY AS INT)+543 AS VARCHAR(4)) ELSE LTRIM(RTRIM(CAST(P.PROM_YY AS VARCHAR(4)))) END),
 CASE WHEN P.PROM_LOAN_YMD>=? THEN 0 ELSE ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0)+ISNULL(PAY.paid_period,0) END,
 CASE WHEN P.PROM_LOAN_YMD BETWEEN ? AND ? THEN ISNULL(P.PROM_LOAN_AMT,0) ELSE 0 END,ISNULL(PAY.paid_period,0),ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0)
FROM FLOMPROM P LEFT JOIN FLOPRATE_CODE RC ON LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20))))=LTRIM(RTRIM(CAST(RC.RATE_CODE AS VARCHAR(20)))) LEFT JOIN FLOMMAST M ON P.PROM_MEMB_NO=M.MAST_MEMB_NO
LEFT JOIN PayInPeriod PAY ON COALESCE(TRY_CAST(P.PROM_LOAN_BRH AS INT),-1)=COALESCE(TRY_CAST(PAY.PAY_PROM_BRH AS INT),-2) AND COALESCE(TRY_CAST(P.PROM_LOAN_TYPE AS INT),-1)=COALESCE(TRY_CAST(PAY.PAY_PROM_TYPE AS INT),-2) AND LTRIM(RTRIM(CAST(P.PROM_YY AS VARCHAR(10))))=LTRIM(RTRIM(CAST(PAY.PAY_PROM_YY AS VARCHAR(10)))) AND TRY_CAST(P.PROM_NO AS INT)=TRY_CAST(PAY.PAY_PROM_NO AS INT)
WHERE ISNULL(P.PROM_IS_CANCEL,'')<>'1' AND ((ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0))>0 OR P.PROM_LOAN_YMD BETWEEN ? AND ? OR ISNULL(PAY.paid_period,0)>0) ORDER BY P.PROM_MEMB_NO,P.PROM_NO
""",(audit_period["start_ad"],audit_period["end_ad"],audit_period["start_ad"],audit_period["start_ad"],audit_period["end_ad"],audit_period["start_ad"],audit_period["end_ad"])).fetchall()
            finally: con.close()
        except Exception as exc: status.set("เปิด SQL_LOAN-02 ไม่สำเร็จ"); messagebox.showerror("SQL_LOAN-02",str(exc)); return
        if host is None:
            report=tk.Toplevel(root); report.title("SQL_LOAN-02 | รายการเคลื่อนไหวเงินให้กู้"); report.state("zoomed"); report.configure(bg="#f3f7fb"); box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report=root; box=host
        header=tk.Frame(box,bg="#12355b",padx=24,pady=18); header.pack(fill="x"); tk.Label(header,text="SQL_LOAN-02  |  รายการเคลื่อนไหวเงินให้กู้",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w"); tk.Label(header,text="สรุปเงินกู้ยกมา เพิ่ม ลด และคงเหลือ ตามช่วงงวดตรวจสอบ",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        bar=tk.Frame(box,bg="#f3f7fb"); bar.pack(fill="x",pady=14); tk.Label(bar,text="ค้นหาสมาชิก / เลขที่สัญญา",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left",padx=(0,8)); search=tk.StringVar(); ttk.Entry(bar,textvariable=search,width=34,font=("Segoe UI",12)).pack(side="left"); loan_type=tk.StringVar(value="ทั้งหมด"); ttk.Combobox(bar,textvariable=loan_type,state="readonly",width=32,values=["ทั้งหมด"]+sorted({str(r[2]) for r in rows})).pack(side="left",padx=10)
        headings=("รหัสสมาชิก","ชื่อ-สกุลสมาชิก","ประเภทสัญญา","เลขที่สัญญา","เงินกู้ยกมา","เงินกู้เพิ่ม","เงินกู้ลด/ชำระ","เงินกู้คงเหลือ")
        wrap=tk.Frame(box,bg="white",highlightbackground="#d9e3ee",highlightthickness=1); wrap.pack(fill="both",expand=True); tree=ttk.Treeview(wrap,columns=tuple(range(8)),show="headings")
        for i,title in enumerate(headings): tree.heading(i,text=title); tree.column(i,width=175,anchor="center")
        y=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview); x=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview); tree.configure(yscrollcommand=y.set,xscrollcommand=x.set); tree.grid(row=0,column=0,sticky="nsew"); y.grid(row=0,column=1,sticky="ns"); x.grid(row=1,column=0,sticky="ew"); wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        visible=[]; summary=tk.StringVar(); tk.Label(box,textvariable=summary,bg="#f3f7fb",fg="#1677b8",font=("Segoe UI",11,"bold")).pack(anchor="e",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold(); selected=loan_type.get(); visible[:]=[r for r in rows if (selected=="ทั้งหมด" or str(r[2])==selected) and (not term or term in " ".join(str(v or "") for v in r).casefold())]; tree.delete(*tree.get_children())
            for r in visible: tree.insert("","end",values=tuple(f"{float(v):,.2f}" if i>=4 else v for i,v in enumerate(r)))
            totals=[sum(float(r[i] or 0) for r in visible) for i in range(4,8)]; summary.set("%d สัญญา | ยกมา %s | เพิ่ม %s | ลด/ชำระ %s | คงเหลือ %s บาท"%(len(visible),*(f"{v:,.2f}" for v in totals)))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_LOAN-02_รายการเคลื่อนไหวเงินให้กู้.xlsx")
            if not path:return
            try:
                book=Workbook(); sheet=book.active; sheet.title="SQL_LOAN-02"
                sheet.append(["SQL_LOAN-02 รายการเคลื่อนไหวเงินให้กู้"]); sheet.append(["งวดตรวจสอบ: "+audit_period.get("display","")]); sheet.append(list(headings))
                for row in visible: sheet.append(list(row))
                sheet.freeze_panes="A4"; sheet.auto_filter.ref="A3:H%d"%sheet.max_row; book.save(path)
                messagebox.showinfo("ส่งออก Excel","บันทึกไฟล์แล้ว\n"+path,parent=report)
            except Exception as exc: messagebox.showerror("ส่งออก Excel ไม่สำเร็จ",str(exc),parent=report)
        def show_loan_card(_event=None):
            selected = tree.selection()
            if not selected:
                messagebox.showwarning("แผ่นการ์ดสัญญา", "กรุณาเลือกรายการสัญญาก่อน", parent=report); return
            values = tree.item(selected[0], "values")
            contract_parts = str(values[3]).split("-")
            contract_no = contract_parts[-2] if len(contract_parts) >= 2 else ""
            contract_info = ("", "", "", "", "")
            guarantors = []
            try:
                con = connect(form_args())
                try:
                    contract_info = con.cursor().execute("SELECT TOP 1 PROM_LOAN_YMD,PROM_RECV_YMD,PROM_AMT_YMD,PROM_REQ_STS,PROM_LOAN_TYPE,ISNULL(PROM_LOAN_PERD,0),ISNULL(PROM_PAID_PERD,0) FROM FLOMPROM WHERE CAST(PROM_MEMB_NO AS VARCHAR(20))=? AND RIGHT('00000'+LTRIM(RTRIM(CAST(PROM_NO AS VARCHAR(10)))),5)=?", (str(values[0]), contract_no)).fetchone() or contract_info
                    guarantors = con.cursor().execute("SELECT G.GUAR_GUAR_MEMBNO,CONCAT(LTRIM(RTRIM(M.MAST_FNAME)),' ',LTRIM(RTRIM(M.MAST_NAME))),ISNULL(G.GUAR_GUAR_AMT,0) FROM FLOMGUAR G LEFT JOIN FLOMMAST M ON G.GUAR_GUAR_MEMBNO=M.MAST_MEMB_NO WHERE RIGHT('00000'+LTRIM(RTRIM(CAST(G.GUAR_PROM_NO AS VARCHAR(10)))),5)=?", (contract_no,)).fetchall()
                finally: con.close()
            except Exception:
                pass
            def thai_short_date(value):
                text = str(value or "").strip()
                if len(text) == 8 and text.isdigit():
                    months = ("", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
                    month = int(text[4:6])
                    if 1 <= month <= 12:
                        return "%s %s %02d" % (text[6:8], months[month], (int(text[:4]) + 543) % 100)
                return text or "-"
            card = tk.Toplevel(report); card.title("แผ่นการ์ดสัญญา | " + str(values[3])); card.state("zoomed"); card.configure(bg="#f3f7fb")
            body = tk.Frame(card, bg="#f3f7fb", padx=28, pady=24); body.pack(fill="both", expand=True)
            head = tk.Frame(body, bg="#12355b", padx=20, pady=16); head.pack(fill="x")
            tk.Label(head, text="แผ่นการ์ดสัญญาเงินกู้", bg="#12355b", fg="white", font=("Segoe UI", 19, "bold")).pack(anchor="w")
            tk.Label(head, text="เลขที่สัญญา: %s" % values[3], bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(4,0))
            due_periods = int(contract_info[5] or 0) if len(contract_info) > 5 else 0
            paid_periods = int(contract_info[6] or 0) if len(contract_info) > 6 else 0
            details = (("รหัสสมาชิก", values[0]), ("ชื่อ-สกุล", values[1]), ("ประเภทสัญญา", values[2]), ("วันที่ทำสัญญา", thai_short_date(contract_info[0])), ("วันที่รับเงิน", thai_short_date(contract_info[1])), ("วันที่ปรับยอด", thai_short_date(contract_info[2])), ("สถานะอนุมัติ", contract_info[3] or "-"), ("จำนวนงวดที่ต้องชำระ", due_periods), ("ชำระแล้ว", paid_periods), ("จำนวนงวดคงเหลือ", max(0, due_periods - paid_periods)), ("หลักทรัพย์ค้ำประกัน", "ไม่พบตารางหลักทรัพย์ค้ำประกัน"), ("ผู้ค้ำ", ", ".join("%s %s" % (g[0], g[1]) for g in guarantors) or "ไม่มีผู้ค้ำ"), ("เงินกู้ยกมา", values[4]), ("เงินกู้เพิ่ม", values[5]), ("ชำระ/ลดเงินกู้", values[6]), ("เงินกู้คงเหลือ", values[7]))
            grid = tk.Frame(body, bg="white", highlightbackground="#d9e3ee", highlightthickness=1, padx=22, pady=16); grid.pack(fill="x", pady=16)
            for index, (label, value) in enumerate(details):
                tk.Label(grid, text=label, bg="white", fg="#36536e", font=("Segoe UI", 11, "bold"), anchor="w").grid(row=index, column=0, sticky="w", padx=(0,36), pady=6)
                tk.Label(grid, text=value, bg="white", fg="#163e66", font=("Segoe UI", 11), anchor="e").grid(row=index, column=1, sticky="e", pady=6)
            grid.grid_columnconfigure(1, weight=1)
            history_bar = tk.Frame(body, bg="#f3f7fb"); history_bar.pack(fill="x", pady=(2, 8))
            tk.Label(history_bar, text="ประวัติการเคลื่อนไหวสัญญา", bg="#f3f7fb", fg="#163e66", font=("Segoe UI", 13, "bold")).pack(side="left")
            start_date = tk.StringVar(value=audit_period["start_ad"]); end_date = tk.StringVar(value=audit_period["end_ad"])
            ttk.Entry(history_bar, textvariable=start_date, width=12).pack(side="right", padx=4); ttk.Entry(history_bar, textvariable=end_date, width=12).pack(side="right", padx=4)
            tk.Label(history_bar, text="ถึง", bg="#f3f7fb").pack(side="right")
            tk.Label(history_bar, text="ช่วงวันที่", bg="#f3f7fb").pack(side="right", padx=(0, 4))
            history_wrap = tk.Frame(body, bg="white", highlightbackground="#d9e3ee", highlightthickness=1); history_wrap.pack(fill="both", expand=True)
            history_columns = ("date", "item", "period", "loan_add", "loan_paid", "balance", "interest", "document", "cancel")
            history_tree = ttk.Treeview(history_wrap, columns=history_columns, show="headings")
            for key, title in zip(history_columns, ("วันที่", "รายการ", "งวด", "รับเงินกู้", "ชำระเงินกู้", "คงเหลือ", "ชำระดอกเบี้ย", "เลขที่เอกสาร", "สถานะ")):
                history_tree.heading(key, text=title); history_tree.column(key, width=145, anchor="center")
            history_scroll = ttk.Scrollbar(history_wrap, orient="vertical", command=history_tree.yview); history_tree.configure(yscrollcommand=history_scroll.set); history_tree.grid(row=0,column=0,sticky="nsew"); history_scroll.grid(row=0,column=1,sticky="ns"); history_wrap.grid_rowconfigure(0,weight=1); history_wrap.grid_columnconfigure(0,weight=1)
            history_rows = []
            def load_history():
                try:
                    con = connect(form_args())
                    try:
                        history_rows[:] = con.cursor().execute("SELECT H.STMN_DATE,H.STMN_CODE,ISNULL(D.STMN_PERD,0),CASE WHEN H.STMN_CODE IN ('1','5') THEN ABS(COALESCE(NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_PROM_RECV_AMT,0),0)) ELSE 0 END,CASE WHEN H.STMN_CODE IN ('2','3','4') THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),0)) ELSE 0 END,CASE WHEN H.STMN_CODE IN ('2','3','4') THEN ABS(ISNULL(D.STMN_PROM_RECV_INT,0)) ELSE 0 END,H.STMN_DOC_NO,CASE WHEN ISNULL(H.STMN_IS_CANCEL,'')='1' THEN N'ยกเลิก' ELSE N'ปกติ' END FROM FLOMSTMN_H H INNER JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID WHERE CAST(H.STMN_MEMB_NO AS VARCHAR(20))=? AND RIGHT('00000'+LTRIM(RTRIM(CAST(D.STMN_PROM_NO AS VARCHAR(10)))),5)=? AND CAST(D.STMN_PROM_TYPE AS VARCHAR(10))=? AND H.STMN_DATE<=? ORDER BY H.STMN_DATE,H.STMN_ID,D.STMN_ITEM", (str(values[0]), contract_no, str(contract_info[4]), end_date.get().strip())).fetchall()
                    finally: con.close()
                    history_tree.delete(*history_tree.get_children())
                    balance = 0.0
                    labels = {"1": "รับเงินกู้", "5": "หนี้ยกมา", "2": "ชำระเงินกู้", "3": "ชำระเงินกู้", "4": "ชำระเงินกู้"}
                    for row in history_rows:
                        loan_add, loan_paid, interest = float(row[3] or 0), float(row[4] or 0), float(row[5] or 0)
                        if str(row[7]) != "ยกเลิก":
                            balance += loan_add - loan_paid
                        if str(row[0]) < start_date.get().strip():
                            continue
                        history_tree.insert("", "end", values=(thai_short_date(row[0]), labels.get(str(row[1]), "รายการอื่น"), row[2], f"{loan_add:,.2f}" if loan_add else "", f"{loan_paid:,.2f}" if loan_paid else "", f"{balance:,.2f}", f"{interest:,.2f}" if interest else "", row[6], row[7]))
                except Exception as exc: messagebox.showerror("ประวัติการเคลื่อนไหว", str(exc), parent=card)
            def print_card():
                try:
                    import atexit, os, tempfile
                    from reportlab.lib.pagesizes import A4, landscape
                    from reportlab.lib import colors
                    from reportlab.pdfbase import pdfmetrics
                    from reportlab.pdfbase.ttfonts import TTFont
                    from reportlab.pdfgen import canvas
                    path = os.path.join(tempfile.gettempdir(), "loan_card_%s.pdf" % contract_no)
                    pdfmetrics.registerFont(TTFont("THSarabun", r"C:\Windows\Fonts\THSarabun.ttf"))
                    pdfmetrics.registerFont(TTFont("THSarabunBold", r"C:\Windows\Fonts\THSarabun Bold.ttf"))
                    pdf = canvas.Canvas(path, pagesize=landscape(A4)); page_w, page_h = landscape(A4)
                    pdf.setFillColor(colors.HexColor("#12355b")); pdf.rect(35, page_h-115, page_w-70, 78, fill=1, stroke=0)
                    pdf.setFillColor(colors.white); pdf.setFont("THSarabunBold", 24); pdf.drawCentredString(page_w/2, page_h-72, "รายงานแผ่นการ์ดสัญญาเงินกู้")
                    pdf.setFont("THSarabun", 16); pdf.drawCentredString(page_w/2, page_h-96, "เลขที่สัญญา " + str(values[3]))
                    y = page_h - 145; pdf.setFillColor(colors.HexColor("#163e66")); pdf.setFont("THSarabunBold", 17); pdf.drawString(45, y, "ข้อมูลสัญญา"); y -= 10
                    for index, (label, value) in enumerate(details):
                        if index % 2 == 0: pdf.setFillColor(colors.HexColor("#f1f5f9")); pdf.rect(42, y-18, page_w-84, 22, fill=1, stroke=0)
                        pdf.setFillColor(colors.HexColor("#36536e")); pdf.setFont("THSarabunBold", 14); pdf.drawString(50, y-12, str(label))
                        pdf.setFillColor(colors.black); pdf.setFont("THSarabun", 14); pdf.drawRightString(page_w-52, y-12, str(value)[:85]); y -= 23
                        if y < 110:
                            pdf.showPage(); pdf.setFont("THSarabun", 14); y = page_h - 55
                    y -= 8; pdf.setFillColor(colors.HexColor("#163e66")); pdf.setFont("THSarabunBold", 17); pdf.drawString(45, y, "ประวัติการเคลื่อนไหว"); y -= 20
                    headers = ("วันที่", "รายการ", "งวด", "รับเงินกู้", "ชำระเงินกู้", "คงเหลือ")
                    x_positions = (48, 105, 220, 270, 360, 465)
                    pdf.setFillColor(colors.HexColor("#12355b")); pdf.rect(42, y-16, page_w-84, 20, fill=1, stroke=0); pdf.setFillColor(colors.white); pdf.setFont("THSarabunBold", 13)
                    for x_pos, title in zip(x_positions, headers): pdf.drawString(x_pos, y-11, title)
                    y -= 21; pdf.setFont("THSarabun", 12)
                    for item in history_tree.get_children():
                        if y < 105:
                            pdf.showPage(); y = page_h - 55
                            pdf.setFillColor(colors.HexColor("#12355b")); pdf.rect(42, y-16, page_w-84, 20, fill=1, stroke=0); pdf.setFillColor(colors.white); pdf.setFont("THSarabunBold", 13)
                            for x_pos, title in zip(x_positions, headers): pdf.drawString(x_pos, y-11, title)
                            y -= 21; pdf.setFont("THSarabun", 12)
                        row = history_tree.item(item, "values")
                        pdf.setFillColor(colors.black)
                        for x_pos, value in zip(x_positions, (row[0], row[1], row[2], row[3], row[4], row[5])): pdf.drawString(x_pos, y-10, str(value))
                        pdf.setStrokeColor(colors.HexColor("#d9e3ee")); pdf.line(42, y-14, page_w-42, y-14); y -= 18
                    pdf.setStrokeColor(colors.HexColor("#36536e")); pdf.line(70, 80, 230, 80); pdf.line(page_w-230, 80, page_w-70, 80)
                    pdf.setFont("THSarabun", 14); pdf.drawCentredString(150, 62, "ผู้จัดทำ"); pdf.drawCentredString(page_w-150, 62, "ผู้ตรวจสอบ")
                    pdf.save()
                    def remove_temp_pdf(file_path=path):
                        try:
                            if os.path.exists(file_path): os.remove(file_path)
                        except OSError:
                            pass
                    atexit.register(remove_temp_pdf)
                    os.startfile(path)
                except Exception as exc: messagebox.showerror("พิมพ์", "ไม่สามารถส่งงานพิมพ์ได้: " + str(exc), parent=card)
            tk.Button(history_bar, text="เปิด PDF / พิมพ์", command=print_card, bg="#16846b", fg="white", relief="flat", padx=14, pady=5).pack(side="right", padx=6)
            tk.Button(history_bar, text="แสดง", command=load_history, bg="#e5edf5", fg="#36536e", relief="flat", padx=12, pady=5).pack(side="right", padx=6)
            load_history()
        actions=tk.Frame(box,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0))
        tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",cursor="hand2",font=("Leelawadee UI",10,"bold"),padx=16,pady=8).pack(side="right")
        tk.Button(actions,text="ดูแผ่นการ์ดสัญญา",command=show_loan_card,bg="#1677b8",fg="white",relief="flat",cursor="hand2",font=("Leelawadee UI",10,"bold"),padx=16,pady=8).pack(side="right",padx=6)
        tree.bind("<Double-1>", show_loan_card)
        search.trace_add("write",refresh); loan_type.trace_add("write",refresh); refresh(); status.set("เปิด SQL_LOAN-02 สำเร็จ")

    def open_loan_default_report(host=None):
        """SQL_LOAN-03: active loans with delinquency signals."""
        try:
            values=form_args(); validate_connection_values(values); con=connect(values)
            try:
                rows=con.cursor().execute("""
SELECT P.PROM_MEMB_NO,CONCAT(LTRIM(RTRIM(M.MAST_NAME)),' ',LTRIM(RTRIM(M.MAST_FNAME))),COALESCE(RC.RATE_DESC,LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20))))),
CONCAT(COALESCE(LTRIM(RTRIM(RC.RATE_CODE)),LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20)))),LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20))))),'-',RIGHT('00000'+LTRIM(RTRIM(CAST(P.PROM_NO AS VARCHAR(10)))),5),'-',CASE WHEN TRY_CAST(P.PROM_YY AS INT)<2500 THEN CAST(TRY_CAST(P.PROM_YY AS INT)+543 AS VARCHAR(4)) ELSE LTRIM(RTRIM(CAST(P.PROM_YY AS VARCHAR(4)))) END),
ISNULL(P.PROM_NPL_CODE,'-'),ISNULL(P.PROM_DEBT_STS,'-'),P.PROM_DUE_DATE,P.PROM_DEBT_DUE_DATE,P.PROM_LAST_YMD,CASE WHEN TRY_CAST(P.PROM_LAST_YMD AS DATE) IS NOT NULL THEN DATEDIFF(DAY,TRY_CAST(P.PROM_LAST_YMD AS DATE),?) ELSE NULL END,ISNULL(P.PROM_LOAN_PERD,0),ISNULL(P.PROM_PAID_PERD,0),ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0),ISNULL(P.PROM_NPAY_INT,0),ISNULL(P.PROM_ACCU_INT,0)
FROM FLOMPROM P LEFT JOIN FLOPRATE_CODE RC ON LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20))))=LTRIM(RTRIM(CAST(RC.RATE_CODE AS VARCHAR(20)))) LEFT JOIN FLOMMAST M ON P.PROM_MEMB_NO=M.MAST_MEMB_NO
WHERE ISNULL(P.PROM_IS_CANCEL,'')<>'1' AND ISNULL(P.PROM_LOAN_AMT,0)>ISNULL(P.PROM_PAID_AMT,0) AND (ISNULL(P.PROM_NPL_CODE,'') NOT IN ('','0','1') OR ISNULL(P.PROM_DEBT_STS,'') NOT IN ('','0') OR ISNULL(P.PROM_NPAY_INT,0)>0 OR (P.PROM_LAST_YMD<>'' AND P.PROM_LAST_YMD<?)) ORDER BY P.PROM_LAST_YMD,ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0) DESC""",(audit_period["end_ad"],audit_period["end_ad"])).fetchall()
            finally: con.close()
        except Exception as exc: messagebox.showerror("SQL_LOAN-03",str(exc)); return
        if host is None:
            report=tk.Toplevel(root); report.title("SQL_LOAN-03 | รายการผิดนัดชำระเงินให้กู้"); report.state("zoomed"); report.configure(bg="#f3f7fb"); box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report=root; box=host
        header=tk.Frame(box,bg="#12355b",padx=24,pady=18); header.pack(fill="x"); tk.Label(header,text="SQL_LOAN-03  |  รายการผิดนัดชำระเงินให้กู้",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w"); tk.Label(header,text="ตรวจสอบสถานะผิดนัด ค่างวด และยอดค้างชำระ",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        bar=tk.Frame(box,bg="#f3f7fb"); bar.pack(fill="x",pady=14); search=tk.StringVar(); ttk.Entry(bar,textvariable=search,width=34,font=("Segoe UI",12)).pack(side="left"); loan_type=tk.StringVar(value="ทั้งหมด"); ttk.Combobox(bar,textvariable=loan_type,state="readonly",width=32,values=["ทั้งหมด"]+sorted({str(r[2]) for r in rows})).pack(side="left",padx=10)
        headings=("รหัสสมาชิก","ชื่อ-สกุล","ประเภทสัญญา","เลขที่สัญญา","ชั้นลูกหนี้","สถานะหนี้","ครบกำหนด","ผิดนัด","ชำระล่าสุด","วันจากชำระล่าสุด","งวดทั้งหมด","ชำระแล้ว","เงินต้นคงเหลือ","ดอกเบี้ยค้างชำระ","ดอกเบี้ยค้างรับ")
        wrap=tk.Frame(box,bg="white",highlightbackground="#d9e3ee",highlightthickness=1); wrap.pack(fill="both",expand=True); tree=ttk.Treeview(wrap,columns=tuple(range(15)),show="headings")
        for i,h in enumerate(headings): tree.heading(i,text=h); tree.column(i,width=145,anchor="center")
        y=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview); x=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview); tree.configure(yscrollcommand=y.set,xscrollcommand=x.set); tree.grid(row=0,column=0,sticky="nsew"); y.grid(row=0,column=1,sticky="ns"); x.grid(row=1,column=0,sticky="ew"); wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        visible=[]; summary=tk.StringVar(); tk.Label(box,textvariable=summary,bg="#f3f7fb",fg="#9b1c1c",font=("Segoe UI",11,"bold")).pack(anchor="e",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold(); chosen=loan_type.get(); visible[:]=[r for r in rows if (chosen=="ทั้งหมด" or str(r[2])==chosen) and (not term or term in " ".join(str(v or "") for v in r).casefold())]; tree.delete(*tree.get_children())
            for r in visible: tree.insert("","end",values=tuple(f"{float(v):,.2f}" if i in (12,13,14) else v for i,v in enumerate(r)))
            summary.set("%d สัญญาผิดนัด | เงินต้นคงเหลือ %s | ดอกเบี้ยค้าง %s บาท"%(len(visible),f"{sum(float(r[12] or 0) for r in visible):,.2f}",f"{sum(float(r[13] or 0) for r in visible):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_LOAN-03_ผิดนัดชำระ.xlsx")
            if not path:return
            book=Workbook(); sheet=book.active; sheet.title="SQL_LOAN-03"; sheet.append(["SQL_LOAN-03 รายการผิดนัดชำระเงินให้กู้"]); sheet.append(list(headings))
            for r in visible: sheet.append(list(r))
            sheet.freeze_panes="A3"; sheet.auto_filter.ref="A2:O%d"%sheet.max_row; book.save(path); messagebox.showinfo("ส่งออก Excel","บันทึกไฟล์แล้ว\n"+path,parent=report)
        actions=tk.Frame(box,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0)); tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",padx=16,pady=8).pack(side="right")
        search.trace_add("write",refresh); loan_type.trace_add("write",refresh); refresh()

    def open_loan_disbursement_report(host=None):
        try:
            values=form_args(); validate_connection_values(values); con=connect(values)
            try:
                rows=con.cursor().execute(r"""
SELECT
    COALESCE(RC.RATE_DESC,
             LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20)))),
             LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20))))) AS [ประเภทสัญญา],
    CONCAT(
        COALESCE(LTRIM(RTRIM(CAST(RC.RATE_CODE AS VARCHAR(20)))),
                 LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20)))),
                 LTRIM(RTRIM(CAST(P.PROM_LOAN_TYPE AS VARCHAR(20))))),
        '-', RIGHT('00000' + LTRIM(RTRIM(CAST(P.PROM_NO AS VARCHAR(10)))), 5), '-',
        CASE WHEN TRY_CAST(P.PROM_YY AS INT) < 2500
             THEN CAST(TRY_CAST(P.PROM_YY AS INT) + 543 AS VARCHAR(4))
             ELSE LTRIM(RTRIM(CAST(P.PROM_YY AS VARCHAR(4)))) END
    ) AS [เลขที่สัญญา],
    P.PROM_LOAN_YMD AS [วันที่ทำสัญญา],
    CONCAT(LTRIM(RTRIM(CAST(P.PROM_MEMB_NO AS VARCHAR(20)))), ' - ',
           LTRIM(RTRIM(MB.MAST_FNAME)), ' ', LTRIM(RTRIM(MB.MAST_NAME))) AS [ชื่อผู้กู้],
    ISNULL(P.PROM_LOAN_AMT, 0) AS [จำนวนเงินที่กู้],
    COUNT(G.GUAR_GUAR_MEMBNO) OVER (
        PARTITION BY P.PROM_LOAN_BRH, P.PROM_LOAN_TYPE, P.PROM_YY, P.PROM_NO
    ) AS [จำนวนผู้ค้ำ],
    ISNULL(CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20)), '-') AS [เลขที่สมาชิก],
    CASE WHEN G.GUAR_GUAR_MEMBNO IS NULL THEN N'(ไม่มีผู้ค้ำประกัน)'
         ELSE CONCAT(LTRIM(RTRIM(MG.MAST_FNAME)), ' ', LTRIM(RTRIM(MG.MAST_NAME))) END AS [ชื่อผู้ค้ำประกัน],
    ISNULL(P.PROM_LOAN_AMT, 0) - ISNULL(P.PROM_PAID_AMT, 0) AS [เงินกู้คงเหลือ]
FROM FLOMPROM P
LEFT JOIN FLOPRATE_CODE RC
    ON LTRIM(RTRIM(CAST(P.PROM_CODERATE AS VARCHAR(20)))) = LTRIM(RTRIM(CAST(RC.RATE_CODE AS VARCHAR(20))))
LEFT JOIN FLOMGUAR G
    ON COALESCE(TRY_CAST(G.GUAR_PROM_TYPE AS INT), -1) = COALESCE(TRY_CAST(P.PROM_LOAN_TYPE AS INT), -2)
   AND LTRIM(RTRIM(CAST(G.GUAR_PROM_YY AS VARCHAR(10)))) = LTRIM(RTRIM(CAST(P.PROM_YY AS VARCHAR(10))))
   AND TRY_CAST(G.GUAR_PROM_NO AS INT) = TRY_CAST(P.PROM_NO AS INT)
   AND COALESCE(TRY_CAST(G.GUAR_PROM_BRH AS INT), -1) = COALESCE(TRY_CAST(P.PROM_LOAN_BRH AS INT), -2)
LEFT JOIN FLOMMAST MB ON P.PROM_MEMB_NO = MB.MAST_MEMB_NO
LEFT JOIN FLOMMAST MG ON G.GUAR_GUAR_MEMBNO = MG.MAST_MEMB_NO
WHERE ISNULL(P.PROM_IS_CANCEL, '') <> '1'
  AND P.PROM_LOAN_YMD BETWEEN ? AND ?
ORDER BY P.PROM_YY DESC, [เลขที่สัญญา], G.GUAR_GUAR_MEMBNO
""", (audit_period["start_ad"], audit_period["end_ad"])).fetchall()
            finally: con.close()
        except Exception as exc: messagebox.showerror("SQL_LOAN-04",str(exc)); return
        # Use the same report layout (header, filters, scrollable grid, totals and export)
        # as the other SQL_LOAN pages.
        if host is None:
            report = tk.Toplevel(root)
            report.title("SQL_LOAN-04 | จ่ายเงินกู้ภายในปีตรวจสอบ")
            report.state("zoomed")
            report.configure(bg="#f3f7fb")
            box = tk.Frame(report, bg="#f3f7fb", padx=30, pady=24)
            box.pack(fill="both", expand=True)
        else:
            for child in host.winfo_children():
                child.destroy()
            report = root
            box = host

        header = tk.Frame(box, bg="#12355b", padx=24, pady=18)
        header.pack(fill="x")
        tk.Label(header, text="SQL_LOAN-04  |  จ่ายเงินกู้ภายในปีตรวจสอบ", bg="#12355b", fg="white", font=("Segoe UI", 21, "bold")).pack(anchor="w")
        tk.Label(header, text="แสดงสัญญาที่จ่ายเงินกู้ พร้อมข้อมูลผู้กู้ ผู้ค้ำประกัน และยอดเงินต้นคงเหลือ", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))

        bar = tk.Frame(box, bg="#f3f7fb")
        bar.pack(fill="x", pady=14)
        tk.Label(bar, text="ค้นหาผู้กู้ / ผู้ค้ำ / เลขที่สัญญา", bg="#f3f7fb", font=("Segoe UI", 11, "bold")).pack(side="left", padx=(0, 8))
        search = tk.StringVar()
        ttk.Entry(bar, textvariable=search, width=34, font=("Segoe UI", 12)).pack(side="left")
        loan_type = tk.StringVar(value="ทั้งหมด")
        ttk.Combobox(bar, textvariable=loan_type, values=["ทั้งหมด"] + sorted({str(row[0]) for row in rows}), state="readonly", width=30).pack(side="left", padx=10)

        headings = ("ประเภทสัญญา", "เลขที่สัญญา", "วันที่ทำสัญญา", "ผู้กู้", "จำนวนเงินที่กู้", "จำนวนผู้ค้ำ", "รหัสผู้ค้ำ", "ชื่อผู้ค้ำ", "เงินกู้คงเหลือ")
        wrap = tk.Frame(box, bg="white", highlightbackground="#d9e3ee", highlightthickness=1)
        wrap.pack(fill="both", expand=True)
        tree = ttk.Treeview(wrap, columns=tuple(range(9)), show="headings")
        for index, title in enumerate(headings):
            tree.heading(index, text=title)
            tree.column(index, width=160, anchor="center")
        y_scroll = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        x_scroll = ttk.Scrollbar(wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)

        visible = []
        summary = tk.StringVar()
        tk.Label(box, textvariable=summary, bg="#f3f7fb", fg="#1677b8", font=("Segoe UI", 11, "bold")).pack(anchor="e", pady=(8, 0))
        def refresh(*_):
            term = search.get().casefold()
            selected = loan_type.get()
            visible[:] = [row for row in rows if (selected == "ทั้งหมด" or str(row[0]) == selected) and (not term or term in " ".join(str(value or "") for value in row).casefold())]
            tree.delete(*tree.get_children())
            for row in visible:
                tree.insert("", "end", values=tuple(f"{float(value):,.2f}" if index in (4, 8) else value for index, value in enumerate(row)))
            summary.set("พบ %d รายการ | จำนวนเงินกู้รวม %s บาท | เงินกู้คงเหลือรวม %s บาท" % (len(visible), f"{sum(float(row[4] or 0) for row in visible):,.2f}", f"{sum(float(row[8] or 0) for row in visible):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")], initialfile="SQL_LOAN-04_จ่ายเงินกู้ภายในปีตรวจสอบ.xlsx")
            if not path:
                return
            try:
                book = Workbook(); sheet = book.active; sheet.title = "SQL_LOAN-04"
                sheet.append(["SQL_LOAN-04 จ่ายเงินกู้ภายในปีตรวจสอบ"])
                sheet.append(["งวดตรวจสอบ: " + audit_period.get("display", "")])
                sheet.append(list(headings))
                for row in visible:
                    sheet.append(list(row))
                sheet.freeze_panes = "A4"; sheet.auto_filter.ref = "A3:I%d" % sheet.max_row
                book.save(path)
                messagebox.showinfo("ส่งออก Excel", "บันทึกไฟล์แล้ว\n" + path, parent=report)
            except Exception as exc:
                messagebox.showerror("ส่งออก Excel ไม่สำเร็จ", str(exc), parent=report)
        actions = tk.Frame(box, bg="#f3f7fb")
        actions.pack(fill="x", pady=(12, 0))
        tk.Button(actions, text="ส่งออก Excel", command=export_excel, bg="#16846b", fg="white", relief="flat", padx=16, pady=8).pack(side="right")
        search.trace_add("write", refresh)
        loan_type.trace_add("write", refresh)
        refresh()
        status.set("เปิด SQL_LOAN-04 สำเร็จ")
        return

        report=tk.Toplevel(root) if host is None else root
        if host is None: report.title("SQL_LOAN-04 | จ่ายเงินกู้ภายในปีตรวจสอบ"); report.state("zoomed"); box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for c in host.winfo_children(): c.destroy()
            box=host
        box.configure(bg="#f3f7fb"); h=tk.Frame(box,bg="#12355b",padx=24,pady=18); h.pack(fill="x"); tk.Label(h,text="SQL_LOAN-04 | จ่ายเงินกู้ภายในปีตรวจสอบ",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w")
        search=tk.StringVar(); typ=tk.StringVar(value="ทั้งหมด"); bar=tk.Frame(box,bg="#f3f7fb"); bar.pack(fill="x",pady=14); ttk.Entry(bar,textvariable=search,width=35).pack(side="left"); ttk.Combobox(bar,textvariable=typ,values=["ทั้งหมด"]+sorted({str(r[0]) for r in rows}),state="readonly",width=30).pack(side="left",padx=8)
        heads=("ประเภทสัญญา","เลขที่สัญญา","วันที่ทำสัญญา","ผู้กู้","จำนวนเงินกู้","จำนวนผู้ค้ำ","รหัสผู้ค้ำ","ชื่อผู้ค้ำ","เงินกู้คงเหลือ"); tree=ttk.Treeview(box,columns=tuple(range(9)),show="headings");
        for i,x in enumerate(heads): tree.heading(i,text=x); tree.column(i,width=160,anchor="center")
        tree.pack(fill="both",expand=True); visible=[]
        def refresh(*_):
            q=search.get().casefold(); visible[:]=[r for r in rows if (typ.get()=="ทั้งหมด" or str(r[0])==typ.get()) and (not q or q in " ".join(str(x or "") for x in r).casefold())]; tree.delete(*tree.get_children()); [tree.insert("","end",values=r) for r in visible]
        search.trace_add("write",refresh); typ.trace_add("write",refresh); refresh()
    def open_loan_cancelled_report(host=None):
        """SQL_LOAN-05: cancelled loan transactions in the selected audit period."""
        try:
            values = form_args(); validate_connection_values(values)
            status.set("กำลังดึงรายงาน SQL_LOAN-05..."); root.update_idletasks()
            con = connect(values)
            try:
                rows = con.cursor().execute(r"""
SELECT ROW_NUMBER() OVER (ORDER BY H.STMN_CANCEL_DATE,H.STMN_MEMB_NO,H.STMN_ID),
 LTRIM(RTRIM(CAST(H.STMN_MEMB_NO AS VARCHAR(20)))),
 ISNULL(LTRIM(RTRIM(M.MAST_FNAME)),'')+' '+ISNULL(LTRIM(RTRIM(M.MAST_NAME)),''),
 CASE WHEN ISNULL(LTRIM(RTRIM(CAST(M.MAST_OUT_STS AS VARCHAR(5)))), '')='1' OR LEN(LTRIM(RTRIM(ISNULL(CAST(M.MAST_YMD_OUT AS VARCHAR(8)),''))))=8 THEN COALESCE(NULLIF(LTRIM(RTRIM(ST.STS_TYPE_DESC)),''),N'ลาออก') ELSE COALESCE(NULLIF(LTRIM(RTRIM(ST.STS_TYPE_DESC)),''),N'ปกติ') END,
 CASE WHEN LEN(LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))))=8 AND ISNUMERIC(LEFT(LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))),4))=1 THEN SUBSTRING(LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))),7,2)+'/'+SUBSTRING(LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))),5,2)+'/'+CAST(CAST(LEFT(LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))),4) AS INT)+543 AS VARCHAR(4)) ELSE LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))) END,
 COALESCE(NULLIF(LTRIM(RTRIM(RC.RATE_DESC)),''),N'ประเภท '+LTRIM(RTRIM(CAST(D.STMN_PROM_TYPE AS VARCHAR(10))))),
 ISNULL(LTRIM(RTRIM(CAST(D.STMN_PROM_NO AS VARCHAR(20)))),'-')+'/'+CASE WHEN ISNUMERIC(LTRIM(RTRIM(CAST(D.STMN_PROM_YY AS VARCHAR(10)))))=1 AND CAST(LTRIM(RTRIM(CAST(D.STMN_PROM_YY AS VARCHAR(10)))) AS INT)<2500 THEN CAST(CAST(LTRIM(RTRIM(CAST(D.STMN_PROM_YY AS VARCHAR(10)))) AS INT)+543 AS VARCHAR(4)) ELSE ISNULL(LTRIM(RTRIM(CAST(D.STMN_PROM_YY AS VARCHAR(10)))),'') END,
 CASE LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10)))) WHEN '1' THEN N'จ่ายเงินกู้เพิ่ม' WHEN '2' THEN N'ชำระหนี้ (หักรายเดือน)' WHEN '3' THEN N'ชำระหนี้ (เงินสด/หน้าเคาน์เตอร์)' WHEN '4' THEN N'ชำระหนี้ (โอน/หักกลบ)' WHEN '5' THEN N'ยอดหนี้ยกมา' ELSE N'อื่นๆ ('+LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10))))+')' END,
 COALESCE(NULLIF(LTRIM(RTRIM(CAST(D.STMN_DESC AS VARCHAR(100)))),''),NULLIF(LTRIM(RTRIM(CAST(H.STMN_DOC_DESC AS VARCHAR(100)))),''),'-'),
 ISNULL(D.STMN_PERD,0),
 CASE WHEN LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10))))='1' THEN ABS(COALESCE(NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_PROM_RECV_AMT,0),0)) ELSE ABS(ISNULL(D.STMN_PROM_RECV_AMT,0)) END,
 ABS(ISNULL(D.STMN_PROM_RECV_INT,0)),
 CASE WHEN LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10))))='1' THEN ABS(COALESCE(NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_PROM_RECV_AMT,0),0)) ELSE ABS(ISNULL(D.STMN_PROM_RECV_AMT,0)) END+ABS(ISNULL(D.STMN_PROM_RECV_INT,0)),
 ISNULL(LTRIM(RTRIM(CAST(H.STMN_DOC_NO AS VARCHAR(30)))),''),
 CASE WHEN LEN(LTRIM(RTRIM(ISNULL(CAST(H.STMN_CANCEL_DATE AS VARCHAR(8)),''))))=8 AND ISNUMERIC(LEFT(LTRIM(RTRIM(CAST(H.STMN_CANCEL_DATE AS VARCHAR(8)))),4))=1 THEN SUBSTRING(LTRIM(RTRIM(CAST(H.STMN_CANCEL_DATE AS VARCHAR(8)))),7,2)+'/'+SUBSTRING(LTRIM(RTRIM(CAST(H.STMN_CANCEL_DATE AS VARCHAR(8)))),5,2)+'/'+CAST(CAST(LEFT(LTRIM(RTRIM(CAST(H.STMN_CANCEL_DATE AS VARCHAR(8)))),4) AS INT)+543 AS VARCHAR(4)) ELSE '' END,
 ISNULL(LTRIM(RTRIM(CAST(H.STMN_CANCEL_OP_CODE AS VARCHAR(10)))), '')
FROM FLOMSTMN_H H INNER JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID
LEFT JOIN FLOMMAST M ON RIGHT('0000000000'+LTRIM(RTRIM(CAST(H.STMN_MEMB_NO AS VARCHAR(20)))),10)=RIGHT('0000000000'+LTRIM(RTRIM(CAST(M.MAST_MEMB_NO AS VARCHAR(20)))),10)
LEFT JOIN FLOPSTATUS ST ON LTRIM(RTRIM(CAST(M.MAST_REC_STS AS VARCHAR(20))))=LTRIM(RTRIM(CAST(ST.STS_CODE AS VARCHAR(20))))
LEFT JOIN FLOPRATE_CODE RC ON LTRIM(RTRIM(CAST(D.STMN_PROM_CODERATE AS VARCHAR(20))))=LTRIM(RTRIM(CAST(RC.RATE_CODE AS VARCHAR(20))))
WHERE H.STMN_DATE BETWEEN ? AND ? AND ISNULL(LTRIM(RTRIM(CAST(H.STMN_IS_CANCEL AS VARCHAR(5)))), '')='1' AND LTRIM(RTRIM(ISNULL(CAST(D.STMN_PROM_TYPE AS VARCHAR(10)),''))) NOT IN ('','0','00')
ORDER BY H.STMN_CANCEL_DATE,H.STMN_MEMB_NO,H.STMN_ID
""", (audit_period["start_ad"], audit_period["end_ad"])).fetchall()
            finally: con.close()
        except Exception as exc:
            status.set("เปิด SQL_LOAN-05 ไม่สำเร็จ"); messagebox.showerror("SQL_LOAN-05", str(exc)); return
        if host is None:
            report=tk.Toplevel(root); report.title("SQL_LOAN-05 | รายการยกเลิก"); report.state("zoomed"); report.configure(bg="#f3f7fb"); box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report=root; box=host
        header=tk.Frame(box,bg="#12355b",padx=24,pady=18); header.pack(fill="x")
        tk.Label(header,text="SQL_LOAN-05  |  รายการยกเลิก",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w")
        tk.Label(header,text="รายการเงินให้กู้ที่ยกเลิกภายในงวดตรวจสอบ",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        bar=tk.Frame(box,bg="#f3f7fb"); bar.pack(fill="x",pady=14); tk.Label(bar,text="ค้นหาสมาชิก / สัญญา / เอกสาร",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left",padx=(0,8)); search=tk.StringVar(); ttk.Entry(bar,textvariable=search,width=35,font=("Segoe UI",12)).pack(side="left")
        headings=("ลำดับ","เลขที่สมาชิก","ชื่อ-สกุล","สถานะสมาชิก","วันที่ทำรายการ","ประเภทเงินกู้","เลขที่สัญญา","ประเภทรายการ","รายละเอียด","งวดที่","เงินต้น","ดอกเบี้ย","รวมเงิน","เลขที่เอกสาร","วันที่ยกเลิก","ผู้ยกเลิก")
        wrap=tk.Frame(box,bg="white",highlightbackground="#d9e3ee",highlightthickness=1); wrap.pack(fill="both",expand=True); tree=ttk.Treeview(wrap,columns=tuple(range(16)),show="headings")
        for i,title in enumerate(headings): tree.heading(i,text=title); tree.column(i,width=150,anchor="center")
        y=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview); x=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview); tree.configure(yscrollcommand=y.set,xscrollcommand=x.set); tree.grid(row=0,column=0,sticky="nsew"); y.grid(row=0,column=1,sticky="ns"); x.grid(row=1,column=0,sticky="ew"); wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        visible=[]; summary=tk.StringVar(); tk.Label(box,textvariable=summary,bg="#f3f7fb",fg="#9b1c1c",font=("Segoe UI",11,"bold")).pack(anchor="e",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold(); visible[:]=[row for row in rows if not term or term in " ".join(str(value or "") for value in row).casefold()]; tree.delete(*tree.get_children())
            for row in visible: tree.insert("","end",values=tuple(f"{float(value):,.2f}" if i in (10,11,12) else value for i,value in enumerate(row)))
            summary.set("พบ %d รายการยกเลิก | รวมเงิน %s บาท"%(len(visible),f"{sum(float(row[12] or 0) for row in visible):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_LOAN-05_รายการยกเลิก.xlsx")
            if not path:return
            try:
                book=Workbook(); sheet=book.active; sheet.title="SQL_LOAN-05"; sheet.append(["SQL_LOAN-05 รายการยกเลิก"]); sheet.append(["งวดตรวจสอบ: "+audit_period.get("display","")]); sheet.append(list(headings))
                for row in visible: sheet.append(list(row))
                sheet.freeze_panes="A4"; sheet.auto_filter.ref="A3:P%d"%sheet.max_row; book.save(path); messagebox.showinfo("ส่งออก Excel","บันทึกไฟล์แล้ว\n"+path,parent=report)
            except Exception as exc: messagebox.showerror("ส่งออก Excel ไม่สำเร็จ",str(exc),parent=report)
        actions=tk.Frame(box,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0)); tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",padx=16,pady=8).pack(side="right")
        search.trace_add("write",refresh); refresh(); status.set("เปิด SQL_LOAN-05 สำเร็จ")

    def open_member_cancelled_report(host=None):
        """SQL_MEM-03: cancelled share records for the selected audit period."""
        try:
            values = form_args(); validate_connection_values(values)
            status.set("กำลังดึงรายงาน SQL_MEM-03..."); root.update_idletasks()
            connection = connect(values)
            try:
                rows = connection.cursor().execute(r"""
WITH ShareStatement AS (
 SELECT RIGHT('0000000000'+LTRIM(RTRIM(CAST(H.STMN_MEMB_NO AS VARCHAR(20)))),10) memb_key,H.STMN_ID,ISNULL(D.STMN_ITEM,0) stmn_item,
  LTRIM(RTRIM(CAST(H.STMN_MEMB_NO AS VARCHAR(20)))) memb_no,LTRIM(RTRIM(CAST(H.STMN_DATE AS VARCHAR(8)))) stmn_date,
  LTRIM(RTRIM(CAST(H.STMN_CODE AS VARCHAR(10)))) stmn_code,ISNULL(LTRIM(RTRIM(CAST(H.STMN_IS_CANCEL AS VARCHAR(5)))), '') is_cancel,
  ISNULL(D.STMN_PERD,0) stmn_perd,ISNULL(LTRIM(RTRIM(CAST(H.STMN_DOC_NO AS VARCHAR(30)))), '') doc_no,
  ISNULL(LTRIM(RTRIM(CAST(H.STMN_CANCEL_DATE AS VARCHAR(8)))), '') cancel_date,ISNULL(LTRIM(RTRIM(CAST(H.STMN_CANCEL_OP_CODE AS VARCHAR(10)))), '') cancel_user,
  COALESCE(NULLIF(LTRIM(RTRIM(CAST(D.STMN_DESC AS VARCHAR(100)))),''),NULLIF(LTRIM(RTRIM(CAST(H.STMN_DOC_DESC AS VARCHAR(100)))),''),'') doc_desc,
  CASE WHEN H.STMN_CODE='5' THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_OLD_BAL,0),0))
       WHEN H.STMN_CODE IN ('2','3','4') THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(H.STMN_SHR_AMT,0),0))
       WHEN H.STMN_CODE='0' THEN ABS(COALESCE(NULLIF(H.STMN_NET_AMT1,0),NULLIF(D.STMN_AMT1,0),(ISNULL(H.STMN_CASH_AMT,0)+ISNULL(H.STMN_TRF_AMT,0)),0)) ELSE 0 END raw_amt,
  CASE WHEN ISNULL(LTRIM(RTRIM(CAST(H.STMN_IS_CANCEL AS VARCHAR(5)))), '')='1' THEN 0
       WHEN H.STMN_CODE='5' THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(D.STMN_OLD_BAL,0),0))
       WHEN H.STMN_CODE IN ('2','3','4') THEN ABS(COALESCE(NULLIF(D.STMN_PROM_RECV_AMT,0),NULLIF(D.STMN_AMT1,0),NULLIF(H.STMN_SHR_AMT,0),0))
       WHEN H.STMN_CODE='0' THEN -ABS(COALESCE(NULLIF(H.STMN_NET_AMT1,0),NULLIF(D.STMN_AMT1,0),(ISNULL(H.STMN_CASH_AMT,0)+ISNULL(H.STMN_TRF_AMT,0)),0)) ELSE 0 END net_effect
 FROM FLOMSTMN_H H LEFT JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID
 WHERE H.STMN_DATE BETWEEN ? AND ? AND (D.STMN_PROM_TYPE IS NULL OR LTRIM(RTRIM(CAST(D.STMN_PROM_TYPE AS VARCHAR(10)))) IN ('','0','00') OR H.STMN_CODE='0')
), CalcRunning AS (
 SELECT S1.*, (SELECT SUM(S2.net_effect) FROM ShareStatement S2 WHERE S2.memb_key=S1.memb_key AND (S2.stmn_date<S1.stmn_date OR (S2.stmn_date=S1.stmn_date AND S2.STMN_ID<S1.STMN_ID) OR (S2.stmn_date=S1.stmn_date AND S2.STMN_ID=S1.STMN_ID AND S2.stmn_item<=S1.stmn_item))) running_bal FROM ShareStatement S1
)
SELECT S.memb_no,ISNULL(LTRIM(RTRIM(M.MAST_FNAME)),'')+' '+ISNULL(LTRIM(RTRIM(M.MAST_NAME)),''),
 CASE WHEN ISNULL(M.MAST_OUT_STS,'')='1' OR LEN(ISNULL(CAST(M.MAST_YMD_OUT AS VARCHAR(8)),''))=8 THEN COALESCE(NULLIF(LTRIM(RTRIM(ST.STS_TYPE_DESC)),''),N'ลาออก') ELSE COALESCE(NULLIF(LTRIM(RTRIM(ST.STS_TYPE_DESC)),''),N'ปกติ') END,
 M.MAST_YMD_OUT,S.stmn_date,CASE WHEN S.stmn_code='0' THEN N'ถอนหุ้น' WHEN S.stmn_code='2' THEN N'เพิ่มหุ้น (หักรายเดือน)' WHEN S.stmn_code='3' THEN N'เพิ่มหุ้น (เงินสด)' WHEN S.stmn_code='4' THEN N'เพิ่มหุ้น (โอน/อื่น ๆ)' WHEN S.stmn_code='5' THEN N'หุ้นยกมา' ELSE N'อื่น ๆ ('+S.stmn_code+')' END,
 CASE WHEN S.doc_desc<>'' THEN S.doc_desc WHEN S.stmn_code='0' THEN N'ถอนหุ้น/จ่ายคืนหุ้น' WHEN S.stmn_code IN ('2','3','4') THEN N'รับชำระค่าหุ้น' WHEN S.stmn_code='5' THEN N'ยกยอดหุ้นต้นปี' ELSE N'-' END,
 CASE WHEN S.stmn_code='5' THEN N'หุ้นยกมา' ELSE CAST(S.stmn_perd AS VARCHAR(20)) END,S.raw_amt,S.running_bal,S.doc_no,S.cancel_date,S.cancel_user
FROM CalcRunning S LEFT JOIN FLOMMAST M ON S.memb_key=RIGHT('0000000000'+LTRIM(RTRIM(CAST(M.MAST_MEMB_NO AS VARCHAR(20)))),10)
LEFT JOIN FLOPSTATUS ST ON LTRIM(RTRIM(CAST(M.MAST_REC_STS AS VARCHAR(20))))=LTRIM(RTRIM(CAST(ST.STS_CODE AS VARCHAR(20))))
WHERE S.is_cancel='1' ORDER BY S.cancel_date,S.memb_key,S.STMN_ID
""", (audit_period["start_ad"], audit_period["end_ad"])).fetchall()
            finally: connection.close()
        except Exception as exc:
            status.set("เปิด SQL_MEM-03 ไม่สำเร็จ"); messagebox.showerror("SQL_MEM-03", str(exc)); return
        if host is None:
            report=tk.Toplevel(root); report.title("SQL_MEM-03 | รายการยกเลิก"); report.state("zoomed"); report.configure(bg="#f3f7fb")
            box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report=root; box=host
        header=tk.Frame(box,bg="#12355b",padx=24,pady=18); header.pack(fill="x")
        tk.Label(header,text="SQL_MEM-03  |  รายการยกเลิก",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w")
        tk.Label(header,text="รายการตาม SQL ที่ยืนยัน พร้อมค้นหาและส่งออกตามงวดตรวจสอบ",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        toolbar=tk.Frame(box,bg="#f3f7fb"); toolbar.pack(fill="x",pady=14)
        tk.Label(toolbar,text="ค้นหาเลขสมาชิก / ชื่อ / เลขที่ใบเสร็จ",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left",padx=(0,8))
        search=tk.StringVar(); ttk.Entry(toolbar,textvariable=search,width=42,font=("Segoe UI",12)).pack(side="left")
        tk.Label(toolbar,text="งวด: "+audit_period.get("display",""),bg="#f3f7fb",fg="#1677b8",font=("Segoe UI",11,"bold")).pack(side="right")
        headings=("เลขสมาชิก","ชื่อ-สกุล","สถานะสมาชิก","วันที่ลาออก","วันที่รายการ","ประเภทรายการ","รายละเอียดรายการ","งวดที่","จำนวนเงิน","ทุนเรือนหุ้น","เลขที่ใบเสร็จ","วันที่ยกเลิก","ผู้ยกเลิก")
        wrap=tk.Frame(box,bg="white",highlightbackground="#d9e3ee",highlightthickness=1); wrap.pack(fill="both",expand=True)
        tree=ttk.Treeview(wrap,columns=tuple(range(13)),show="headings")
        for index,title in enumerate(headings): tree.heading(index,text=title); tree.column(index,width=145,anchor="center")
        y=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview); x=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview); tree.configure(yscrollcommand=y.set,xscrollcommand=x.set)
        tree.grid(row=0,column=0,sticky="nsew"); y.grid(row=0,column=1,sticky="ns"); x.grid(row=1,column=0,sticky="ew"); wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        visible=[]; summary=tk.StringVar(); tk.Label(box,textvariable=summary,bg="#f3f7fb",fg="#9b1c1c",font=("Segoe UI",11,"bold")).pack(anchor="e",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold(); tree.delete(*tree.get_children()); visible[:]=[row for row in rows if not term or term in " ".join(str(value or "") for value in row).casefold()]
            for row in visible: tree.insert("","end",values=tuple(f"{float(value):,.2f}" if index in (8,9) and value is not None else value for index,value in enumerate(row)))
            summary.set("พบ %d รายการยกเลิก | จำนวนเงินรวม %s บาท" % (len(visible),f"{sum(float(row[8] or 0) for row in visible):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_MEM-03_รายการยกเลิก.xlsx")
            if not path: return
            try:
                book=Workbook(); sheet=book.active; sheet.title="SQL_MEM-03"; sheet.append(["SQL_MEM-03 รายการยกเลิก"]); sheet.append(["งวดตรวจสอบ: "+audit_period.get("display","")]); sheet.append(list(headings))
                for row in visible: sheet.append(list(row))
                sheet.freeze_panes="A4"; sheet.auto_filter.ref="A3:M%d" % sheet.max_row; book.save(path); messagebox.showinfo("ส่งออก Excel","บันทึกไฟล์แล้ว\n"+path,parent=report)
            except Exception as exc: messagebox.showerror("ส่งออก Excel ไม่สำเร็จ",str(exc),parent=report)
        actions=tk.Frame(box,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0)); tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",padx=16,pady=8).pack(side="right")
        search.trace_add("write",refresh); refresh(); status.set("เปิด SQL_MEM-03 สำเร็จ")

    def open_deposit_summary_report(host=None):
        """Open a live SAVING result table using the user's local connection."""
        try:
            values = form_args(); validate_connection_values(values)
            status.set("กำลังเปิดรายงาน SQL_DEP-01..."); root.update_idletasks()
            connection = connect(values)
            try:
                cursor = connection.cursor()
                rows = cursor.execute("SELECT TOP 500 LTRIM(RTRIM(M.MAS_AC_TYPE)) type_code, ISNULL(LTRIM(RTRIM(S.SAV_DESC)),LTRIM(RTRIM(M.MAS_AC_TYPE))) saving_type, LTRIM(RTRIM(M.MAS_BRANCH))+LTRIM(RTRIM(M.MAS_AC_TYPE))+LTRIM(RTRIM(M.MAS_AC_NO))+LTRIM(RTRIM(M.MAS_AC_CD)) account_no, M.MAS_AC_NAME account_name, ISNULL(M.MAS_BOOK_BALANCE,0) system_balance FROM FSSMAS M LEFT JOIN FSSSAVING S ON LTRIM(RTRIM(M.MAS_AC_TYPE))=LTRIM(RTRIM(S.SAV_TYPE)) ORDER BY M.MAS_AC_TYPE,M.MAS_AC_NO").fetchall()
            finally:
                connection.close()
        except Exception as exc:
            status.set("เปิด SQL_DEP-01 ไม่สำเร็จ")
            messagebox.showerror("SQL_DEP-01", str(exc)); return
        if host is None:
            report = tk.Toplevel(root); report.title("SQL_DEP-01 | รายการเคลื่อนไหวสรุป"); report.state("zoomed"); report.configure(bg="#f3f7fb")
            body = tk.Frame(report, bg="#f3f7fb", padx=34, pady=28); body.pack(fill="both", expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report = root; body = host
        header = tk.Frame(body, bg="#12355b", padx=28, pady=20); header.pack(fill="x")
        tk.Label(header, text="SQL_DEP-01  |  รายการเคลื่อนไหวสรุป", bg="#12355b", fg="white", font=("Segoe UI", 23, "bold")).pack(anchor="w")
        tk.Label(header, text="ระบบเงินรับฝาก  •  ค้นหาและส่งออกผลลัพธ์ได้ทันที", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))
        toolbar = tk.Frame(body, bg="#f3f7fb"); toolbar.pack(fill="x", pady=16)
        tk.Label(toolbar, text="ค้นหาเลขที่บัญชี / ชื่อบัญชี", bg="#f3f7fb", fg="#314c67", font=("Segoe UI", 11, "bold")).pack(side="left", padx=(0, 10))
        search = tk.StringVar(); ttk.Entry(toolbar, textvariable=search, width=45, font=("Segoe UI", 12)).pack(side="left")
        deposit_type = tk.StringVar(value="ทั้งหมด")
        ttk.Combobox(toolbar, textvariable=deposit_type, state="readonly", width=32,
                     values=["ทั้งหมด"] + sorted({"%s - %s" % (r[0], r[1]) for r in rows})).pack(side="left", padx=12)
        table_wrap = tk.Frame(body, bg="white", highlightbackground="#d9e3ee", highlightthickness=1)
        table_wrap.pack(fill="both", expand=True)
        tree = ttk.Treeview(table_wrap, columns=("saving_type", "account_no", "account_name", "system_balance"), show="headings")
        for key, text in (("saving_type", "ประเภทเงินฝาก"), ("account_no", "เลขที่บัญชี"), ("account_name", "ชื่อบัญชี"), ("system_balance", "ยอดคงเหลือในระบบ")):
            tree.heading(key, text=text); tree.column(key, width=260, anchor="center")
        yscroll = ttk.Scrollbar(table_wrap, orient="vertical", command=tree.yview)
        xscroll = ttk.Scrollbar(table_wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        table_wrap.grid_rowconfigure(0, weight=1); table_wrap.grid_columnconfigure(0, weight=1)
        def copy_selected(_event=None):
            text = "\n".join("\t".join(str(value) for value in tree.item(item, "values")) for item in tree.selection())
            if text:
                report.clipboard_clear(); report.clipboard_append(text)
            return "break"
        tree.bind("<Control-c>", copy_selected)
        visible_rows = []; total = tk.StringVar()
        tk.Label(body, textvariable=total, bg="#f3f7fb", fg="#163e66", font=("Segoe UI", 12, "bold")).pack(anchor="e", pady=(10, 0))
        def refresh(*_):
            term = search.get().casefold(); chosen = deposit_type.get(); tree.delete(*tree.get_children())
            visible_rows[:] = []
            for row in rows:
                if (chosen == "ทั้งหมด" or chosen == "%s - %s" % (row[0], row[1])) and (not term or term in (str(row[2]) + " " + str(row[3])).casefold()):
                    visible_rows.append(row)
                    tree.insert("", "end", values=(row[1], row[2], row[3], f"{row[4]:,.2f}"))
            total.set("รวม %d บัญชี   |   ยอดคงเหลือรวม %s บาท" % (len(visible_rows), f"{sum(float(r[4] or 0) for r in visible_rows):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")], initialfile="SQL_DEP-01.xlsx")
            if not path: return
            book = Workbook(); sheet = book.active; sheet.title = "SQL_DEP-01"
            sheet.append(["เลขที่บัญชี", "ชื่อบัญชี", "ยอดคงเหลือในระบบ"])
            for row in visible_rows: sheet.append(list(row[:13]))
            sheet.freeze_panes = "A2"; sheet.auto_filter.ref = sheet.dimensions; book.save(path)
        def export_pdf():
            from tkinter import filedialog
            from reportlab.lib.pagesizes import A4, landscape
            from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
            from reportlab.lib import colors
            path = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")], initialfile="SQL_DEP-01.pdf")
            if not path: return
            table = Table([["Account no.", "Account name", "System balance"]] + [list(row) for row in visible_rows], repeatRows=1)
            table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#163e66")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.25,colors.grey)]))
            SimpleDocTemplate(path, pagesize=landscape(A4)).build([table])
        tk.Button(toolbar, text="ส่งออก Excel", command=export_excel, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        tk.Button(toolbar, text="ส่งออก PDF", command=export_pdf, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        search.trace_add("write", refresh); deposit_type.trace_add("write", refresh); refresh(); status.set("เปิด SQL_DEP-01 สำเร็จ")

    def open_deposit_cancelled_report(host=None):
        """SQL_DEP-03: cancelled SAVING transactions for the selected audit period."""
        try:
            values = form_args(); validate_connection_values(values)
            status.set("กำลังดึงรายงาน SQL_DEP-03..."); root.update_idletasks()
            connection = connect(values)
            try:
                cursor = connection.cursor()
                # Older SAVING databases do not all use the same names for the
                # running balance and operator fields.  Resolve those optional
                # fields from metadata so the report stays read-only and opens
                # on both layouts.
                statement_columns = {str(column.column_name).upper() for column in cursor.columns(table="FSSSTM")}
                old_balance = "S.STM_OLD_BAL" if "STM_OLD_BAL" in statement_columns else ("S.STM_BALANCE-S.STM_AMT1" if "STM_BALANCE" in statement_columns else "0")
                officer_column = next((name for name in ("STM_USER", "STM_USER_ID", "STM_EMP_NO", "STM_OFFICER") if name in statement_columns), None)
                officer = "ISNULL(CAST(S.%s AS VARCHAR(30)),N'')" % officer_column if officer_column else "N''"
                rows = cursor.execute(
                    "SELECT TOP 5000 "
                    "LTRIM(RTRIM(S.STM_BRANCH))+LTRIM(RTRIM(S.STM_AC_TYPE))+LTRIM(RTRIM(S.STM_AC_NO))+LTRIM(RTRIM(S.STM_AC_CD)), "
                    "ISNULL(LTRIM(RTRIM(M.MAS_AC_NAME)),N'ไม่ระบุชื่อบัญชี'), "
                    "CAST(S.STM_CODE AS VARCHAR(20)) + CASE WHEN C.CODE_DESC IS NOT NULL THEN N' - ' + LTRIM(RTRIM(C.CODE_DESC)) ELSE N'' END, "
                    "CASE WHEN S.STM_CODE IN ('11','12','13','21','22','23','24','25','51','52','53','54') THEN N'ฝาก' "
                    "WHEN S.STM_CODE IN ('31','32','33','34','35','41','42','43','44','56','57','58','59') THEN N'ถอน' ELSE N'อื่น ๆ' END, "
                    "ISNULL(%s,0),ISNULL(S.STM_AMT1,0),ISNULL(%s,0)+ISNULL(S.STM_AMT1,0), "
                    "S.STM_DATE,%s "
                    "FROM FSSSTM S "
                    "LEFT JOIN FSSMAS M ON LTRIM(RTRIM(S.STM_BRANCH))=LTRIM(RTRIM(M.MAS_BRANCH)) "
                    "AND LTRIM(RTRIM(S.STM_AC_TYPE))=LTRIM(RTRIM(M.MAS_AC_TYPE)) "
                    "AND LTRIM(RTRIM(S.STM_AC_NO))=LTRIM(RTRIM(M.MAS_AC_NO)) "
                    "AND LTRIM(RTRIM(S.STM_AC_CD))=LTRIM(RTRIM(M.MAS_AC_CD)) "
                    "LEFT JOIN FSSCODE C ON LTRIM(RTRIM(CAST(C.CODE_ID AS VARCHAR(20))))=LTRIM(RTRIM(CAST(S.STM_CODE AS VARCHAR(20)))) "
                    "WHERE CONVERT(VARCHAR(8),S.STM_DATE,112) BETWEEN ? AND ? "
                    "AND (UPPER(LTRIM(RTRIM(ISNULL(S.STM_REC_STS,''))))='C' OR LTRIM(RTRIM(CAST(S.STM_CODE AS VARCHAR(20))))='60') "
                    "ORDER BY S.STM_DATE DESC,S.STM_TIME DESC,S.STM_SEQ DESC" % (old_balance, old_balance, officer),
                    (audit_period["start_ad"], audit_period["end_ad"])).fetchall()
            finally:
                connection.close()
        except Exception as exc:
            status.set("เปิด SQL_DEP-03 ไม่สำเร็จ")
            messagebox.showerror("SQL_DEP-03", str(exc)); return

        if host is None:
            report = tk.Toplevel(root); report.title("SQL_DEP-03 | รายการยกเลิกการทำรายการ"); report.state("zoomed"); report.configure(bg="#f3f7fb")
            box = tk.Frame(report, bg="#f3f7fb", padx=30, pady=24); box.pack(fill="both", expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report = root; box = host
        header = tk.Frame(box, bg="#12355b", padx=24, pady=18); header.pack(fill="x")
        tk.Label(header, text="SQL_DEP-03  |  รายการยกเลิกการทำรายการ", bg="#12355b", fg="white", font=("Segoe UI", 21, "bold")).pack(anchor="w")
        tk.Label(header, text="ตรวจสอบรายการที่ถูกยกเลิกภายในงวด พร้อมค้นหาและส่งออกผลลัพธ์", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))
        toolbar = tk.Frame(box, bg="#f3f7fb"); toolbar.pack(fill="x", pady=14)
        tk.Label(toolbar, text="ค้นหาเลขที่บัญชี / ชื่อบัญชี / รายการ", bg="#f3f7fb", fg="#314c67", font=("Segoe UI", 11, "bold")).pack(side="left", padx=(0, 8))
        query = tk.StringVar(); ttk.Entry(toolbar, textvariable=query, width=42, font=("Segoe UI", 12)).pack(side="left")
        group_filter = tk.StringVar(value="ทั้งหมด")
        ttk.Combobox(toolbar, textvariable=group_filter, state="readonly", width=14, values=["ทั้งหมด", "ฝาก", "ถอน", "อื่น ๆ"]).pack(side="left", padx=10)
        tk.Label(toolbar, text="งวด: " + audit_period.get("display", "ไม่ได้กำหนด"), bg="#f3f7fb", fg="#1677b8", font=("Segoe UI", 11, "bold")).pack(side="right", padx=12)
        tk.Button(toolbar, text="เปลี่ยนงวด", command=lambda: change_audit_period(), bg="#e5edf5", fg="#36536e", relief="flat", padx=12, pady=7).pack(side="right", padx=4)
        cols = ("account", "name", "transaction", "group", "before", "amount", "after", "date", "officer")
        headings = ("เลขที่บัญชี", "ชื่อบัญชี", "รายการที่ยกเลิก", "กลุ่มรายการ", "จำนวนเงินก่อนทำรายการ", "จำนวนเงินที่ทำรายการ", "จำนวนเงินหลังทำรายการ", "วันที่ทำรายการ", "เจ้าหน้าที่ทำรายการ")
        wrap = tk.Frame(box, bg="white", highlightbackground="#d9e3ee", highlightthickness=1); wrap.pack(fill="both", expand=True)
        tree = ttk.Treeview(wrap, columns=cols, show="headings")
        for key, title in zip(cols, headings):
            tree.heading(key, text=title); tree.column(key, width=150 if key not in ("name", "transaction") else 260, anchor="center")
        yscroll = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview); xscroll = ttk.Scrollbar(wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1); yscroll.grid(row=0, column=1, sticky="ns"); xscroll.grid(row=1, column=0, sticky="ew")
        wrap.grid_rowconfigure(0, weight=1); wrap.grid_columnconfigure(0, weight=1)
        tree.tag_configure("cancelled", background="#fff1f1", foreground="#9b1c1c")
        visible_rows = []; summary = tk.StringVar()
        tk.Label(box, textvariable=summary, bg="#f3f7fb", fg="#9b1c1c", font=("Segoe UI", 11, "bold")).pack(anchor="e", pady=(8, 0))
        def refresh(*_):
            term = query.get().casefold(); selected = group_filter.get(); tree.delete(*tree.get_children()); visible_rows[:] = []
            for row in rows:
                searchable = " ".join(str(value or "") for value in row[:4]).casefold()
                if (selected == "ทั้งหมด" or str(row[3]) == selected) and (not term or term in searchable):
                    visible_rows.append(row)
                    tree.insert("", "end", tags=("cancelled",), values=(row[0], row[1], row[2], row[3], f"{float(row[4] or 0):,.2f}", f"{float(row[5] or 0):,.2f}", f"{float(row[6] or 0):,.2f}", row[7], row[8]))
            summary.set("พบ %d รายการยกเลิก  |  มูลค่ารายการรวม %s บาท" % (len(visible_rows), f"{sum(abs(float(row[5] or 0)) for row in visible_rows):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")], initialfile="SQL_DEP-03_รายการยกเลิก.xlsx")
            if not path: return
            book = Workbook(); sheet = book.active; sheet.title = "SQL_DEP-03"
            sheet.append(["SQL_DEP-03 รายการยกเลิกการทำรายการ"]); sheet.append(["งวดตรวจสอบ: " + audit_period.get("display", "")]); sheet.append(list(headings))
            for row in visible_rows: sheet.append(list(row))
            sheet.freeze_panes = "A4"; sheet.auto_filter.ref = "A3:I%d" % sheet.max_row; book.save(path)
        def export_pdf():
            from tkinter import filedialog
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import A3, landscape
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
            path = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")], initialfile="SQL_DEP-03_รายการยกเลิก.pdf")
            if not path: return
            data = [list(headings)] + [[r[0], r[1], r[2], r[3], f"{float(r[4] or 0):,.2f}", f"{float(r[5] or 0):,.2f}", f"{float(r[6] or 0):,.2f}", r[7], r[8]] for r in visible_rows]
            table = Table(data, repeatRows=1)
            thai_font = "THSarabunNew"; pdfmetrics.registerFont(TTFont(thai_font, r"C:\Windows\Fonts\THSarabunNew.ttf"))
            table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#9b1c1c")), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("FONTNAME", (0,0), (-1,-1), thai_font), ("GRID", (0,0), (-1,-1), 0.25, colors.grey), ("FONTSIZE", (0,0), (-1,-1), 9)]))
            SimpleDocTemplate(path, pagesize=landscape(A3)).build([table])
        tk.Button(toolbar, text="ส่งออก Excel", command=export_excel, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        tk.Button(toolbar, text="ส่งออก PDF", command=export_pdf, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        query.trace_add("write", refresh); group_filter.trace_add("write", refresh); refresh(); status.set("เปิด SQL_DEP-03 สำเร็จ")

    def open_deposit_person_statement(host=None):
        """SQL_DEP-02: per-person deposit movements from FSSTRN1."""
        try:
            values = form_args(); validate_connection_values(values)
            connection = connect(values)
            try:
                rows = connection.cursor().execute(
                    "SELECT TOP 2000 S.STM_DATE,S.STM_TIME,LTRIM(RTRIM(S.STM_BRANCH))+LTRIM(RTRIM(S.STM_AC_TYPE))+LTRIM(RTRIM(S.STM_AC_NO))+LTRIM(RTRIM(S.STM_AC_CD)),M.MAS_MEMB_NO,M.MAS_AC_NAME,M.MAS_OPEN_DATE,CASE WHEN ISNULL(M.MAS_REC_STS,'')='C' THEN N'ปิดบัญชี' ELSE N'ปกติ' END,CAST(S.STM_CODE AS VARCHAR(20)) + CASE WHEN C.CODE_DESC IS NOT NULL THEN N' - ' + LTRIM(RTRIM(C.CODE_DESC)) ELSE N'' END,S.STM_CHQ_NO,CASE WHEN S.STM_CODE IN ('11','12','13','21','22','23','24','51','52','53','54') THEN ISNULL(S.STM_AMT1,0) ELSE 0 END,CASE WHEN S.STM_CODE IN ('31','32','33','34','41','42','43','44','56','57','58','59') THEN ISNULL(S.STM_AMT1,0) ELSE 0 END,CASE WHEN S.STM_CODE IN ('49','50') THEN ISNULL(S.STM_AMT1,0) WHEN S.STM_CODE IN ('41','42','43','44') THEN ISNULL(S.STM_AMT2,0) ELSE 0 END,S.STM_MEMO,LTRIM(RTRIM(S.STM_AC_TYPE)),ISNULL(LTRIM(RTRIM(D.SAV_DESC)),N'ไม่ระบุประเภท'),LTRIM(RTRIM(ISNULL(S.STM_REC_STS,''))) FROM FSSSTM S LEFT JOIN FSSMAS M ON LTRIM(RTRIM(S.STM_BRANCH))=LTRIM(RTRIM(M.MAS_BRANCH)) AND LTRIM(RTRIM(S.STM_AC_TYPE))=LTRIM(RTRIM(M.MAS_AC_TYPE)) AND LTRIM(RTRIM(S.STM_AC_NO))=LTRIM(RTRIM(M.MAS_AC_NO)) AND LTRIM(RTRIM(S.STM_AC_CD))=LTRIM(RTRIM(M.MAS_AC_CD)) LEFT JOIN FSSCODE C ON LTRIM(RTRIM(CAST(C.CODE_ID AS VARCHAR(20))))=LTRIM(RTRIM(CAST(S.STM_CODE AS VARCHAR(20)))) LEFT JOIN FSSSAVING D ON LTRIM(RTRIM(S.STM_AC_TYPE))=LTRIM(RTRIM(D.SAV_TYPE)) WHERE CONVERT(VARCHAR(8),S.STM_DATE,112) BETWEEN ? AND ? AND ISNULL(S.STM_REC_STS,'') NOT IN ('D','X','9') ORDER BY S.STM_DATE,S.STM_TIME,S.STM_SEQ",
                    (audit_period["start_ad"], audit_period["end_ad"])).fetchall()
            finally:
                connection.close()
        except Exception as exc:
            messagebox.showerror("SQL_DEP-02", str(exc)); return
        if host is None:
            report = tk.Toplevel(root); report.title("SQL_DEP-02 | รายละเอียดรายการเคลื่อนไหวรายคน"); report.state("zoomed"); report.configure(bg="#f3f7fb")
            box = tk.Frame(report, bg="#f3f7fb", padx=30, pady=24); box.pack(fill="both", expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report = root; box = host
        header = tk.Frame(box, bg="#12355b", padx=24, pady=18); header.pack(fill="x")
        tk.Label(header, text="SQL_DEP-02  |  รายการเคลื่อนไหวรายบัญชี (Statement)", bg="#12355b", fg="white", font=("Segoe UI",21,"bold")).pack(anchor="w")
        tk.Label(header, text="ค้นหา ดูรายการ และส่งออกผลลัพธ์ได้ทันที", bg="#12355b", fg="#d7e8fa", font=("Segoe UI",11)).pack(anchor="w", pady=(5,0))
        toolbar = tk.Frame(box, bg="#f3f7fb"); toolbar.pack(fill="x", pady=14)
        tk.Label(toolbar, text="ช่วงตรวจสอบ: " + audit_period.get("display", "ไม่ได้กำหนด"), bg="#f3f7fb", fg="#1677b8", font=("Segoe UI",11,"bold")).pack(side="right", padx=12)
        tk.Label(toolbar, text="ค้นหาเลขที่บัญชี / ชื่อบัญชี", bg="#f3f7fb", font=("Segoe UI",11,"bold")).pack(side="left", padx=(0,8))
        query = tk.StringVar(); ttk.Entry(toolbar, textvariable=query, width=45, font=("Segoe UI",12)).pack(side="left")
        code_filter = tk.StringVar(value="ทั้งหมด")
        ttk.Combobox(toolbar, textvariable=code_filter, state="readonly", width=30,
                     values=["ทั้งหมด"] + sorted({str(row[7]) for row in rows if row[7] is not None})).pack(side="left", padx=10)
        saving_filter = tk.StringVar(value="ทั้งหมด")
        ttk.Combobox(toolbar, textvariable=saving_filter, state="readonly", width=28,
                     values=["ทั้งหมด"] + sorted({"%s - %s" % (row[13], row[14]) for row in rows})).pack(side="left", padx=4)
        amount_operator = tk.StringVar(value="ทั้งหมด")
        ttk.Combobox(toolbar, textvariable=amount_operator, state="readonly", width=10,
                     values=("ทั้งหมด", "มากกว่า", "น้อยกว่า", "เท่ากับ")).pack(side="left", padx=(4, 2))
        amount_value = tk.StringVar(); ttk.Entry(toolbar, textvariable=amount_value, width=12).pack(side="left")
        def change_period():
            from tkcalendar import DateEntry
            picker = tk.Toplevel(report); picker.title("เลือกช่วงวันที่ตรวจสอบ"); picker.transient(report); picker.grab_set()
            panel = ttk.Frame(picker, padding=22); panel.grid()
            start_value = datetime.strptime(audit_period["start_ad"], "%Y%m%d")
            end_value = datetime.strptime(audit_period["end_ad"], "%Y%m%d")
            ttk.Label(panel, text="วันเริ่มต้น", font=("Segoe UI", 11, "bold")).grid(row=0, column=0, sticky="w", pady=6)
            start_picker = DateEntry(panel, year=start_value.year, month=start_value.month, day=start_value.day, date_pattern="dd/MM/y", width=16)
            start_picker.grid(row=0, column=1, padx=14)
            ttk.Label(panel, text="วันสิ้นสุด", font=("Segoe UI", 11, "bold")).grid(row=1, column=0, sticky="w", pady=6)
            end_picker = DateEntry(panel, year=end_value.year, month=end_value.month, day=end_value.day, date_pattern="dd/MM/y", width=16)
            end_picker.grid(row=1, column=1, padx=14)
            def apply_dates():
                start_date, end_date = start_picker.get_date(), end_picker.get_date()
                if end_date < start_date:
                    messagebox.showerror("วันที่ไม่ถูกต้อง", "วันสิ้นสุดต้องไม่ก่อนวันเริ่มต้น", parent=picker); return
                display = lambda d: "%02d/%02d/%d" % (d.day, d.month, d.year + 543)
                audit_period.update({"start_ad": start_date.strftime("%Y%m%d"), "end_ad": end_date.strftime("%Y%m%d"), "display": display(start_date) + " – " + display(end_date) + " (พ.ศ.)"})
                picker.destroy()
                if host is None:
                    report.destroy()
                open_deposit_person_statement(host)
            ttk.Button(panel, text="ตกลง", command=apply_dates).grid(row=2, column=0, pady=(18, 0))
            ttk.Button(panel, text="ยกเลิก", command=picker.destroy).grid(row=2, column=1, pady=(18, 0))
        tk.Button(toolbar, text="เปลี่ยนวันที่", command=change_period, bg="#e5edf5", fg="#36536e", relief="flat", padx=12, pady=7).pack(side="right", padx=4)
        cols=("date","time","account","member","name","open_date","account_status","transaction_code","transaction_status","doc","receive","expense","interest","memo")
        wrap = tk.Frame(box, bg="white", highlightbackground="#d9e3ee", highlightthickness=1); wrap.pack(fill="both", expand=True)
        tree=ttk.Treeview(wrap, columns=cols, show="headings")
        for key,title in zip(cols,("วันที่","เวลา","เลขที่บัญชี","รหัสสมาชิก","ชื่อ","วันที่เปิดบัญชี","สถานะบัญชี","รหัสทำรายการ","สถานะรายการ","เอกสาร","เงินเข้า","เงินออก","ดอกเบี้ย","หมายเหตุ")):
            tree.heading(key,text=title); tree.column(key,width=140,anchor="center")
        yscroll=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview)
        xscroll=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set,xscrollcommand=xscroll.set)
        tree.grid(row=0,column=0,sticky="nsew",padx=1,pady=1)
        yscroll.grid(row=0,column=1,sticky="ns")
        xscroll.grid(row=1,column=0,sticky="ew")
        wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        tree.tag_configure("deposit", background="#e5f6e9", foreground="#176b35")
        tree.tag_configure("withdraw", background="#fff1df", foreground="#9a5200")
        tree.tag_configure("close", background="#ffe4e4", foreground="#9b1c1c")
        tree.tag_configure("cancel", background="#e5e7eb", foreground="#555555")
        def copy_statement_rows(_event=None):
            text = "\n".join("\t".join(str(value) for value in tree.item(item, "values")) for item in tree.selection())
            if text:
                report.clipboard_clear(); report.clipboard_append(text)
            return "break"
        tree.bind("<Control-c>", copy_statement_rows)
        summary = tk.StringVar(); tk.Label(box, textvariable=summary, bg="#f3f7fb", fg="#1677b8", font=("Segoe UI",11,"bold")).pack(anchor="e", pady=(8,0))
        visible_rows = []
        def refresh(*_):
            term=query.get().casefold(); selected_code=code_filter.get(); tree.delete(*tree.get_children()); shown=[]
            try: limit=float(amount_value.get().replace(",", "")) if amount_value.get().strip() else None
            except ValueError: limit=None
            for row in rows:
                matches_code = selected_code == "ทั้งหมด" or str(row[7]) == selected_code
                matches_saving = saving_filter.get() == "ทั้งหมด" or saving_filter.get() == "%s - %s" % (row[13], row[14])
                amount=max(float(row[9] or 0), float(row[10] or 0), float(row[11] or 0))
                matches_amount = limit is None or amount_operator.get() == "ทั้งหมด" or (amount_operator.get() == "มากกว่า" and amount > limit) or (amount_operator.get() == "น้อยกว่า" and amount < limit) or (amount_operator.get() == "เท่ากับ" and amount == limit)
                if matches_code and matches_saving and matches_amount and (not term or term in (str(row[2])+" "+str(row[4])).casefold()):
                    shown.append(row)
                    code=str(row[7]).split(" ")[0]; tag="cancel" if str(row[15]).upper() == "C" else ("deposit" if code in ("21","22","23","24","25","51","52","53","54") else ("withdraw" if code in ("31","32","33","34","35","56","57","58","59") else ("close" if code in ("41","42","43","45") else ("cancel" if code == "60" else ""))))
                    record_status = "ยกเลิกรายการ" if str(row[15]).upper() == "C" or code == "60" else "ปกติ"
                    tree.insert("","end",tags=(tag,),values=(row[0],row[1],row[2],row[3],row[4],row[5],row[6],row[7],record_status,row[8],f"{row[9]:,.2f}",f"{row[10]:,.2f}",f"{row[11]:,.2f}",row[12]))
            visible_rows[:] = shown; incoming=sum(float(r[9] or 0) for r in shown); outgoing=sum(float(r[10] or 0) for r in shown)
            summary.set("%d รายการ  |  เงินเข้า %s  |  เงินออก %s  |  สุทธิ %s" % (len(shown), f"{incoming:,.2f}", f"{outgoing:,.2f}", f"{incoming-outgoing:,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")], initialfile="SQL_DEP-02_Statement.xlsx")
            if not path: return
            try:
                headings = ["วันที่","เวลา","เลขที่บัญชี","รหัสสมาชิก","ชื่อบัญชี","วันที่เปิดบัญชี","สถานะบัญชี","รหัสทำรายการ","สถานะรายการ","เอกสาร","เงินเข้า","เงินออก","ดอกเบี้ย","หมายเหตุ"]
                book=Workbook(); sheet=book.active; sheet.title="SQL_DEP-02"
                sheet.append(["SQL_DEP-02 รายละเอียดรายการเคลื่อนไหวรายบัญชี"])
                sheet.append(["ช่วงวันที่ตรวจสอบ: " + audit_period.get("display", "")])
                sheet.append(headings)
                for row in visible_rows:
                    code = str(row[7]).split(" ")[0]
                    record_status = "ยกเลิกรายการ" if str(row[15]).upper() == "C" or code == "60" else "ปกติ"
                    sheet.append([row[0],row[1],row[2],row[3],row[4],row[5],row[6],row[7],record_status,row[8],float(row[9] or 0),float(row[10] or 0),float(row[11] or 0),row[12]])
                sheet.freeze_panes="A4"; sheet.auto_filter.ref="A3:N%d" % sheet.max_row
                for column in (11, 12, 13):
                    for cell in sheet.iter_cols(min_col=column, max_col=column, min_row=4): cell[0].number_format = "#,##0.00"
                book.save(path)
                messagebox.showinfo("ส่งออก Excel", "บันทึกไฟล์ Excel แล้ว\n" + path, parent=report)
            except Exception as exc:
                messagebox.showerror("ส่งออก Excel ไม่สำเร็จ", str(exc), parent=report)
        def export_pdf():
            from tkinter import filedialog
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import landscape, A3
            from reportlab.lib.styles import getSampleStyleSheet
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
            path=filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")], initialfile="SQL_DEP-02_Statement.pdf")
            if not path: return
            try:
                from xml.sax.saxutils import escape
                thai_font = "THSarabunNew"; pdfmetrics.registerFont(TTFont(thai_font, r"C:\Windows\Fonts\THSarabunNew.ttf"))
                first = visible_rows[0] if visible_rows else ["-"] * 16
                headers = ["วันที่", "เวลา", "เลขที่บัญชี", "รหัสทำรายการ", "เอกสาร", "เงินเข้า", "เงินออก", "ดอกเบี้ย", "หมายเหตุ"]
                detail_rows = [[str(r[0] or ""), str(r[1] or ""), str(r[2] or ""), str(r[7] or ""), str(r[8] or ""), f"{float(r[9] or 0):,.2f}", f"{float(r[10] or 0):,.2f}", f"{float(r[11] or 0):,.2f}", str(r[12] or "")] for r in visible_rows]
                table = Table([headers] + detail_rows, repeatRows=1)
                table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#1677b8")), ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("FONTNAME", (0,0), (-1,-1), thai_font), ("GRID", (0,0), (-1,-1), 0.25, colors.HexColor("#bbbbbb")), ("FONTSIZE", (0,0), (-1,-1), 9)]))
                style = getSampleStyleSheet()["Normal"]; style.fontName = thai_font; style.fontSize = 15
                heading = "SQL_DEP-02 รายละเอียดรายการเคลื่อนไหวรายบัญชี<br/>เลขที่บัญชี: %s &nbsp;&nbsp; ชื่อบัญชี: %s<br/>วันที่เปิดบัญชี: %s &nbsp;&nbsp; สถานะ: %s<br/>ช่วงวันที่ตรวจสอบ: %s" % tuple(escape(str(value or "-")) for value in (first[2], first[4], first[5], first[6], audit_period.get("display", "")))
                SimpleDocTemplate(path, pagesize=landscape(A3), leftMargin=16, rightMargin=16, topMargin=16, bottomMargin=16).build([Paragraph(heading, style), Spacer(1, 10), table])
                messagebox.showinfo("ส่งออก PDF", "บันทึกไฟล์ PDF แล้ว\n" + path, parent=report)
            except Exception as exc:
                messagebox.showerror("ส่งออก PDF ไม่สำเร็จ", str(exc), parent=report)
        actions = tk.Frame(box, bg="#f3f7fb")
        actions.pack(fill="x", pady=(12, 0))
        tk.Button(actions, text="ส่งออก Excel", command=export_excel, bg="#16846b", fg="white", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=16, pady=8).pack(side="right", padx=(8, 0))
        tk.Button(actions, text="ส่งออก PDF", command=export_pdf, bg="#c65435", fg="white", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=16, pady=8).pack(side="right")
        query.trace_add("write",refresh); code_filter.trace_add("write",refresh); saving_filter.trace_add("write",refresh); amount_operator.trace_add("write",refresh); amount_value.trace_add("write",refresh); refresh()

    def open_gl_cancelled_report(host=None):
        """SQL_GL-02: deleted, cancelled, reversed, or edited GL vouchers."""
        try:
            values=form_args(); validate_connection_values(values); status.set("กำลังดึงรายงาน SQL_GL-02..."); root.update_idletasks()
            con=connect(values)
            try:
                cur=con.cursor()
                rows=list(cur.execute(r"""
SELECT CASE WHEN S.StmDesc LIKE N'%ยกเลิก%' OR S.StmDesc LIKE '%Void%' OR S.StmDesc LIKE '%Cancel%' THEN N'ยกเลิกใบสำคัญ'
            WHEN S.StmDesc LIKE N'%กลับรายการ%' OR S.StmDesc LIKE '%Reverse%' THEN N'บันทึกกลับรายการ'
            WHEN ISNULL(S.StmDbAmt,0)=0 AND ISNULL(S.StmCrAmt,0)=0 THEN N'ใบสำคัญยอดเป็น 0'
            WHEN S.StmEditDate IS NOT NULL AND LTRIM(RTRIM(CONVERT(VARCHAR(30),S.StmEditDate)))<>'' THEN N'มีการแก้ไขภายหลัง' ELSE N'อื่นๆ' END,
       S.StmDate,S.StmType,S.StmSeq,S.AccID,A.AccName,ISNULL(S.StmDbAmt,0),ISNULL(S.StmCrAmt,0),S.StmDesc,S.StmPostUser,S.StmPostDate,S.StmEditDate
FROM GLAccountStmn S LEFT JOIN GLAccount A ON S.AccID=A.AccID
WHERE S.StmDate BETWEEN ? AND ? AND (S.StmDesc LIKE N'%ยกเลิก%' OR S.StmDesc LIKE '%Void%' OR S.StmDesc LIKE '%Cancel%' OR S.StmDesc LIKE N'%กลับรายการ%' OR S.StmDesc LIKE '%Reverse%' OR (ISNULL(S.StmDbAmt,0)=0 AND ISNULL(S.StmCrAmt,0)=0) OR (S.StmEditDate IS NOT NULL AND LTRIM(RTRIM(CONVERT(VARCHAR(30),S.StmEditDate)))<>''))
ORDER BY S.StmDate DESC,S.StmType,S.StmSeq
""",(audit_period["start_ad"],audit_period["end_ad"])).fetchall())
                # GLStmnDelete schemas differ between installations. Read all its
                # available fields and map recognized ones into the common report.
                try:
                    deleted_cur=con.cursor(); deleted=list(deleted_cur.execute("SELECT D.*,A.AccName FROM GLStmnDelete D LEFT JOIN GLAccount A ON D.AccID=A.AccID").fetchall())
                    names=[column[0].casefold() for column in deleted_cur.description]
                    def field(record,*keys):
                        for key in keys:
                            if key.casefold() in names: return record[names.index(key.casefold())]
                        return ""
                    for record in deleted:
                        rows.append(("รายการถูกลบ (GLStmnDelete)",field(record,"StmDate","StmnDate","DeleteDate"),field(record,"StmType","StmnType"),field(record,"StmSeq","StmnSeq","Seq"),field(record,"AccID"),field(record,"AccName"),field(record,"StmDbAmt","DbAmt"),field(record,"StmCrAmt","CrAmt"),field(record,"StmDesc","StmnDesc","Description"),field(record,"StmPostUser","UserID","DeleteUser"),field(record,"StmPostDate","PostDate","DeleteDate"),field(record,"StmEditDate","EditDate","DeleteDate")))
                except Exception:
                    pass
            finally: con.close()
        except Exception as exc: status.set("เปิด SQL_GL-02 ไม่สำเร็จ"); messagebox.showerror("SQL_GL-02",str(exc)); return
        if host is None:
            report=tk.Toplevel(root); report.title("SQL_GL-02 | รายการแก้ไข/ยกเลิก"); report.state("zoomed"); report.configure(bg="#f3f7fb"); box=tk.Frame(report,bg="#f3f7fb",padx=30,pady=24); box.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            report=root; box=host
        header=tk.Frame(box,bg="#12355b",padx=24,pady=18); header.pack(fill="x"); tk.Label(header,text="SQL_GL-02  |  รายการแก้ไข / ยกเลิก",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w"); tk.Label(header,text="ตรวจสอบรายการถูกลบ ยกเลิก กลับรายการ และแก้ไขใบสำคัญ",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        bar=tk.Frame(box,bg="#f3f7fb"); bar.pack(fill="x",pady=14); tk.Label(bar,text="ค้นหาใบสำคัญ / บัญชี / คำอธิบาย",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left",padx=(0,8)); search=tk.StringVar(); ttk.Entry(bar,textvariable=search,width=38,font=("Segoe UI",12)).pack(side="left")
        headings=("ประเภทความผิดปกติ","วันที่","ประเภทใบสำคัญ","เลขที่ใบสำคัญ","รหัสบัญชี","ชื่อบัญชี","เดบิต","เครดิต","คำอธิบาย","ผู้บันทึก","วันที่โพส","วันที่แก้ไข")
        wrap=tk.Frame(box,bg="white",highlightbackground="#d9e3ee",highlightthickness=1); wrap.pack(fill="both",expand=True); tree=ttk.Treeview(wrap,columns=tuple(range(12)),show="headings")
        for i,title in enumerate(headings): tree.heading(i,text=title); tree.column(i,width=155,anchor="center")
        y=ttk.Scrollbar(wrap,orient="vertical",command=tree.yview); x=ttk.Scrollbar(wrap,orient="horizontal",command=tree.xview); tree.configure(yscrollcommand=y.set,xscrollcommand=x.set); tree.grid(row=0,column=0,sticky="nsew"); y.grid(row=0,column=1,sticky="ns"); x.grid(row=1,column=0,sticky="ew"); wrap.grid_rowconfigure(0,weight=1); wrap.grid_columnconfigure(0,weight=1)
        visible=[]; summary=tk.StringVar(); tk.Label(box,textvariable=summary,bg="#f3f7fb",fg="#9b1c1c",font=("Segoe UI",11,"bold")).pack(anchor="e",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold(); visible[:]=[row for row in rows if not term or term in " ".join(str(v or "") for v in row).casefold()]; tree.delete(*tree.get_children())
            for row in visible: tree.insert("","end",values=tuple(f"{float(v):,.2f}" if i in (6,7) and v not in (None,"") else v for i,v in enumerate(row)))
            summary.set("พบ %d รายการ | เดบิต %s บาท | เครดิต %s บาท"%(len(visible),f"{sum(float(r[6] or 0) for r in visible):,.2f}",f"{sum(float(r[7] or 0) for r in visible):,.2f}"))
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_GL-02_รายการแก้ไขยกเลิก.xlsx")
            if not path:return
            try:
                book=Workbook(); sheet=book.active; sheet.title="SQL_GL-02"; sheet.append(["SQL_GL-02 รายการแก้ไข / ยกเลิก"]); sheet.append(["งวดตรวจสอบ: "+audit_period.get("display","")]); sheet.append(list(headings)); [sheet.append(list(row)) for row in visible]; sheet.freeze_panes="A4"; sheet.auto_filter.ref="A3:L%d"%sheet.max_row; book.save(path); messagebox.showinfo("ส่งออก Excel","บันทึกไฟล์แล้ว\n"+path,parent=report)
            except Exception as exc: messagebox.showerror("ส่งออก Excel ไม่สำเร็จ",str(exc),parent=report)
        actions=tk.Frame(box,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0)); tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",padx=16,pady=8).pack(side="right"); search.trace_add("write",refresh); refresh(); status.set("เปิด SQL_GL-02 สำเร็จ")

    def open_gl_sampling_report(show_setup=True):
        """SQL_GL-01: sample vouchers through the user's GLCOOP connection."""
        try:
            values = form_args(); validate_connection_values(values)
            connection = connect(values)
            try:
                rows = connection.cursor().execute("SELECT TOP 60 T.TrnType,T.TrnSeq,T.TrnDate,T.AccID,A.AccName,C.CateName,T.TrnDesc,ISNULL(T.TrnDbAmt,0),ISNULL(T.TrnCrAmt,0),T.UserID,T.AdtID FROM GLTran T LEFT JOIN GLAccount A ON T.AccID=A.AccID LEFT JOIN GLCategory C ON A.CateID=C.CateID WHERE T.TrnDate BETWEEN ? AND ? ORDER BY NEWID()", (audit_period["start_ad"], audit_period["end_ad"])).fetchall()
            finally:
                connection.close()
        except Exception as exc:
            messagebox.showerror("SQL_GL-01", str(exc)); return
        report=tk.Toplevel(root); report.title("SQL_GL-01 | สุ่มเลขที่ใบสำคัญ"); report.state("zoomed")
        box=ttk.Frame(report,padding=24); box.pack(fill="both",expand=True)
        ttk.Label(box,text="SQL_GL-01 | สุ่มเลขที่ใบสำคัญ",font=("Segoe UI",20,"bold")).pack(anchor="w")
        cols=("type","voucher","date","account","account_name","category","description","debit","credit","user","audit_ref")
        tree=ttk.Treeview(box,columns=cols,show="headings")
        for key,title in zip(cols,("ประเภท","เลขที่ใบสำคัญ","วันที่","รหัสบัญชี","ชื่อบัญชี","หมวดบัญชี","คำอธิบาย","เดบิต","เครดิต","ผู้บันทึก","อ้างอิงตรวจสอบ")):
            tree.heading(key,text=title); tree.column(key,width=130,anchor="center")
        for row in rows: tree.insert("","end",values=list(row))
        tree.pack(fill="both",expand=True)
        ttk.Label(box,text="สุ่มได้ %d รายการ | %s" % (len(rows),audit_period.get("display",""))).pack(anchor="e",pady=(8,0))

    def open_gl_sampling_inline(host):
        """Render SQL_GL-01 directly in the dashboard content panel."""
        for child in host.winfo_children():
            child.destroy()
        header = tk.Frame(host, bg="#12355b", padx=24, pady=18)
        header.pack(fill="x")
        tk.Label(header, text="SQL_GL-01  |  สุ่มใบสำคัญเพื่อการตรวจสอบ", bg="#12355b", fg="white", font=("Segoe UI", 21, "bold")).pack(anchor="w")
        tk.Label(header, text="สุ่มตัวอย่างตาม Cochran 95% CI พร้อมกำหนดประเภทใบสำคัญและงวดตรวจสอบ", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))
        toolbar = tk.Frame(host, bg="#f3f7fb"); toolbar.pack(fill="x", pady=14)
        category = tk.StringVar(value="ทั้งหมด"); minimum = tk.StringVar(value="60")
        voucher_type = tk.StringVar(value="ทั้งหมด"); sample_mode = tk.StringVar(value="แยกตามประเภท")
        tk.Label(toolbar, text="หมวดบัญชี", bg="#f3f7fb", fg="#36536e", font=("Segoe UI", 11, "bold")).pack(side="left")
        ttk.Combobox(toolbar, textvariable=category, state="readonly", width=22,
                     values=("ทั้งหมด", "1 - สินทรัพย์", "2 - หนี้สิน", "3 - ทุน", "4 - รายได้", "5 - ค่าใช้จ่าย")).pack(side="left", padx=(8, 18))
        tk.Label(toolbar, text="จำนวนสุ่มขั้นต่ำ", bg="#f3f7fb", fg="#36536e", font=("Segoe UI", 11, "bold")).pack(side="left")
        ttk.Entry(toolbar, textvariable=minimum, width=8).pack(side="left", padx=8)
        tk.Label(toolbar, text="ประเภทใบสำคัญ", bg="#f3f7fb", fg="#36536e", font=("Segoe UI", 11, "bold")).pack(side="left", padx=(10,0))
        ttk.Combobox(toolbar, textvariable=voucher_type, state="readonly", width=18, values=("ทั้งหมด","1 - ใบสำคัญรับ <DR>","2 - ใบสำคัญจ่าย <CR>","3 - ใบสำคัญทั่วไป <JV>")).pack(side="left", padx=8)
        ttk.Combobox(toolbar, textvariable=sample_mode, state="readonly", width=16, values=("แยกตามประเภท","รวมทุกประเภท")).pack(side="left", padx=4)
        table_wrap = tk.Frame(host, bg="white", highlightbackground="#d9e3ee", highlightthickness=1)
        table_wrap.pack(fill="both", expand=True)
        cols = ("type","voucher","date","account","category","desc","debit","credit","user","updated")
        tree = ttk.Treeview(table_wrap, columns=cols, show="headings")
        headings = ("ประเภท","เลขที่","วันที่","รหัสบัญชี","หมวด","คำอธิบาย","เดบิต","เครดิต","ผู้บันทึก","แก้ไขล่าสุด")
        widths = (75,75,95,95,120,280,110,110,90,150)
        for key, title, width in zip(cols, headings, widths):
            tree.heading(key, text=title); tree.column(key, width=width, anchor="center", stretch=False)
        yscroll = ttk.Scrollbar(table_wrap, orient="vertical", command=tree.yview)
        xscroll = ttk.Scrollbar(table_wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        tree.grid(row=0, column=0, sticky="nsew"); yscroll.grid(row=0, column=1, sticky="ns"); xscroll.grid(row=1, column=0, sticky="ew")
        table_wrap.grid_rowconfigure(0, weight=1); table_wrap.grid_columnconfigure(0, weight=1)
        summary = tk.StringVar(value="ยังไม่ได้โหลดข้อมูล")
        tk.Label(host, textvariable=summary, bg="#f3f7fb", fg="#1f5f8b", font=("Segoe UI", 11, "bold")).pack(anchor="e", pady=(10, 0))
        rows = []; visible_rows = []

        def render(items):
            tree.delete(*tree.get_children())
            visible_rows[:] = list(items)
            for row in items:
                tree.insert("", "end", values=tuple(f"{float(value):,.2f}" if index in (6, 7) else value for index, value in enumerate(row)))
            summary.set("แสดง %d รายการ" % len(items))

        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")], initialfile="SQL_GL-01.xlsx")
            if not path: return
            book = Workbook(); sheet = book.active; sheet.title = "SQL_GL-01"
            sheet.append(list(headings))
            for row in visible_rows: sheet.append(list(row))
            sheet.freeze_panes = "A2"; sheet.auto_filter.ref = sheet.dimensions; book.save(path)

        def export_pdf():
            from tkinter import filedialog
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import A3, landscape
            from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
            path = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")], initialfile="SQL_GL-01.pdf")
            if not path: return
            table = Table([list(headings)] + [list(row) for row in visible_rows], repeatRows=1)
            table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#12355b")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#c9d5e0")), ("FONTSIZE", (0, 0), (-1, -1), 7)]))
            SimpleDocTemplate(path, pagesize=landscape(A3), leftMargin=16, rightMargin=16, topMargin=16, bottomMargin=16).build([table])

        def load_rows():
            nonlocal rows
            try:
                values = form_args(); validate_connection_values(values)
                connection = connect(values)
                try:
                    sql = """
                        SELECT TOP 10000 S.StmType,S.StmSeq,S.StmDate,S.AccID,
                          CASE LEFT(CAST(S.AccID AS VARCHAR(30)),1)
                            WHEN '1' THEN N'สินทรัพย์' WHEN '2' THEN N'หนี้สิน'
                            WHEN '3' THEN N'ทุน' WHEN '4' THEN N'รายได้'
                            WHEN '5' THEN N'ค่าใช้จ่าย' ELSE N'ไม่ระบุหมวด' END,
                          S.StmDesc,ISNULL(S.StmDbAmt,0),ISNULL(S.StmCrAmt,0),S.StmPostUser,S.StmEditDate
                        FROM GLAccountStmn S
                        WHERE S.StmDate BETWEEN ? AND ?
                        ORDER BY NEWID()
                    """
                    rows = list(connection.cursor().execute(sql, (audit_period["start_ad"], audit_period["end_ad"])).fetchall())
                finally:
                    connection.close()
                code = category.get().split(" ", 1)[0]
                if code != "ทั้งหมด":
                    rows = [row for row in rows if str(row[3]).startswith(code)]
                if voucher_type.get() != "ทั้งหมด":
                    rows = [row for row in rows if str(row[0]).strip() == voucher_type.get()[0]]
                render(rows)
            except Exception as exc:
                messagebox.showerror("SQL_GL-01", str(exc), parent=root)

        def sample_rows():
            if not rows:
                load_rows()
            if not rows:
                return
            def sample_size(population):
                if population <= 60: return population
                cochran = 384.16
                return max(60, min(population, int(__import__("math").ceil(cochran / (1 + (cochran - 1) / population)))))
            category_key = category.get(); sampled = getattr(root, "gl_sampled_categories", set())
            if category_key in sampled and not messagebox.askyesno("ยืนยันการสุ่มใหม่", "หมวดนี้เคยสุ่มแล้ว ต้องการสุ่มใหม่หรือไม่?", parent=root):
                return
            sampled.add(category_key); root.gl_sampled_categories = sampled
            if sample_mode.get() == "แยกตามประเภท":
                result=[]
                for type_code in ("1", "2", "3"):
                    group=[row for row in rows if str(row[0]).strip()==type_code]
                    result.extend(group[:sample_size(len(group))])
            else:
                result=rows[:sample_size(len(rows))]
            render(result); summary.set("ประชากร %d รายการ | สุ่มตาม Cochran 95%% ได้ %d รายการ" % (len(rows),len(result)))

        tk.Button(toolbar, text="โหลดข้อมูล", command=load_rows, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Segoe UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        tk.Button(toolbar, text="สุ่มรายการ", command=sample_rows, bg="#1677b8", fg="white", relief="flat", cursor="hand2", font=("Segoe UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        tk.Button(toolbar, text="ส่งออก Excel", command=export_excel, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        tk.Button(toolbar, text="ส่งออก PDF", command=export_pdf, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Leelawadee UI", 10, "bold"), padx=14, pady=8).pack(side="right", padx=4)
        load_rows()

    def open_gl_sampling_report(host=None, show_setup=True):
        """SQL_GL-01 configurable 95% audit sampling."""
        if host is not None:
            return open_gl_sampling_inline(host)
        setup = tk.Toplevel(root); setup.title("SQL_GL-01 | กำหนดการสุ่มใบสำคัญ"); setup.transient(root); setup.grab_set()
        setup.geometry("560x390"); setup.minsize(560, 390); setup.configure(bg="#f3f7fb")
        if not show_setup:
            setup.withdraw()
        panel = ttk.Frame(setup, padding=24); panel.grid()
        mode = tk.StringVar(value="BY_TYPE"); voucher_type = tk.StringVar()
        category = tk.StringVar(value="ทั้งหมด"); minimum = tk.StringVar(value="60")
        ttk.Label(panel, text="SQL_GL-01 | สุ่มเลขที่ใบสำคัญ", font=("Segoe UI", 16, "bold")).grid(row=0,column=0,columnspan=2,sticky="w",pady=(0,16))
        for row, (label, widget) in enumerate((("โหมดการสุ่ม", ttk.Combobox(panel,textvariable=mode,values=("BY_TYPE","ALL"),state="readonly",width=22)), ("ประเภทใบสำคัญ (ว่าง=ทั้งหมด)", ttk.Entry(panel,textvariable=voucher_type,width=25)), ("หมวดบัญชี", ttk.Combobox(panel,textvariable=category,state="readonly",width=25,values=("ทั้งหมด", "1 - สินทรัพย์", "2 - หนี้สิน", "3 - ทุน", "4 - รายได้", "5 - ค่าใช้จ่าย"))), ("จำนวนขั้นต่ำ", ttk.Entry(panel,textvariable=minimum,width=25))), start=1):
            ttk.Label(panel,text=label).grid(row=row,column=0,sticky="w",pady=5); widget.grid(row=row,column=1,padx=12,pady=5)
        ttk.Label(panel,text="Confidence 95% (Z=1.96)  |  Margin of Error 5%",foreground="#587088").grid(row=5,column=0,columnspan=2,sticky="w",pady=(8,12))
        def generate():
            try:
                min_count=max(1,int(minimum.get())); values=form_args(); validate_connection_values(values)
                connection=connect(values)
                try:
                    # Read the GLCOOP source table directly.  The audit-period
                    # filter is deliberately not applied here: this report is
                    # the source-data view used to select a sample.
                    sql = """
                        SELECT TOP 10000
                            S.StmType, S.StmSeq, S.StmDate,
                            0 AS PopulationSize, 0 AS SampleTarget, 0 AS RandomRank,
                            S.AccID, CAST(S.AccID AS VARCHAR(30)) AS AccName,
                            CASE LEFT(CAST(S.AccID AS VARCHAR(30)), 1)
                                WHEN '1' THEN N'สินทรัพย์'
                                WHEN '2' THEN N'หนี้สิน'
                                WHEN '3' THEN N'ทุน'
                                WHEN '4' THEN N'รายได้'
                                WHEN '5' THEN N'ค่าใช้จ่าย'
                                ELSE N'ไม่ระบุหมวด'
                            END AS CateName,
                            S.StmDesc, ISNULL(S.StmDbAmt, 0), ISNULL(S.StmCrAmt, 0),
                            S.StmPostUser, S.StmEditDate
                        FROM GLAccountStmn S
                        ORDER BY S.StmDate, S.StmType, S.StmSeq, S.AccID
                    """
                    cursor = connection.cursor()
                    rows = cursor.execute(sql).fetchall()
                    selected_category = category.get().split(" ", 1)[0]
                    if selected_category != "ทั้งหมด":
                        rows = [row for row in rows if str(row[6]).startswith(selected_category)]
                    if voucher_type.get().strip():
                        rows = [row for row in rows if str(row[0]).strip() == voucher_type.get().strip()]
                finally: connection.close()
            except Exception as exc:
                setup.destroy()
                messagebox.showerror("SQL_GL-01", str(exc), parent=root)
                return
            if not rows:
                setup.destroy()
                messagebox.showinfo("SQL_GL-01", "ไม่พบข้อมูลใบสำคัญในช่วงวันที่ตรวจสอบที่เลือก")
                return
            setup.destroy(); report=tk.Toplevel(root); report.title("SQL_GL-01 | ข้อมูลใบสำคัญ"); report.state("zoomed"); report.configure(bg="#f3f7fb")
            body=tk.Frame(report,bg="#f3f7fb",padx=28,pady=24); body.pack(fill="both",expand=True)
            head=tk.Frame(body,bg="#12355b",padx=22,pady=16); head.pack(fill="x")
            tk.Label(head,text="SQL_GL-01 | ข้อมูลใบสำคัญเพื่อการตรวจสอบ",bg="#12355b",fg="white",font=("Segoe UI",20,"bold")).pack(anchor="w")
            tk.Label(head,text="Confidence 95%% • Minimum %d • Mode %s • %s"%(min_count,mode.get(),audit_period.get("display","")),bg="#12355b",fg="#d7e8fa").pack(anchor="w")
            toolbar=tk.Frame(body,bg="#f3f7fb"); toolbar.pack(fill="x",pady=12)
            def export_excel():
                from tkinter import filedialog
                from openpyxl import Workbook
                path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_GL-01_AuditSample.xlsx")
                if not path:return
                book=Workbook(); sheet=book.active; sheet.title="SQL_GL-01"
                sheet.append(["SQL_GL-01 สุ่มเลขที่ใบสำคัญ", "95% CI", "ขั้นต่ำ %d"%min_count])
                sheet.append(["ประเภท","เลขที่ใบสำคัญ","วันที่","ประชากร","จำนวนสุ่ม","ลำดับ","รหัสบัญชี","ชื่อบัญชี","หมวด","คำอธิบาย","เดบิต","เครดิต","ผู้บันทึก","อ้างอิง"])
                for row in rows: sheet.append(list(row))
                sheet.freeze_panes="A3"; sheet.auto_filter.ref="A2:N%d"%sheet.max_row; book.save(path)
            def export_pdf():
                from tkinter import filedialog
                from reportlab.lib.pagesizes import landscape,A3
                from reportlab.platypus import SimpleDocTemplate,Table,TableStyle
                from reportlab.lib import colors
                path=filedialog.asksaveasfilename(defaultextension=".pdf",filetypes=[("PDF","*.pdf")],initialfile="SQL_GL-01_AuditSample.pdf")
                if not path:return
                table=Table([["Type","Voucher","Date","Population","Sample","Rank","Account","Account name","Category","Description","Debit","Credit","User","Reference"]]+[list(r) for r in rows],repeatRows=1)
                table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#8b5a2b")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.25,colors.grey),("FONTSIZE",(0,0),(-1,-1),7)]))
                SimpleDocTemplate(path,pagesize=landscape(A3)).build([table])
            tk.Button(toolbar,text="⇩ Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",font=("Segoe UI",11,"bold"),padx=16,pady=8).pack(side="right",padx=4)
            tk.Button(toolbar,text="⇩ PDF",command=export_pdf,bg="#c65435",fg="white",relief="flat",font=("Segoe UI",11,"bold"),padx=16,pady=8).pack(side="right",padx=4)
            tk.Button(toolbar,text="ตั้งค่าการสุ่ม",command=lambda: open_gl_sampling_report(True),bg="#e5edf5",fg="#36536e",relief="flat",font=("Segoe UI",11,"bold"),padx=14,pady=8).pack(side="left")
            cols=("type","voucher","date","population","sample","rank","account","name","category","desc","debit","credit","user","ref")
            table_wrap=tk.Frame(body,bg="white",highlightbackground="#d9e3ee",highlightthickness=1)
            table_wrap.pack(fill="both",expand=True,pady=(0,12))
            tree=ttk.Treeview(table_wrap,columns=cols,show="headings")
            yscroll=ttk.Scrollbar(table_wrap,orient="vertical",command=tree.yview)
            xscroll=ttk.Scrollbar(table_wrap,orient="horizontal",command=tree.xview)
            tree.configure(yscrollcommand=yscroll.set,xscrollcommand=xscroll.set)
            for key,title in zip(cols,("ประเภท","ใบสำคัญ","วันที่","ประชากร","สุ่ม","ลำดับ","รหัสบัญชี","ชื่อบัญชี","หมวด","คำอธิบาย","เดบิต","เครดิต","ผู้บันทึก","อ้างอิง")):
                widths={"type":80,"voucher":85,"date":95,"population":85,"sample":70,"rank":70,
                        "account":100,"name":120,"category":115,"desc":300,"debit":110,"credit":110,
                        "user":90,"ref":150}
                tree.heading(key,text=title); tree.column(key,width=widths[key],anchor="center",stretch=False)
            def show_rows(items):
                tree.delete(*tree.get_children())
                for row in items: tree.insert("","end",values=list(row))
                result_text.set("แสดง %d รายการ" % len(items))
            result_text=tk.StringVar(value="แสดงข้อมูลทั้งหมด %d รายการ" % len(rows))
            def sample_rows():
                import random
                category_key = category.get()
                sampled_categories = getattr(root, "gl_sampled_categories", set())
                if category_key in sampled_categories:
                    if not messagebox.askyesno(
                        "ยืนยันการสุ่มใหม่",
                        "หมวด '%s' เคยสุ่มแล้ว ต้องการสุ่มใหม่หรือไม่?" % category_key,
                        parent=report,
                    ):
                        return
                groups={}
                for row in rows: groups.setdefault(str(row[0]) if mode.get()=="BY_TYPE" else "ALL",[]).append(row)
                sampled=[]
                for group in groups.values(): sampled.extend(random.sample(group, min(min_count, len(group))))
                sampled_categories.add(category_key)
                root.gl_sampled_categories = sampled_categories
                show_rows(sampled)
                result_text.set("สุ่มได้ %d รายการ ตาม Confidence 95%% และขั้นต่ำ %d" % (len(sampled),min_count))
            tk.Button(toolbar,text="สุ่มตามเงื่อนไข",command=sample_rows,bg="#1677b8",fg="white",relief="flat",font=("Segoe UI",11,"bold"),padx=16,pady=8).pack(side="left")
            show_rows(rows)
            tree.grid(row=0,column=0,sticky="nsew")
            yscroll.grid(row=0,column=1,sticky="ns")
            xscroll.grid(row=1,column=0,sticky="ew")
            table_wrap.grid_rowconfigure(0,weight=1); table_wrap.grid_columnconfigure(0,weight=1)
            ttk.Label(body,textvariable=result_text,font=("Segoe UI",11,"bold")).pack(anchor="e")
        ttk.Button(panel,text="ตรวจสอบ",command=generate).grid(row=6,column=0,pady=8)
        ttk.Button(panel,text="ยกเลิก",command=setup.destroy).grid(row=6,column=1,pady=8)
        if not show_setup:
            generate()

    def open_member_detail_report(host=None):
        dialog=tk.Toplevel(root); dialog.title("SQL_MEM-02 | ค้นหาสมาชิก"); dialog.transient(root); dialog.grab_set()
        panel=ttk.Frame(dialog,padding=20); panel.grid(); key=tk.StringVar()
        ttk.Label(panel,text="รหัสสมาชิก หรือชื่อสมาชิก").grid(row=0,column=0,sticky="w")
        ttk.Entry(panel,textvariable=key,width=35).grid(row=1,column=0,pady=8)
        def run():
            try:
                values=form_args(); validate_connection_values(values); con=connect(values)
                try:
                    cur=con.cursor(); member=cur.execute("SELECT TOP 1 MAST_MEMB_NO,CONCAT(LTRIM(RTRIM(MAST_NAME)),' ',LTRIM(RTRIM(MAST_FNAME))) FROM FLOMMAST WHERE CAST(MAST_MEMB_NO AS VARCHAR(20)) LIKE ? OR CONCAT(MAST_NAME,' ',MAST_FNAME) LIKE ? ORDER BY MAST_MEMB_NO",("%"+key.get().strip()+"%","%"+key.get().strip()+"%")).fetchone()
                    if not member: raise ValueError("ไม่พบสมาชิก")
                    shares=cur.execute("SELECT H.STMN_DATE,ISNULL(D.STMN_PERD,0),H.STMN_CODE,ISNULL(D.STMN_AMT1,0),H.STMN_DOC_NO,H.STMN_IS_CANCEL FROM FLOMSTMN_H H LEFT JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID WHERE CAST(H.STMN_MEMB_NO AS VARCHAR(20))=? AND H.STMN_DATE BETWEEN ? AND ? ORDER BY H.STMN_DATE,H.STMN_ID",(str(member[0]),audit_period["start_ad"],audit_period["end_ad"])).fetchall()
                    guar=cur.execute("SELECT CONCAT_WS('-',P.PROM_LOAN_TYPE,RIGHT('00000'+CAST(P.PROM_NO AS VARCHAR(10)),5),P.PROM_YY),CONCAT(LTRIM(RTRIM(B.MAST_NAME)),' ',LTRIM(RTRIM(B.MAST_FNAME))),P.PROM_LOAN_AMT,ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0),G.GUAR_GUAR_AMT FROM FLOMGUAR G JOIN FLOMPROM P ON G.GUAR_PROM_TYPE=P.PROM_LOAN_TYPE AND G.GUAR_PROM_YY=P.PROM_YY AND G.GUAR_PROM_NO=P.PROM_NO AND G.GUAR_PROM_BRH=P.PROM_LOAN_BRH LEFT JOIN FLOMMAST B ON P.PROM_MEMB_NO=B.MAST_MEMB_NO WHERE CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20))=? AND P.PROM_LOAN_YMD BETWEEN ? AND ? AND ISNULL(P.PROM_IS_CANCEL,'')<>'1' AND ISNULL(P.PROM_LOAN_AMT,0)>ISNULL(P.PROM_PAID_AMT,0)",(str(member[0]),audit_period["start_ad"],audit_period["end_ad"])).fetchall()
                finally: con.close()
            except Exception as exc: messagebox.showerror("SQL_MEM-02",str(exc),parent=dialog); return
            dialog.destroy(); win=tk.Toplevel(root); win.title("SQL_MEM-02 | การค้ำประกันเงินกู้"); win.state("zoomed")
            body=ttk.Frame(win,padding=24); body.pack(fill="both",expand=True)
            ttk.Label(body,text="SQL_MEM-02 | %s - %s"%(member[0],member[1]),font=("Segoe UI",18,"bold")).pack(anchor="w")
            ttk.Label(body,text="จำนวนงวดหุ้น %d งวด | สัญญาที่ค้ำประกัน %d สัญญา"%(len([r for r in shares if str(r[2]) in ('2','3','4')]),len(guar)),font=("Segoe UI",11,"bold")).pack(anchor="w",pady=8)
            for title,data,cols in (("รายการงวดหุ้น",shares,("วันที่","งวด","รหัส","จำนวนเงิน","ใบเสร็จ","ยกเลิก")),("รายละเอียดสัญญาค้ำประกัน",guar,("เลขที่สัญญา","ชื่อผู้กู้","เงินกู้","คงเหลือ","วงเงินค้ำ"))):
                ttk.Label(body,text=title,font=("Segoe UI",12,"bold")).pack(anchor="w",pady=(10,3)); tree=ttk.Treeview(body,columns=tuple(str(i) for i in range(len(cols))),show="headings",height=7)
                for i,name in enumerate(cols): tree.heading(i,text=name); tree.column(i,width=170,anchor="center")
                for row in data: tree.insert("","end",values=list(row))
                tree.pack(fill="x")
        ttk.Button(panel,text="ค้นหา",command=run).grid(row=2,column=0,sticky="e")

    def open_member_detail_report(host=None):
        """SQL_MEM-02 overview: all members, filter in the grid (no required search)."""
        try:
            values=form_args(); validate_connection_values(values); con=connect(values)
            try:
                sql="""SELECT TOP 2000 M.MAST_MEMB_NO,CONCAT(LTRIM(RTRIM(M.MAST_NAME)),' ',LTRIM(RTRIM(M.MAST_FNAME))),ISNULL(S.installments,0),ISNULL(S.share_amount,0),ISNULL(G.guarantees,0),ISNULL(G.principal_balance,0),ISNULL(L.loans,0) FROM FLOMMAST M LEFT JOIN (SELECT H.STMN_MEMB_NO,COUNT(DISTINCT D.STMN_PERD) installments,SUM(CASE WHEN H.STMN_CODE IN ('2','3','4') AND ISNULL(H.STMN_IS_CANCEL,'')<>'1' THEN ISNULL(D.STMN_AMT1,0) ELSE 0 END) share_amount FROM FLOMSTMN_H H LEFT JOIN FLOMSTMN_D D ON H.STMN_ID=D.STMN_ID WHERE H.STMN_DATE BETWEEN ? AND ? GROUP BY H.STMN_MEMB_NO) S ON CAST(M.MAST_MEMB_NO AS VARCHAR(20))=CAST(S.STMN_MEMB_NO AS VARCHAR(20)) LEFT JOIN (SELECT Q.GUAR_GUAR_MEMBNO,COUNT(*) guarantees,SUM(Q.principal_balance) principal_balance FROM (SELECT DISTINCT G.GUAR_GUAR_MEMBNO,CAST(G.GUAR_PROM_TYPE AS VARCHAR(20)) prom_type,CAST(G.GUAR_PROM_YY AS VARCHAR(20)) prom_yy,CAST(G.GUAR_PROM_NO AS VARCHAR(20)) prom_no,CAST(G.GUAR_PROM_BRH AS VARCHAR(20)) prom_brh,ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0) principal_balance FROM FLOMGUAR G JOIN FLOMPROM P ON G.GUAR_PROM_TYPE=P.PROM_LOAN_TYPE AND G.GUAR_PROM_YY=P.PROM_YY AND G.GUAR_PROM_NO=P.PROM_NO AND G.GUAR_PROM_BRH=P.PROM_LOAN_BRH WHERE ISNULL(P.PROM_IS_CANCEL,'')<>'1' AND ISNULL(P.PROM_LOAN_AMT,0)>ISNULL(P.PROM_PAID_AMT,0)) Q GROUP BY Q.GUAR_GUAR_MEMBNO) G ON CAST(M.MAST_MEMB_NO AS VARCHAR(20))=CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20)) LEFT JOIN (SELECT PROM_MEMB_NO,COUNT(*) loans FROM FLOMPROM WHERE ISNULL(PROM_IS_CANCEL,'')<>'1' GROUP BY PROM_MEMB_NO) L ON CAST(M.MAST_MEMB_NO AS VARCHAR(20))=CAST(L.PROM_MEMB_NO AS VARCHAR(20)) ORDER BY M.MAST_MEMB_NO"""
                rows=con.cursor().execute(sql,(audit_period["start_ad"],audit_period["end_ad"])).fetchall()
            finally: con.close()
        except Exception as exc: messagebox.showerror("SQL_MEM-02",str(exc)); return
        if host is None:
            win=tk.Toplevel(root); win.title("SQL_MEM-02 | การค้ำประกันเงินกู้"); win.state("zoomed")
            body=tk.Frame(win,bg="#f3f7fb",padx=30,pady=24); body.pack(fill="both",expand=True)
        else:
            for child in host.winfo_children(): child.destroy()
            win=root; body=host
        header=tk.Frame(body,bg="#12355b",padx=24,pady=18); header.pack(fill="x")
        tk.Label(header,text="SQL_MEM-02  |  การค้ำประกันเงินกู้",bg="#12355b",fg="white",font=("Segoe UI",21,"bold")).pack(anchor="w")
        tk.Label(header,text="ค้นหาและตรวจสอบข้อมูลผู้ค้ำประกันและภาระเงินกู้",bg="#12355b",fg="#d7e8fa",font=("Segoe UI",11)).pack(anchor="w",pady=(5,0))
        bar=tk.Frame(body,bg="#f3f7fb"); bar.pack(fill="x",pady=14)
        search=tk.StringVar()
        guarantee_field=tk.StringVar(value="จำนวนสัญญาที่ค้ำ")
        op=tk.StringVar(value="มากกว่า")
        amount=tk.StringVar()
        outstanding_status=tk.StringVar(value="ทั้งหมด")
        tk.Label(bar,text="ค้นหาสมาชิก",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left",padx=(0,8))
        ttk.Entry(bar,textvariable=search,width=28).pack(side="left")
        tk.Label(bar,text="  เงื่อนไขการค้ำ",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left")
        ttk.Combobox(bar,textvariable=guarantee_field,values=("จำนวนสัญญาที่ค้ำ","เงินต้นคงเหลือที่ค้ำ"),state="readonly",width=20).pack(side="left",padx=6)
        ttk.Combobox(bar,textvariable=op,values=("มากกว่า","น้อยกว่า","เท่ากับ"),state="readonly",width=10).pack(side="left",padx=6)
        ttk.Entry(bar,textvariable=amount,width=14).pack(side="left")
        tk.Label(bar,text="  สัญญาที่ค้ำคงเหลือ",bg="#f3f7fb",font=("Segoe UI",11,"bold")).pack(side="left")
        ttk.Combobox(bar,textvariable=outstanding_status,values=("ทั้งหมด","สัญญาที่ค้ำคงเหลือ = 0","สัญญาที่ค้ำคงเหลือ <> 0"),state="readonly",width=22).pack(side="left",padx=6)
        cols=("member","name","periods","shares","guarantees","balance","loan_status")
        table_wrap=tk.Frame(body,bg="white",highlightbackground="#d9e3ee",highlightthickness=1)
        table_wrap.pack(fill="both",expand=True)
        tree=ttk.Treeview(table_wrap,columns=cols,show="headings")
        for k,t in zip(cols,("รหัสสมาชิก","ชื่อ-สกุล","งวดหุ้น","เงินหุ้น","สัญญาค้ำ","เงินต้นคงเหลือ","การกู้เงิน")): tree.heading(k,text=t); tree.column(k,width=170,anchor="center")
        yscroll=ttk.Scrollbar(table_wrap,orient="vertical",command=tree.yview)
        xscroll=ttk.Scrollbar(table_wrap,orient="horizontal",command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set,xscrollcommand=xscroll.set)
        tree.grid(row=0,column=0,sticky="nsew")
        yscroll.grid(row=0,column=1,sticky="ns")
        xscroll.grid(row=1,column=0,sticky="ew")
        table_wrap.grid_rowconfigure(0,weight=1); table_wrap.grid_columnconfigure(0,weight=1); visible=[]
        def export_excel():
            from tkinter import filedialog
            from openpyxl import Workbook
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_MEM-02.xlsx")
            if not path:return
            book=Workbook(); sheet=book.active; sheet.title="SQL_MEM-02"
            sheet.append(["รหัสสมาชิก","ชื่อ-สกุล","งวดหุ้น","เงินหุ้น","สัญญาค้ำ","เงินต้นคงเหลือ","จำนวนสัญญากู้"])
            for r in visible: sheet.append(list(r))
            sheet.freeze_panes="A2"; sheet.auto_filter.ref=sheet.dimensions; book.save(path)
        def export_guarantee_contracts():
            """Export active contracts guaranteed by the members in the filtered grid."""
            from tkinter import filedialog
            from openpyxl import Workbook
            member_ids=[str(r[0]) for r in visible]
            if not member_ids:
                messagebox.showinfo("SQL_MEM-02","ไม่พบสมาชิกตามเงื่อนไขที่เลือก จึงไม่มีสัญญาที่ค้ำให้ส่งออก",parent=win)
                return
            try:
                placeholders=",".join("?" for _ in member_ids)
                outstanding_clause=""
                if outstanding_status.get()=="สัญญาที่ค้ำคงเหลือ = 0":
                    outstanding_clause=" AND ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0)=0"
                elif outstanding_status.get()=="สัญญาที่ค้ำคงเหลือ <> 0":
                    outstanding_clause=" AND ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0)<>0"
                sql="""SELECT
                    CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20)) AS guarantor_member_no,
                    CONCAT(LTRIM(RTRIM(GM.MAST_NAME)),' ',LTRIM(RTRIM(GM.MAST_FNAME))) AS guarantor_name,
                    CONCAT_WS('-',P.PROM_LOAN_TYPE,RIGHT('00000'+CAST(P.PROM_NO AS VARCHAR(10)),5),P.PROM_YY) AS contract_no,
                    CONCAT(LTRIM(RTRIM(B.MAST_NAME)),' ',LTRIM(RTRIM(B.MAST_FNAME))) AS borrower_name,
                    ISNULL(P.PROM_LOAN_AMT,0) AS loan_amount,
                    ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0) AS outstanding_balance,
                    P.PROM_LOAN_YMD AS contract_date
                    FROM FLOMGUAR G
                    JOIN FLOMPROM P ON G.GUAR_PROM_TYPE=P.PROM_LOAN_TYPE
                        AND G.GUAR_PROM_YY=P.PROM_YY AND G.GUAR_PROM_NO=P.PROM_NO
                        AND G.GUAR_PROM_BRH=P.PROM_LOAN_BRH
                    LEFT JOIN FLOMMAST GM ON G.GUAR_GUAR_MEMBNO=GM.MAST_MEMB_NO
                    LEFT JOIN FLOMMAST B ON P.PROM_MEMB_NO=B.MAST_MEMB_NO
                    WHERE CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20)) IN ("""+placeholders+""")
                        AND ISNULL(P.PROM_IS_CANCEL,'')<>'1'"""+outstanding_clause+"""
                    ORDER BY G.GUAR_GUAR_MEMBNO,P.PROM_LOAN_TYPE,P.PROM_NO"""
                con=connect(form_args())
                try:
                    contracts=con.cursor().execute(sql,member_ids).fetchall()
                finally:
                    con.close()
            except Exception as exc:
                messagebox.showerror("SQL_MEM-02",str(exc),parent=win)
                return
            if not contracts:
                messagebox.showinfo("SQL_MEM-02","ไม่พบสัญญาที่ค้ำของสมาชิกตามเงื่อนไขที่เลือก",parent=win)
                return
            path=filedialog.asksaveasfilename(defaultextension=".xlsx",filetypes=[("Excel","*.xlsx")],initialfile="SQL_MEM-02_สัญญาที่ค้ำ.xlsx")
            if not path:
                return
            book=Workbook(); sheet=book.active; sheet.title="สัญญาที่ค้ำ"
            sheet.append(["SQL_MEM-02 สัญญาที่ค้ำประกัน"])
            sheet.append(["รหัสผู้ค้ำ","ชื่อผู้ค้ำ","เลขที่สัญญา","ชื่อผู้กู้","จำนวนเงินกู้","จำนวนเงินกู้คงเหลือ","วันที่ทำสัญญา"])
            for contract in contracts:
                sheet.append(list(contract))
            sheet.freeze_panes="A3"; sheet.auto_filter.ref="A2:G%d" % sheet.max_row
            for column,width in zip(("A","B","C","D","E","F","G"),(18,28,24,28,18,22,18)):
                sheet.column_dimensions[column].width=width
            for row in range(3,sheet.max_row+1):
                sheet.cell(row,5).number_format='#,##0.00'
                sheet.cell(row,6).number_format='#,##0.00'
            book.save(path)
        def export_pdf():
            from tkinter import filedialog
            from reportlab.lib.pagesizes import landscape,A4
            from reportlab.platypus import SimpleDocTemplate,Table
            path=filedialog.asksaveasfilename(defaultextension=".pdf",filetypes=[("PDF","*.pdf")],initialfile="SQL_MEM-02.pdf")
            if path: SimpleDocTemplate(path,pagesize=landscape(A4)).build([Table([["Member","Name","Periods","Shares","Guarantees","Balance","Loans"]]+[list(r) for r in visible])])
        actions=tk.Frame(body,bg="#f3f7fb"); actions.pack(fill="x",pady=(12,0))
        tk.Button(actions,text="ส่งออกแบบละเอียด",command=export_guarantee_contracts,bg="#3867a8",fg="white",relief="flat",cursor="hand2",font=("Leelawadee UI",10,"bold"),padx=16,pady=8).pack(side="right",padx=(8,0))
        tk.Button(actions,text="ส่งออก Excel",command=export_excel,bg="#16846b",fg="white",relief="flat",cursor="hand2",font=("Leelawadee UI",10,"bold"),padx=16,pady=8).pack(side="right",padx=(8,0))
        tk.Button(actions,text="ส่งออก PDF",command=export_pdf,bg="#c65435",fg="white",relief="flat",cursor="hand2",font=("Leelawadee UI",10,"bold"),padx=16,pady=8).pack(side="right")
        tk.Label(body,text="ดับเบิลคลิกแถวเพื่อดูรายละเอียดสัญญาที่ค้ำประกัน",bg="#f3f7fb",fg="#587088",font=("Segoe UI",10)).pack(anchor="w",pady=(8,0))
        def refresh(*_):
            term=search.get().casefold()
            try: value=float(amount.get().replace(',','')) if amount.get().strip() else None
            except ValueError: value=None
            tree.delete(*tree.get_children()); visible[:]=[]
            for r in rows:
                guarantee_value = float(r[4] or 0) if guarantee_field.get()=="จำนวนสัญญาที่ค้ำ" else float(r[5] or 0)
                matches=value is None or (op.get()=="มากกว่า" and guarantee_value>value) or (op.get()=="น้อยกว่า" and guarantee_value<value) or (op.get()=="เท่ากับ" and guarantee_value==value)
                if outstanding_status.get()=="สัญญาที่ค้ำคงเหลือ = 0":
                    matches = matches and float(r[5] or 0)==0
                elif outstanding_status.get()=="สัญญาที่ค้ำคงเหลือ <> 0":
                    matches = matches and float(r[5] or 0)!=0
                if matches and (not term or term in (str(r[0])+" "+str(r[1])).casefold()): visible.append(r); tree.insert("","end",values=(r[0],r[1],r[2],f"{r[3]:,.2f}",r[4],f"{r[5]:,.2f}","มีการกู้ (%d สัญญา)"%r[6] if r[6] else "ไม่มีการกู้"))
        def show_details(_event=None):
            selected=tree.selection()
            if not selected:return
            member=str(tree.item(selected[0],"values")[0])
            try:
                con=connect(form_args())
                try:
                    rows=con.cursor().execute("SELECT CONCAT_WS('-',P.PROM_LOAN_TYPE,RIGHT('00000'+CAST(P.PROM_NO AS VARCHAR(10)),5),P.PROM_YY),CONCAT(LTRIM(RTRIM(B.MAST_NAME)),' ',LTRIM(RTRIM(B.MAST_FNAME))),P.PROM_LOAN_AMT,ISNULL(P.PROM_LOAN_AMT,0)-ISNULL(P.PROM_PAID_AMT,0),G.GUAR_GUAR_AMT FROM FLOMGUAR G JOIN FLOMPROM P ON G.GUAR_PROM_TYPE=P.PROM_LOAN_TYPE AND G.GUAR_PROM_YY=P.PROM_YY AND G.GUAR_PROM_NO=P.PROM_NO AND G.GUAR_PROM_BRH=P.PROM_LOAN_BRH LEFT JOIN FLOMMAST B ON P.PROM_MEMB_NO=B.MAST_MEMB_NO WHERE CAST(G.GUAR_GUAR_MEMBNO AS VARCHAR(20))=? AND ISNULL(P.PROM_LOAN_AMT,0)>ISNULL(P.PROM_PAID_AMT,0)",(member,)).fetchall()
                finally: con.close()
            except Exception as exc: messagebox.showerror("SQL_MEM-02",str(exc)); return
            detail=tk.Toplevel(win); detail.title("รายละเอียดสัญญาค้ำประกัน"); grid=ttk.Treeview(detail,columns=("contract","borrower","loan","balance","guarantee"),show="headings")
            for key,title in zip(("contract","borrower","loan","balance","guarantee"),("เลขที่สัญญา","ชื่อผู้กู้","จำนวนเงินกู้","คงเหลือ","วงเงินค้ำ")): grid.heading(key,text=title); grid.column(key,width=170,anchor="center")
            for r in rows:grid.insert("","end",values=list(r))
            grid.pack(fill="both",expand=True,padx=16,pady=16)
        tree.bind("<Double-1>",show_details)
        search.trace_add("write",refresh); guarantee_field.trace_add("write",refresh); op.trace_add("write",refresh); amount.trace_add("write",refresh); outstanding_status.trace_add("write",refresh); refresh()

    menubar = tk.Menu(root)
    loan_menu = tk.Menu(menubar, tearoff=False)
    loan_menu.add_command(
        label="ตรวจสอบโปรแกรมสมาชิกและหุ้น",
        command=lambda: run_loan_module("โปรแกรมสมาชิกและหุ้น", ["MBMEMBMASTER"]),
    )
    loan_menu.add_command(
        label="ตรวจสอบโปรแกรมเงินให้กู้",
        command=lambda: run_loan_module("โปรแกรมเงินให้กู้", ["LNCONTMASTER"]),
    )
    menubar.add_cascade(label="ฐานข้อมูล LOAN", menu=loan_menu)
    root.configure(menu=menubar)
    # The connection/start page intentionally has no menu bar.  The report
    # dashboard installs its own navigation menu after a database is selected.
    root.configure(menu="")
    root.grid_columnconfigure(0, weight=1)
    root.grid_rowconfigure(2, weight=1)
    hero = tk.Frame(root, bg="#12355b", padx=42, pady=28)
    hero.grid(row=0, column=0, sticky="ew")
    if root.brand_image:
        tk.Label(hero, image=root.brand_image, bg="#12355b").pack(side="right", padx=(24, 0))
    tk.Label(hero, text="ระบบตรวจสอบข้อมูลสหกรณ์", bg="#12355b", fg="white",
             font=("Segoe UI", 25, "bold")).pack(anchor="w")
    tk.Label(hero, text="เริ่มต้นด้วยการเลือกโปรไฟล์ฐานข้อมูล แล้วทดสอบการเชื่อมต่อก่อนเข้าสู่เมนูตรวจสอบ",
             bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(6, 0))
    tk.Button(root, text="✕  ปิดโปรแกรม", command=root.destroy, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Segoe UI", 10, "bold"), padx=12, pady=7).place(relx=0.985, rely=0.02, anchor="ne")
    # Keep a compact visual legend on the entry screen.  It sets the expected
    # audit flow before a user enters credentials or changes any filters.
    audit_legend = tk.Frame(root, bg="#E7EEF5", padx=42, pady=9)
    audit_legend.grid(row=1, column=0, sticky="ew")
    tk.Label(audit_legend, text="01  CONNECT", bg="#E7EEF5", fg=palette["primary"], font=("Segoe UI", 9, "bold")).pack(side="left")
    tk.Label(audit_legend, text="   ›   02  SET AUDIT PERIOD   ›   03  REVIEW EXCEPTIONS   ›   04  EXPORT EVIDENCE", bg="#E7EEF5", fg=palette["muted"], font=("Segoe UI", 9, "bold")).pack(side="left")
    frame = ttk.Frame(root, padding=(42, 28))
    frame.grid(row=2, column=0, sticky="nsew")
    frame.grid_anchor("center")
    ttk.Label(frame, text="การเชื่อมต่อฐานข้อมูล", font=("Segoe UI", 17, "bold")).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 3))
    ttk.Label(frame, text="กรอกข้อมูลครั้งแรก หรือเลือกโปรไฟล์ที่บันทึกไว้ทางด้านขวา",
              foreground="#587088").grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 14))

    profile_name = tk.StringVar()
    description = tk.StringVar()
    server = tk.StringVar()
    database = tk.StringVar(value="LOAN")
    schema = tk.StringVar(value="dbo")
    driver = tk.StringVar(value="ODBC Driver 17 for SQL Server")
    username = tk.StringVar()
    password = tk.StringVar()
    trusted = tk.BooleanVar(value=True)
    status = tk.StringVar(value="กรอกข้อมูล แล้วกด “ทดสอบการเชื่อมต่อ”")

    def add_clipboard_menu(widget):
        """Add an explicit mouse menu; standard Ctrl+C/Ctrl+V continues to work."""
        menu = tk.Menu(root, tearoff=False)
        menu.add_command(label="ตัด", command=lambda: widget.event_generate("<<Cut>>"))
        menu.add_command(label="คัดลอก", command=lambda: widget.event_generate("<<Copy>>"))
        menu.add_command(label="วาง", command=lambda: widget.event_generate("<<Paste>>"))
        menu.add_separator()
        menu.add_command(label="เลือกทั้งหมด", command=lambda: (widget.focus_set(), widget.selection_range(0, "end")))

        def show_menu(event):
            if str(widget.cget("state")) != "disabled":
                menu.tk_popup(event.x_root, event.y_root)
            return "break"
        widget.bind("<Button-3>", show_menu)

    fields = [
        ("ชื่อโปรไฟล์", profile_name), ("คำอธิบาย", description),
        ("SQL Server", server), ("ฐานข้อมูล", database),
        ("Schema", schema), ("ODBC Driver", driver), ("ชื่อผู้ใช้ SQL", username),
    ]
    entries = {}
    database_box = None
    for row, (label, variable) in enumerate(fields, start=2):
        ttk.Label(frame, text=label + ":").grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        if label == "ฐานข้อมูล":
            entry = ttk.Combobox(frame, textvariable=variable, values=("LOAN",), width=41)
            database_box = entry
        else:
            entry = ttk.Entry(frame, textvariable=variable, width=44)
        entry.grid(row=row, column=1, sticky="ew", pady=4)
        add_clipboard_menu(entry)
        entries[label] = entry
    password_row = len(fields) + 2
    ttk.Label(frame, text="รหัสผ่าน SQL:").grid(row=password_row, column=0, sticky="w", padx=(0, 10), pady=4)
    password_entry = ttk.Entry(frame, textvariable=password, show="*", width=44)
    password_entry.grid(row=password_row, column=1, sticky="ew", pady=4)
    add_clipboard_menu(password_entry)
    trusted_box = ttk.Checkbutton(frame, text="ใช้ Windows Authentication", variable=trusted)
    trusted_box.grid(row=password_row + 1, column=1, sticky="w", pady=(3, 10))

    def update_auth_state(*_):
        state = "disabled" if trusted.get() else "normal"
        entries["ชื่อผู้ใช้ SQL"].configure(state=state)
        password_entry.configure(state=state)

    trusted.trace_add("write", update_auth_state)
    update_auth_state()

    def form_args(include_password=True):
        return SimpleNamespace(
            server=server.get().strip(), database=database.get().strip(),
            username=username.get().strip(), password=password.get() if include_password else None,
            driver=driver.get().strip(), trusted_connection=trusted.get(),
            schema=schema.get().strip() or "dbo", timeout=10,
            profile_name=profile_name.get().strip(), description=description.get().strip(),
            profiles_file=profiles_file,
        )

    def validate_connection_values(values):
        if not values.server or not values.database:
            raise ValueError("กรุณากรอก SQL Server และฐานข้อมูล")
        if not values.trusted_connection and (not values.username or not values.password):
            raise ValueError("กรุณากรอกชื่อผู้ใช้และรหัสผ่าน SQL")

    def discover_databases():
        """Populate the database picker through the user's own SQL Server credentials."""
        values = form_args()
        try:
            if not values.server:
                raise ValueError("กรุณากรอก SQL Server ก่อนค้นหาฐานข้อมูล")
            if not values.trusted_connection and (not values.username or not values.password):
                raise ValueError("กรุณากรอกชื่อผู้ใช้และรหัสผ่าน SQL ก่อนค้นหาฐานข้อมูล")
            status.set("กำลังค้นหารายชื่อฐานข้อมูล...")
            root.update_idletasks()
            connection = connect(values)
            try:
                rows = connection.cursor().execute(
                    "SELECT name FROM sys.databases WHERE state_desc = 'ONLINE' ORDER BY name"
                ).fetchall()
            finally:
                connection.close()
            names = [row[0] for row in rows]
            database_box.configure(values=names)
            if database.get() not in names:
                database.set(names[0] if names else "")
            status.set("พบฐานข้อมูล %d ฐานข้อมูล — เลือกจากรายการได้" % len(names))
        except Exception as exc:
            status.set("ค้นหาฐานข้อมูลไม่สำเร็จ")
            messagebox.showerror("ค้นหาฐานข้อมูลไม่สำเร็จ", str(exc))

    def test_connection():
        values = form_args()
        try:
            validate_connection_values(values)
            status.set("กำลังทดสอบการเชื่อมต่อ...")
            root.update_idletasks()
            connection = connect(values)
            try:
                connection.cursor().execute("SELECT 1").fetchone()
            finally:
                connection.close()
            status.set("เชื่อมต่อสำเร็จ")
            messagebox.showinfo("สำเร็จ", "เชื่อมต่อ SQL Server สำเร็จ")
        except Exception as exc:
            status.set("เชื่อมต่อไม่สำเร็จ")
            messagebox.showerror("เชื่อมต่อไม่สำเร็จ", str(exc))

    selected_profile = tk.StringVar()
    def refresh_profile_history():
        names = [item.get("name", "") for item in load_profiles(profiles_file)["server_profiles"]]
        profile_picker.configure(values=names)
        if selected_profile.get() not in names:
            selected_profile.set("")

    def load_selected_profile(_event=None):
        item = profile_by_name(load_profiles(profiles_file), selected_profile.get())
        if not item:
            return
        profile_name.set(item.get("name", "")); description.set(item.get("description", ""))
        server.set(item.get("server", "")); database.set(item.get("database", ""))
        schema.set(item.get("schema", "dbo")); driver.set(item.get("driver", "ODBC Driver 17 for SQL Server"))
        username.set(item.get("username", "")); trusted.set(bool(item.get("trusted_connection")))
        password.set("")
        status.set("โหลดประวัติแล้ว — รหัสผ่านไม่ได้ถูกบันทึก")

    def delete_selected_profile():
        name = selected_profile.get()
        if not name:
            messagebox.showwarning("ประวัติการเชื่อมต่อ", "กรุณาเลือกประวัติที่ต้องการลบ")
            return
        if not messagebox.askyesno("ยืนยันการลบ", "ลบประวัติ “%s” ใช่หรือไม่?" % name):
            return
        profiles = load_profiles(profiles_file); item = profile_by_name(profiles, name)
        if item:
            profiles["server_profiles"].remove(item); save_profiles(profiles_file, profiles)
        selected_profile.set(""); refresh_profile_history(); status.set("ลบประวัติการเชื่อมต่อแล้ว")

    ttk.Button(frame, text="ค้นหาฐานข้อมูล", command=discover_databases).grid(
        row=5, column=2, padx=(8, 0), pady=4)

    audit_period = {}

    def show_period_setup():
        """Collect a Buddhist-era period before the user can choose a LOAN module."""
        hero.destroy()
        audit_legend.destroy()
        frame.destroy()
        root.configure(menu="")
        root.title("กำหนดช่วงตรวจสอบ - " + database.get().strip().upper())
        period_page = tk.Frame(root, bg="#f3f7fb", padx=80, pady=70)
        period_page.pack(fill="both", expand=True)
        root.after_idle(lambda: footer.lift())
        period_content = tk.Frame(period_page, bg="#f3f7fb")
        period_content.place(relx=0.5, rely=0.5, anchor="center")
        tk.Label(period_content, text="กำหนดช่วงตรวจสอบ", bg="#f3f7fb", fg="#163e66",
                 font=("Segoe UI", 25, "bold")).pack(anchor="center")
        tk.Label(period_content, text="กรอกวันที่เป็น พ.ศ. ระบบจะแปลงเป็น ค.ศ. (YYYYMMDD) สำหรับฐานข้อมูลดิบอัตโนมัติ",
                 bg="#f3f7fb", fg="#587088", font=("Segoe UI", 12)).pack(anchor="center", pady=(6, 32))
        card = tk.Frame(period_content, bg="white", highlightbackground="#d9e3ee", highlightthickness=1, padx=36, pady=30)
        card.pack(anchor="center")
        start_be = tk.StringVar(value="01/10/2568")
        end_be = tk.StringVar(value="30/09/2569")
        for index, (label, variable) in enumerate((("วันเริ่มต้น (พ.ศ.)", start_be), ("วันสิ้นสุด (พ.ศ.)", end_be))):
            tk.Label(card, text=label, bg="white", fg="#23435f", font=("Segoe UI", 12, "bold")).grid(row=index, column=0, sticky="w", pady=8)
            ttk.Entry(card, textvariable=variable, width=24, font=("Segoe UI", 13)).grid(row=index, column=1, padx=(20, 0), pady=8)
        raw_period = tk.StringVar(value="ฐานข้อมูลดิบ: —")
        tk.Label(card, textvariable=raw_period, bg="white", fg="#1677b8", font=("Segoe UI", 11)).grid(row=2, column=0, columnspan=2, sticky="w", pady=(14, 4))

        def parse_be(value):
            parts = value.strip().replace("-", "/").split("/")
            if len(parts) != 3:
                raise ValueError("กรุณากรอกวันที่เป็น วว/ดด/พ.ศ. เช่น 01/10/2568")
            day, month, year_be = (int(part) for part in parts)
            if year_be < 2400:
                raise ValueError("ปีที่กรอกต้องเป็น พ.ศ. เช่น 2568")
            return datetime(year_be - 543, month, day).date()

        def continue_to_modules():
            try:
                start_date = parse_be(start_be.get())
                end_date = parse_be(end_be.get())
                if end_date < start_date:
                    raise ValueError("วันสิ้นสุดต้องไม่ก่อนวันเริ่มต้น")
                audit_period.update({
                    "start_ad": start_date.strftime("%Y%m%d"), "end_ad": end_date.strftime("%Y%m%d"),
                    "display": f"{start_be.get().strip()} – {end_be.get().strip()} (พ.ศ.)",
                })
                show_loan_program_selector(period_page)
            except ValueError as exc:
                messagebox.showerror("ช่วงตรวจสอบไม่ถูกต้อง", str(exc))

        def preview_raw(*_):
            try:
                start_date = parse_be(start_be.get()); end_date = parse_be(end_be.get())
                raw_period.set(f"ฐานข้อมูลดิบ: {start_date:%Y%m%d} ถึง {end_date:%Y%m%d} (ค.ศ.)")
            except ValueError:
                raw_period.set("ฐานข้อมูลดิบ: กรุณากรอกวันที่ให้ครบถ้วน")
        start_be.trace_add("write", preview_raw); end_be.trace_add("write", preview_raw); preview_raw()
        tk.Button(card, text="เลือกโปรแกรมตรวจสอบ  ›", command=continue_to_modules, bg="#1677b8", fg="white",
                  activebackground="#12669f", relief="flat", cursor="hand2", font=("Segoe UI", 14, "bold"), padx=24, pady=12).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(22, 0))

    def show_loan_program_selector(previous_page=None):
        """Show the module dashboard for the selected supported database."""
        database_name = database.get().strip().upper()
        if database_name not in ("LOAN", "SAVING", "GLCOOP"):
            messagebox.showerror("ไม่รองรับฐานข้อมูล", "โปรแกรมรองรับเมนูสำหรับฐานข้อมูล LOAN, SAVING และ GLCOOP")
            return
        # This is a page transition, not a pop-up: connection fields disappear.
        previous = previous_page or frame
        if previous.winfo_exists():
            previous.destroy()
        dashboard_menu = tk.Menu(root)
        if database_name == "LOAN":
            member_menu = tk.Menu(dashboard_menu, tearoff=False)
            member_menu.add_command(label="SQL_MEM-01 รายการเคลื่อนไหวทุนเรือนหุ้น", command=open_share_movement_report)
            member_menu.add_command(label="SQL_MEM-02 การค้ำประกันเงินกู้", command=open_member_detail_report)
            member_menu.add_command(label="SQL_MEM-04 หุ้นรายคนแบบละเอียด", command=open_member_share_detail_report)
            dashboard_menu.add_cascade(label="โปรแกรมสมาชิกและหุ้น", menu=member_menu)
        dashboard_menu.add_command(label="ปิดโปรแกรม", command=root.destroy)
        root.configure(menu=dashboard_menu)
        root.title("เลือกโปรแกรมตรวจสอบ - " + database_name)
        root.configure(bg="#f3f7fb")
        try:
            root.attributes("-fullscreen", True)
        except tk.TclError:
            root.state("zoomed")
        choice_frame = tk.Frame(root, bg="#f3f7fb")
        choice_frame.pack(fill="both", expand=True, padx=90, pady=60)

        # Single-window navigation shell.  Module selection happens in the
        # fixed sidebar; the centre always identifies the active programme.
        choice_frame.pack_forget()
        shell = tk.Frame(root, bg="#f3f7fb")
        shell.pack(fill="both", expand=True)
        root.after_idle(lambda: footer.lift())
        # Keep a non-visible command container for legacy navigation callbacks.
        # It is intentionally never packed: all navigation is in the menu bar.
        sidebar = tk.Frame(shell, bg="#12355b", width=270, padx=18, pady=24)
        sidebar.pack_propagate(False)
        content = tk.Frame(shell, bg="#f3f7fb", padx=42, pady=34)
        content.pack(fill="both", expand=True)
        root.main_content = content

        def switch_database(target_database):
            for item in load_profiles(profiles_file)["server_profiles"]:
                if item.get("database", "").strip().casefold() == target_database.casefold():
                    profile_name.set(item.get("name", "")); description.set(item.get("description", ""))
                    server.set(item.get("server", "")); database.set(item.get("database", ""))
                    schema.set(item.get("schema", "dbo")); driver.set(item.get("driver", "ODBC Driver 17 for SQL Server"))
                    username.set(item.get("username", "")); trusted.set(bool(item.get("trusted_connection")))
                    shell.destroy(); show_loan_program_selector(); return
            messagebox.showwarning("สลับฐานข้อมูล", "ไม่พบโปรไฟล์ %s กรุณาบันทึกโปรไฟล์นี้ก่อน" % target_database, parent=root)

        def change_audit_period():
            dialog = tk.Toplevel(root); dialog.title("เปลี่ยนงวดตรวจสอบ")
            dialog.transient(root); dialog.grab_set(); dialog.configure(bg="#f3f7fb")
            dialog.geometry("480x310"); dialog.resizable(False, False)
            panel = tk.Frame(dialog, bg="#f3f7fb", padx=28, pady=24); panel.pack(fill="both", expand=True)
            head = tk.Frame(panel, bg="#12355b", padx=18, pady=14); head.pack(fill="x")
            tk.Label(head, text="เปลี่ยนงวดตรวจสอบ", bg="#12355b", fg="white", font=("Leelawadee UI", 17, "bold")).pack(anchor="w")
            tk.Label(head, text="ระบุวันเริ่มต้นและวันสิ้นสุดเป็น พ.ศ. (วว/ดด/ปปปป)", bg="#12355b", fg="#d7e8fa", font=("Leelawadee UI", 10)).pack(anchor="w", pady=(4, 0))
            start = tk.StringVar(value=datetime.strptime(audit_period["start_ad"], "%Y%m%d").strftime("%d/%m/") + str(datetime.strptime(audit_period["start_ad"], "%Y%m%d").year + 543))
            end = tk.StringVar(value=datetime.strptime(audit_period["end_ad"], "%Y%m%d").strftime("%d/%m/") + str(datetime.strptime(audit_period["end_ad"], "%Y%m%d").year + 543))
            form = tk.Frame(panel, bg="#f3f7fb"); form.pack(fill="x", pady=18)
            for row, (label, variable) in enumerate((("วันเริ่มต้น", start), ("วันสิ้นสุด", end))):
                tk.Label(form, text=label, bg="#f3f7fb", fg="#36536e", font=("Leelawadee UI", 11, "bold")).grid(row=row, column=0, sticky="w", pady=7)
                ttk.Entry(form, textvariable=variable, width=22, font=("Segoe UI", 12)).grid(row=row, column=1, sticky="w", padx=16, pady=7)
            def apply_period():
                try:
                    def parse(value):
                        day, month, year = (int(part) for part in value.strip().replace("-", "/").split("/"))
                        return datetime(year - 543, month, day).date()
                    start_date, end_date = parse(start.get()), parse(end.get())
                    if end_date < start_date: raise ValueError("วันสิ้นสุดต้องไม่ก่อนวันเริ่มต้น")
                    audit_period.update({"start_ad": start_date.strftime("%Y%m%d"), "end_ad": end_date.strftime("%Y%m%d"), "display": start.get().strip() + " – " + end.get().strip() + " (พ.ศ.)"})
                    dialog.destroy(); shell.destroy(); show_loan_program_selector()
                except Exception as exc:
                    messagebox.showerror("งวดตรวจสอบไม่ถูกต้อง", str(exc), parent=dialog)
            actions = tk.Frame(panel, bg="#f3f7fb"); actions.pack(fill="x")
            tk.Button(actions, text="ยกเลิก", command=dialog.destroy, bg="#e5edf5", fg="#36536e", relief="flat", font=("Leelawadee UI", 10, "bold"), padx=16, pady=8).pack(side="right")
            tk.Button(actions, text="บันทึกงวด", command=apply_period, bg="#1677b8", fg="white", relief="flat", font=("Leelawadee UI", 10, "bold"), padx=16, pady=8).pack(side="right", padx=8)
        tk.Label(sidebar, text="ระบบตรวจสอบ\nข้อมูลสหกรณ์", bg="#12355b", fg="white",
                 justify="left", font=("Leelawadee UI", 19, "bold")).pack(anchor="w")
        tk.Label(sidebar, text="AUDIT WORKSPACE", bg="#12355b", fg="#84bfe4",
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(14, 2))
        tk.Frame(sidebar, bg="#2c5479", height=1).pack(fill="x", pady=(0, 12))
        tk.Label(sidebar, text="ช่วงตรวจสอบ\n" + audit_period.get("display", "ยังไม่ได้กำหนด"),
                 bg="#12355b", fg="#d7e8fa", justify="left", font=("Segoe UI", 10)).pack(anchor="w", pady=(10, 24))
        database_menu = tk.Menubutton(sidebar, text="สลับฐานข้อมูล", bg="#12355b", fg="#d7e8fa", activebackground="#1a4b78", activeforeground="white", relief="flat", cursor="hand2", anchor="w", font=("Leelawadee UI", 10, "bold"), padx=12, pady=9)
        database_options = tk.Menu(database_menu, tearoff=False)
        for target in ("LOAN", "SAVING", "GLCOOP"):
            database_options.add_command(label=target, command=lambda value=target: switch_database(value))
        database_menu.configure(menu=database_options)
        database_menu.pack(fill="x", pady=(0, 14))
        tk.Button(sidebar, text="เปลี่ยนงวดตรวจสอบ", command=change_audit_period, bg="#12355b", fg="#d7e8fa", activebackground="#1a4b78", activeforeground="white", relief="flat", cursor="hand2", anchor="w", font=("Leelawadee UI", 10, "bold"), padx=12, pady=9).pack(fill="x", pady=(0, 14))
        tk.Frame(sidebar, bg="#2c5479", height=1).pack(fill="x", pady=(0, 10))
        tk.Label(sidebar, text="เมนูการตรวจสอบ", bg="#12355b", fg="#84bfe4", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 5))

        def clear_content():
            for child in content.winfo_children():
                child.destroy()

        def show_module_page(code, title, description, action):
            clear_content()
            tk.Label(content, text="กำลังใช้โปรแกรม", bg="#f3f7fb", fg="#587088", font=("Segoe UI", 11, "bold")).pack(anchor="w")
            tk.Label(content, text=code + "  |  " + title, bg="#f3f7fb", fg="#163e66", font=("Segoe UI", 25, "bold")).pack(anchor="w", pady=(6, 8))
            tk.Label(content, text=description, bg="#f3f7fb", fg="#587088", justify="left", wraplength=720, font=("Segoe UI", 12)).pack(anchor="w")
            loading = tk.Frame(content, bg="white", highlightbackground="#d9e3ee", highlightthickness=1, padx=28, pady=22)
            loading.pack(fill="x", pady=(28, 0))
            tk.Label(loading, text="กำลังเปิดข้อมูล…", bg="white", fg="#1677b8", font=("Segoe UI", 14, "bold")).pack(anchor="w")
            tk.Label(loading, text="ระบบกำลังเตรียมข้อมูลจากฐานข้อมูลที่เลือก", bg="white", fg="#66788a", font=("Segoe UI", 11)).pack(anchor="w", pady=(5, 0))
            content.after_idle(action)

        def show_home():
            clear_content()
            tk.Label(content, text="หน้าหลัก", bg="#f3f7fb", fg="#163e66", font=("Segoe UI", 27, "bold")).pack(anchor="w")
            tk.Label(content, text="เลือกเมนูจากแถบด้านซ้าย ระบบจะแสดงชื่อโปรแกรมและคำอธิบายก่อนเริ่มตรวจสอบ",
                     bg="#f3f7fb", fg="#587088", font=("Segoe UI", 12)).pack(anchor="w", pady=(8, 26))
            tk.Label(content, text="ฐานข้อมูลที่กำลังใช้: " + database_name, bg="#e5edf5", fg="#36536e", font=("Segoe UI", 12, "bold"), padx=16, pady=10).pack(anchor="w")
            metrics = tk.Frame(content, bg="#f3f7fb"); metrics.pack(fill="x", pady=(28, 0))
            metrics.grid_columnconfigure((0, 1, 2), weight=1, uniform="metric")
            for column, (label, value, note) in enumerate((("ฐานข้อมูล", database_name, "ฐานข้อมูลที่กำลังใช้งาน"), ("งวดตรวจสอบ", "พร้อมใช้งาน", audit_period.get("display", "")), ("สถานะระบบ", "พร้อมตรวจสอบ", "เลือกเมนูเพื่อเริ่มทำงาน"))):
                card = tk.Frame(metrics, bg="white", highlightbackground="#d9e3ee", highlightthickness=1, padx=18, pady=16)
                card.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 8, 8 if column < 2 else 0))
                tk.Label(card, text=label.upper(), bg="white", fg="#6f8192", font=("Segoe UI", 9, "bold")).pack(anchor="w")
                tk.Label(card, text=value, bg="white", fg="#163e66", font=("Leelawadee UI", 16, "bold")).pack(anchor="w", pady=(8, 3))
                tk.Label(card, text=note, bg="white", fg="#66788a", font=("Leelawadee UI", 9)).pack(anchor="w")

        def return_to_main():
            """Return every subsystem to the application's main launcher page."""
            root.destroy()
            launch_connection_window(profiles_file)

        active_nav = {"button": None, "accent": None}
        def nav_button(text, command):
            row = tk.Frame(sidebar, bg="#12355b", height=44)
            accent = tk.Frame(row, bg="#12355b", width=3)
            accent.pack(side="left", fill="y")
            button = tk.Button(row, text=text, bg="#12355b", fg="#d7e8fa", activebackground="#1f5f8b", activeforeground="white", relief="flat", bd=0, highlightthickness=0, cursor="hand2", anchor="w", font=("Segoe UI", 10, "bold"), padx=14, pady=9)
            def select():
                if active_nav["button"] is not None:
                    active_nav["button"].configure(bg="#12355b", fg="#d7e8fa")
                    active_nav["accent"].configure(bg="#12355b")
                active_nav["button"] = button; active_nav["accent"] = accent
                button.configure(bg="#1a4b78", fg="white"); accent.configure(bg="#5ab0e8"); command()
            button.configure(command=select)
            button.bind("<Enter>", lambda _event: button.configure(bg="#163e66") if button is not active_nav["button"] else None)
            button.bind("<Leave>", lambda _event: button.configure(bg="#12355b") if button is not active_nav["button"] else None)
            row.pack(fill="x", pady=2)
            button.pack(side="left", fill="both", expand=True)
            button.nav_accent = accent
            return button

        home_button = nav_button("หน้าหลัก", show_home)
        if database_name == "LOAN":
            tk.Label(sidebar, text="ระบบสมาชิกและหุ้น", bg="#12355b", fg="#84bfe4", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(12, 4))
            nav_button("สมาชิกและหุ้น", lambda: show_module_page("SQL_MEM-01", "การเคลื่อนไหวทุนเรือนหุ้น", "ตรวจสอบและค้นหารายการเคลื่อนไหวของทุนเรือนหุ้น", lambda: open_share_movement_report(content)))
            nav_button("การค้ำประกันเงินกู้", lambda: show_module_page("SQL_MEM-02", "การค้ำประกันเงินกู้", "ตรวจสอบข้อมูลการค้ำประกันและสถานะเงินกู้ของสมาชิก", lambda: open_member_detail_report(content)))
            nav_button("รายการยกเลิก", lambda: show_module_page("SQL_MEM-03", "รายการยกเลิก", "ตรวจสอบรายการหุ้นที่ถูกยกเลิกตามช่วงงวดที่เลือก", lambda: open_member_cancelled_report(content)))
            nav_button("หุ้นรายคนแบบละเอียด", lambda: show_module_page("SQL_MEM-04", "รายการเคลื่อนไหวหุ้นแบบละเอียด", "ดูสมาชิกเป็นรายคน ยอดหุ้น ณ วันที่เลือก และ statement หุ้น", lambda: open_member_share_detail_report(content)))
            tk.Label(sidebar, text="ระบบเงินให้กู้", bg="#12355b", fg="#84bfe4", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(16, 4))
            nav_button("ตรวจสอบการค้ำประกัน", lambda: show_module_page("SQL_LOAN-01", "ตรวจสอบการค้ำประกันเงินกู้", "ตรวจสอบสัญญาเงินกู้คงเหลือและวงเงินค้ำประกัน", lambda: open_loan_guarantee_report(content)))
            nav_button("รายการเคลื่อนไหวเงินให้กู้", lambda: show_module_page("SQL_LOAN-02", "รายการเคลื่อนไหวเงินให้กู้", "สรุปเงินกู้ยกมา เพิ่ม ลด และคงเหลือ", lambda: open_loan_movement_report(content)))
            nav_button("รายการผิดนัดชำระ", lambda: show_module_page("SQL_LOAN-03", "รายการผิดนัดชำระเงินให้กู้", "ค้นหา กรองประเภท และส่งออกรายการผิดนัดชำระ", lambda: open_loan_default_report(content)))
            nav_button("จ่ายเงินกู้ภายในปี", lambda: show_module_page("SQL_LOAN-04", "จ่ายเงินกู้ภายในปีตรวจสอบ", "ค้นหาและกรองประเภทเงินกู้", lambda: open_loan_disbursement_report(content)))
        elif database_name == "SAVING":
            nav_button("สรุปบัญชีเงินรับฝาก", lambda: show_module_page("SQL_DEP-01", "สรุปบัญชีเงินรับฝาก", "ดูยอดคงเหลือและค้นหาบัญชีเงินรับฝาก", lambda: open_deposit_summary_report(content)))
            nav_button("รายการเคลื่อนไหว", lambda: show_module_page("SQL_DEP-02", "รายการเคลื่อนไหวรายบัญชี", "ค้นหา กรอง และส่งออกรายการเงินรับฝาก", lambda: open_deposit_person_statement(content)))
            nav_button("รายการยกเลิก", lambda: show_module_page("SQL_DEP-03", "รายการยกเลิกการทำรายการ", "ตรวจสอบ ค้นหา และส่งออกรายการเงินรับฝากที่ถูกยกเลิก", lambda: open_deposit_cancelled_report(content)))
        else:
            nav_button("สุ่มใบสำคัญ", lambda: show_module_page("SQL_GL-01", "สุ่มใบสำคัญ", "เลือกหมวดบัญชีและสุ่มรายการจาก GLAccountStmn", lambda: open_gl_sampling_report(content)))
        # The native menu bar remains visible while every report is open, so
        # users can move between all modules without returning to the sidebar.
        program_menu = tk.Menu(root, tearoff=False)
        program_menu.add_command(label="หน้าหลัก", command=return_to_main)
        program_menu.add_command(label="เปลี่ยนงวดตรวจสอบ", command=change_audit_period)
        database_menu = tk.Menu(program_menu, tearoff=False)
        for target_database in ("LOAN", "SAVING", "GLCOOP"):
            database_menu.add_command(
                label=target_database,
                command=lambda target=target_database: switch_database(target),
            )
        program_menu.add_cascade(label="สลับฐานข้อมูล", menu=database_menu)
        program_menu.add_separator()
        if database_name == "LOAN":
            member_menu = tk.Menu(program_menu, tearoff=False)
            member_menu.add_command(label="SQL_MEM-01 การเคลื่อนไหวทุนเรือนหุ้น", command=lambda: show_module_page("SQL_MEM-01", "การเคลื่อนไหวทุนเรือนหุ้น", "ตรวจสอบและค้นหารายการเคลื่อนไหวของทุนเรือนหุ้น", lambda: open_share_movement_report(content)))
            member_menu.add_command(label="SQL_MEM-02 การค้ำประกันเงินกู้", command=lambda: show_module_page("SQL_MEM-02", "การค้ำประกันเงินกู้", "ตรวจสอบข้อมูลการค้ำประกันและสถานะเงินกู้ของสมาชิก", lambda: open_member_detail_report(content)))
            member_menu.add_command(label="SQL_MEM-03 รายการยกเลิก", command=lambda: show_module_page("SQL_MEM-03", "รายการยกเลิก", "ตรวจสอบรายการหุ้นที่ถูกยกเลิกตามช่วงงวดที่เลือก", lambda: open_member_cancelled_report(content)))
            member_menu.add_command(label="SQL_MEM-04 หุ้นรายคนแบบละเอียด", command=lambda: show_module_page("SQL_MEM-04", "รายการเคลื่อนไหวหุ้นแบบละเอียด", "ดูสมาชิกเป็นรายคน ยอดหุ้น ณ วันที่เลือก และ statement หุ้น", lambda: open_member_share_detail_report(content)))
            program_menu.add_cascade(label="ระบบสมาชิกและหุ้น", menu=member_menu)
            loan_menu = tk.Menu(program_menu, tearoff=False)
            loan_menu.add_command(label="SQL_LOAN-01 ตรวจสอบการค้ำประกัน", command=lambda: show_module_page("SQL_LOAN-01", "ตรวจสอบการค้ำประกันเงินกู้", "ตรวจสอบสัญญาเงินกู้คงเหลือและวงเงินค้ำประกัน", lambda: open_loan_guarantee_report(content)))
            loan_menu.add_command(label="SQL_LOAN-02 รายการเคลื่อนไหวเงินให้กู้", command=lambda: show_module_page("SQL_LOAN-02", "รายการเคลื่อนไหวเงินให้กู้", "สรุปเงินกู้ยกมา เพิ่ม ลด และคงเหลือ", lambda: open_loan_movement_report(content)))
            loan_menu.add_command(label="SQL_LOAN-03 รายการผิดนัดชำระ", command=lambda: show_module_page("SQL_LOAN-03", "รายการผิดนัดชำระเงินให้กู้", "ค้นหา กรองประเภท และส่งออกรายการผิดนัดชำระ", lambda: open_loan_default_report(content)))
            loan_menu.add_command(label="SQL_LOAN-04 จ่ายเงินกู้ภายในปี", command=lambda: show_module_page("SQL_LOAN-04", "จ่ายเงินกู้ภายในปีตรวจสอบ", "ค้นหาและกรองประเภทเงินกู้", lambda: open_loan_disbursement_report(content)))
            loan_menu.add_command(label="SQL_LOAN-05 รายการยกเลิก", command=lambda: show_module_page("SQL_LOAN-05", "รายการยกเลิก", "ตรวจสอบ ค้นหา และส่งออกรายการเงินให้กู้ที่ถูกยกเลิก", lambda: open_loan_cancelled_report(content)))
            program_menu.add_cascade(label="ระบบเงินให้กู้", menu=loan_menu)
        elif database_name == "SAVING":
            deposit_menu = tk.Menu(program_menu, tearoff=False)
            deposit_menu.add_command(label="SQL_DEP-01 สรุปบัญชีเงินรับฝาก", command=lambda: show_module_page("SQL_DEP-01", "สรุปบัญชีเงินรับฝาก", "ดูยอดคงเหลือและค้นหาบัญชีเงินรับฝาก", lambda: open_deposit_summary_report(content)))
            deposit_menu.add_command(label="SQL_DEP-02 รายการเคลื่อนไหว", command=lambda: show_module_page("SQL_DEP-02", "รายการเคลื่อนไหวรายบัญชี", "ค้นหา กรอง และส่งออกรายการเงินรับฝาก", lambda: open_deposit_person_statement(content)))
            deposit_menu.add_command(label="SQL_DEP-03 รายการยกเลิก", command=lambda: show_module_page("SQL_DEP-03", "รายการยกเลิกการทำรายการ", "ตรวจสอบ ค้นหา และส่งออกรายการเงินรับฝากที่ถูกยกเลิก", lambda: open_deposit_cancelled_report(content)))
            program_menu.add_cascade(label="ระบบเงินรับฝาก", menu=deposit_menu)
        else:
            gl_menu = tk.Menu(program_menu, tearoff=False)
            gl_menu.add_command(label="SQL_GL-01 สุ่มใบสำคัญ", command=lambda: show_module_page("SQL_GL-01", "สุ่มใบสำคัญ", "เลือกหมวดบัญชีและสุ่มรายการจาก GLAccountStmn", lambda: open_gl_sampling_report(content)))
            gl_menu.add_command(label="SQL_GL-02 รายการแก้ไข/ยกเลิก", command=lambda: show_module_page("SQL_GL-02", "รายการแก้ไข / ยกเลิก", "ตรวจสอบรายการถูกลบ ยกเลิก กลับรายการ และแก้ไขใบสำคัญ", lambda: open_gl_cancelled_report(content)))
            program_menu.add_cascade(label="โปรแกรมบัญชีแยกประเภท", menu=gl_menu)
        program_menu.add_separator()
        program_menu.add_command(label="ออกจากโปรแกรม", command=root.destroy)
        root.configure(menu=program_menu)

        tk.Frame(sidebar, bg="#12355b").pack(fill="both", expand=True)
        tk.Button(sidebar, text="ออกจากโปรแกรม", command=root.destroy, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Segoe UI", 11, "bold"), padx=12, pady=10).pack(fill="x", pady=(16, 0))
        # Navigation is provided by the native menu bar; remove the former
        # left-hand navigation panel so reports use the full workspace.
        sidebar.destroy()
        show_home()
        return

        choice_frame.grid_columnconfigure((0, 1), weight=1, uniform="module")
        choice_frame.grid_rowconfigure(3, weight=1)

        header = tk.Frame(choice_frame, bg="#12355b", padx=36, pady=26)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 34))
        system_name = "ระบบเงินให้กู้" if database_name == "LOAN" else ("ระบบเงินรับฝาก" if database_name == "SAVING" else "ระบบบัญชีแยกประเภท")
        control_table = "FSSCTL" if database_name == "SAVING" else ("FLOPCTRL" if database_name == "LOAN" else None)
        workday_text = working_day_status(form_args(), control_table) if control_table else "ไม่มีตารางวันทำการที่กำหนดสำหรับ GLCOOP"
        tk.Label(header, text="ระบบตรวจสอบฐานข้อมูล " + database_name, bg="#12355b", fg="white",
                 font=("Segoe UI", 26, "bold")).pack(anchor="w")
        tk.Label(header, text=system_name + "  |  ช่วงตรวจสอบ: " + audit_period.get("display", "ไม่ได้กำหนด") + "  •  กด F11 เพื่อเต็มจอ",
                 bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 13)).pack(anchor="w", pady=(7, 0))
        tk.Label(header, text="วันทำการ: " + workday_text, bg="#12355b", fg="#fff0b3", font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(5, 0))
        if root.brand_image:
            tk.Label(header, image=root.brand_image, bg="#12355b").pack(side="right", anchor="ne")

        def choose(name, tables):
            run_loan_module(name, tables)

        def module_card(column, icon, title, subtitle, color, command):
            card = tk.Frame(choice_frame, bg="white", highlightbackground="#d9e3ee",
                            highlightthickness=1, padx=30, pady=30)
            card.grid(row=1, column=column, sticky="nsew", padx=14, pady=8)
            tk.Label(card, text=icon, bg="white", fg=color, font=("Segoe UI Emoji", 42)).pack(pady=(0, 8))
            tk.Label(card, text=title, bg="white", fg="#183b5b", font=("Segoe UI", 21, "bold")).pack()
            tk.Label(card, text=subtitle, bg="white", fg="#66788a", font=("Segoe UI", 12),
                     wraplength=330, justify="center").pack(pady=(8, 22))
            tk.Button(card, text="เริ่มตรวจสอบ  ›", command=command, bg=color, fg="white",
                      activebackground=color, activeforeground="white", relief="flat", cursor="hand2",
                      font=("Segoe UI", 15, "bold"), padx=32, pady=14).pack(fill="x")

        def open_member_module_menu():
            menu = tk.Toplevel(root); menu.title("เมนูสมาชิกและหุ้น | LOAN")
            menu.transient(root); menu.grab_set(); menu.configure(bg="#f3f7fb")
            menu.geometry("900x500"); menu.minsize(760, 440)
            shell = tk.Frame(menu, bg="#f3f7fb", padx=28, pady=24); shell.pack(fill="both", expand=True)
            head = tk.Frame(shell, bg="#12355b", padx=24, pady=18); head.pack(fill="x")
            tk.Label(head, text="สมาชิกและหุ้น", bg="#12355b", fg="white", font=("Segoe UI", 22, "bold")).pack(anchor="w")
            tk.Label(head, text="เลือกประเภทการตรวจสอบที่ต้องการ", bg="#12355b", fg="#d7e8fa", font=("Segoe UI", 11)).pack(anchor="w", pady=(4, 0))
            cards = tk.Frame(shell, bg="#f3f7fb"); cards.pack(fill="both", expand=True, pady=18)
            cards.grid_columnconfigure((0, 1), weight=1, uniform="member_module")

            def option_card(column, code, title, description, color, command):
                card = tk.Frame(cards, bg="white", highlightbackground="#d9e3ee", highlightthickness=1, padx=24, pady=22)
                card.grid(row=0, column=column, sticky="nsew", padx=8)
                tk.Label(card, text=code, bg="white", fg=color, font=("Segoe UI", 13, "bold")).pack(anchor="w")
                tk.Label(card, text=title, bg="white", fg="#183b5b", font=("Segoe UI", 17, "bold")).pack(anchor="w", pady=(8, 4))
                tk.Label(card, text=description, bg="white", fg="#66788a", font=("Segoe UI", 11), justify="left", wraplength=320).pack(anchor="w", fill="x", expand=True)
                tk.Button(card, text="เปิดรายงาน  →", command=lambda: (menu.destroy(), command()), bg=color, fg="white", relief="flat", cursor="hand2", font=("Segoe UI", 11, "bold"), padx=14, pady=9).pack(fill="x", pady=(18, 0))

            option_card(0, "SQL_MEM-01", "การเคลื่อนไหวทุนเรือนหุ้น", "ดูและค้นหารายการเคลื่อนไหวหุ้นภายในงวดตรวจสอบ", "#1677b8", open_share_movement_report)
            option_card(1, "SQL_MEM-02", "การค้ำประกันเงินกู้", "ตรวจสอบข้อมูลการค้ำประกันและสถานะเงินกู้ของสมาชิก", "#16846b", open_member_detail_report)
            tk.Button(shell, text="ปิด", command=menu.destroy, bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2", font=("Segoe UI", 10, "bold"), padx=18, pady=8).pack(anchor="e")

        if database_name == "LOAN":
            module_card(0, "👥", "โปรแกรมสมาชิกและหุ้น", "ตรวจสอบข้อมูลสมาชิก และรายการที่อยู่ในขอบเขตการตรวจสอบ",
                        "#1677b8", open_member_module_menu)
            module_card(1, "💰", "โปรแกรมเงินให้กู้", "ตรวจสอบสัญญา ยอดอนุมัติ และสถานะของเงินให้กู้",
                        "#16846b", lambda: choose("โปรแกรมเงินให้กู้", ["LNCONTMASTER"]))
        elif database_name == "SAVING":
            module_card(0, "💳", "SQL_DEP-01", "รายการเคลื่อนไหวสรุป: ยอดยกมา ฝากเพิ่ม ถอน ดอกเบี้ย ภาษี และยอดคงเหลือ",
                        "#6d51a8", open_deposit_summary_report)
            module_card(1, "📋", "SQL_DEP-02", "รายละเอียดรายการเคลื่อนไหวรายคน ค้นหาด้วยรหัสสมาชิกหรือชื่อ",
                        "#1677b8", open_deposit_person_statement)
            module_card(0, "⚠", "SQL_DEP-03", "รายการยกเลิกการทำรายการ ค้นหา กรอง และส่งออกตามงวดตรวจสอบ",
                        "#b33a3a", open_deposit_cancelled_report)
        else:
            module_card(0, "📒", "SQL_GL-01", "สุ่มเลขที่ใบสำคัญเพื่อการตรวจสอบบัญชี (95% CI, ขั้นต่ำ 60 ใบ)",
                        "#8b5a2b", open_gl_sampling_report)
        tk.Button(choice_frame, text="✕  ปิดโปรแกรม", command=root.destroy, bg="#e5edf5", fg="#36536e",
                  activebackground="#d4e0eb", relief="flat", cursor="hand2", font=("Segoe UI", 12, "bold"),
                  padx=18, pady=10).grid(row=3, column=0, columnspan=2, pady=(18, 10))
        tk.Label(choice_frame, textvariable=status, bg="#f3f7fb", fg="#1f5f8b",
                 font=("Segoe UI", 12), wraplength=850).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))

    def open_audit_workbench():
        """Open the local ACL-style workflow workspace without changing source data."""
        try:
            from audit_workbench import launch_workbench
            launch_workbench(root)
        except Exception as exc:
            messagebox.showerror("Audit Workbench", str(exc))

    def save_profile_from_form():
        values = form_args(include_password=False)
        try:
            if not values.profile_name:
                raise ValueError("กรุณากรอกชื่อโปรไฟล์ก่อนบันทึก")
            if not values.server or not values.database:
                raise ValueError("กรุณากรอก SQL Server และฐานข้อมูลก่อนบันทึก")
            save_server_profile(values)
            selected_profile.set(values.profile_name)
            refresh_profile_history()
            status.set("บันทึกโปรไฟล์แล้ว (ไม่บันทึกรหัสผ่าน)")
            show_period_setup()
        except Exception as exc:
            messagebox.showerror("บันทึกไม่สำเร็จ", str(exc))

    ttk.Button(frame, text="Audit Workbench", command=open_audit_workbench).grid(
        row=password_row + 2, column=0, sticky="w", pady=(4, 8))
    buttons = ttk.Frame(frame)
    buttons.grid(row=password_row + 2, column=1, sticky="e", pady=(4, 8))
    tk.Button(buttons, text="1. ทดสอบการเชื่อมต่อ", command=test_connection,
              bg="#e5edf5", fg="#36536e", relief="flat", cursor="hand2",
              font=("Segoe UI", 10, "bold"), padx=16, pady=9).grid(row=0, column=0, padx=4)
    tk.Button(buttons, text="2. บันทึกและเริ่มตรวจสอบ  →", command=save_profile_from_form,
              bg="#1677b8", fg="white", activebackground="#12669f", relief="flat", cursor="hand2",
              font=("Segoe UI", 10, "bold"), padx=16, pady=9).grid(row=0, column=1, padx=4)
    ttk.Label(frame, textvariable=status, foreground="#1f5f8b", wraplength=380).grid(
        row=password_row + 3, column=0, columnspan=2, sticky="w")
    history = ttk.LabelFrame(frame, text="ประวัติการเชื่อมต่อ", padding=12)
    history.grid(row=0, column=3, rowspan=password_row + 4, sticky="ns", padx=(32, 0))
    ttk.Label(history, text="เลือกโปรไฟล์เพื่อแก้ไขหรือใช้งาน").grid(row=0, column=0, sticky="w", pady=(0, 8))
    profile_picker = ttk.Combobox(history, textvariable=selected_profile, state="readonly", width=28)
    profile_picker.grid(row=1, column=0, sticky="ew")
    profile_picker.bind("<<ComboboxSelected>>", load_selected_profile)
    ttk.Button(history, text="โหลดเพื่อแก้ไข", command=load_selected_profile).grid(row=2, column=0, sticky="ew", pady=(10, 4))
    ttk.Button(history, text="ลบประวัติ", command=delete_selected_profile).grid(row=3, column=0, sticky="ew")
    ttk.Label(history, text="เมื่อบันทึกชื่อเดิม ระบบจะอัปเดต\nประวัตินั้นโดยไม่เก็บรหัสผ่าน", wraplength=210,
              foreground="#587088").grid(row=4, column=0, sticky="w", pady=(14, 0))
    refresh_profile_history()
    entries["ชื่อโปรไฟล์"].focus()
    footer = tk.Label(root, text="พัฒนาโดย เจ้าหน้าที่เทคโนโลยีสารสนเทศ สตส.สงขลา Mr.H@ckM@n", bg="#f6f7f5", fg="#587088", font=("Leelawadee UI", 9))
    # A placed footer remains visible across every page rendered in the main
    # application window and does not conflict with grid/pack page layouts.
    footer.place(relx=0.5, rely=0.985, anchor="s")
    # Fit the launcher tightly to its rendered widgets, then centre it.
    root.update_idletasks()
    required_width = root.winfo_reqwidth()
    required_height = root.winfo_reqheight()
    root.minsize(required_width, required_height)
    centered_x = max(0, (root.winfo_screenwidth() - required_width) // 2)
    centered_y = max(0, (root.winfo_screenheight() - required_height) // 2)
    root.geometry(f"{required_width}x{required_height}+{centered_x}+{centered_y}")
    root.mainloop()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Read-only cooperative accounting auditor for SQL Server 2008+.")
    parser.add_argument("--server"); parser.add_argument("--database"); parser.add_argument("--username")
    parser.add_argument("--databases", nargs="+", metavar="DATABASE", help="One or more databases to audit concurrently")
    parser.add_argument("--password"); parser.add_argument("--driver")
    parser.add_argument("--trusted-connection", action="store_true")
    parser.add_argument("--schema", default="dbo"); parser.add_argument("--config", default="config.json")
    parser.add_argument("--output-dir", default="reports"); parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--workers", type=int, default=4, help="Maximum databases checked concurrently (default: 4)")
    parser.add_argument("--profiles-file", default="server_profiles.json", help="Local saved server profiles")
    parser.add_argument("--profile", help="Saved profile name to use for this audit")
    parser.add_argument("--profile-name", help="Name for a profile being saved")
    parser.add_argument("--description", help="Description for a profile being saved")
    parser.add_argument("--save-server-profile", action="store_true", help="Save server/database settings; never saves passwords")
    parser.add_argument("--list-server-profiles", action="store_true", help="Show saved server profiles")
    parser.add_argument("--delete-server-profile", metavar="NAME", help="Delete one saved server profile")
    parser.add_argument("--gui", action="store_true", help="Open the connection, audit-period, and report application")
    parser.add_argument("--mdi-shell", action="store_true", help="Open the separate MDI design prototype")
    args = parser.parse_args()
    if args.gui:
        return launch_connection_window(args.profiles_file)
    if args.mdi_shell:
        from winforms_auditor import Application, MainForm
        Application.EnableVisualStyles()
        Application.Run(MainForm())
        return 0
    if args.list_server_profiles:
        profiles = load_profiles(args.profiles_file)["server_profiles"]
        if not profiles:
            print("No saved server profiles.")
        for item in profiles:
            print("{name}\t{server}\t{database}\t{description}".format(
                name=item.get("name", ""), server=item.get("server", ""),
                database=item.get("database", ""), description=item.get("description", "")))
        return 0
    if args.delete_server_profile:
        profiles = load_profiles(args.profiles_file)
        item = profile_by_name(profiles, args.delete_server_profile)
        if not item:
            raise ValueError("Server profile not found: " + args.delete_server_profile)
        profiles["server_profiles"].remove(item)
        save_profiles(args.profiles_file, profiles)
        print("Deleted server profile: " + args.delete_server_profile)
        return 0
    if args.save_server_profile:
        save_server_profile(args)
        return 0
    apply_server_profile(args)
    if not IDENTIFIER.fullmatch(args.schema):
        parser.error("--schema is not a valid SQL Server identifier")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    config = load_config(args.config)
    tables = config["audit_scope"]["allowed_tables_whitelist"]
    targets = config["audit_scope"]["target_accounting_columns"]
    databases = args.databases or ([args.database] if args.database else [])
    if not databases:
        raise ValueError("Specify --database, --databases, or a saved profile with a database.")
    databases = list(dict.fromkeys(databases))  # retain order while removing accidental duplicates
    findings = []
    failures = []
    with ThreadPoolExecutor(max_workers=min(args.workers, len(databases))) as executor:
        jobs = {executor.submit(audit_database, args, tables, targets, database): database for database in databases}
        for job in as_completed(jobs):
            database = jobs[job]
            try:
                findings.extend(job.result())
                print("Completed: " + database)
            except Exception as exc:
                failures.append({"database": database, "table": "", "check": "database_audit_failed",
                                 "severity": "high", "count": 1, "detail": str(exc)})
                print("Failed: %s (%s)" % (database, exc), file=sys.stderr)
    findings.extend(failures)
    json_path, csv_path = write_report(findings, Path(args.output_dir))
    print("Reports written: %s, %s" % (json_path, csv_path))
    return 2 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, Exception) as exc:
        print("Audit failed: " + str(exc), file=sys.stderr)
        sys.exit(2)
