"""Read-only source connectors. No DML/DDL is accepted from a source system."""
import re
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

def read_only_query(sql: str) -> str:
    text = sql.strip().rstrip(";")
    if not text.casefold().startswith(("select", "with")) or ";" in text:
        raise ValueError("Source connections permit one SELECT/WITH query only")
    if re.search(r"\b(insert|update|delete|merge|drop|alter|create|truncate|exec)\b", text, re.I):
        raise ValueError("Write/admin SQL is prohibited")
    return text

def mssql_rows(connection_string, sql):
    import pyodbc
    conn = pyodbc.connect(connection_string + ("" if connection_string.endswith(";") else ";") + "ApplicationIntent=ReadOnly;", timeout=30)
    try:
        cur = conn.cursor(); cur.execute(read_only_query(sql)); names=[x[0] for x in cur.description]
        for row in cur: yield dict(zip(names, row))
    finally: conn.close()

def oracle_rows(user, password, dsn, sql):
    import oracledb
    conn=oracledb.connect(user=user,password=password,dsn=dsn)
    try:
        cur=conn.cursor(); cur.execute(read_only_query(sql)); names=[x[0] for x in cur.description]
        for row in cur: yield dict(zip(names,row))
    finally: conn.close()
