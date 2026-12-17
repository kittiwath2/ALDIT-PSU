"""DuckDB local staging. Imported source values are stored as text to preserve exact monetary lexemes."""
import csv, re
from itertools import chain
from decimal import Decimal, InvalidOperation
from pathlib import Path
import duckdb
IDENT=re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
def qi(name):
    if not IDENT.fullmatch(name): raise ValueError("Invalid identifier")
    return '"'+name+'"'
def decimal(value):
    if value in (None,""): return None
    try: return Decimal(str(value).replace(",","").strip())
    except (InvalidOperation,ValueError): return None
class StagingEngine:
    def __init__(self,path): self.path=Path(path); self.path.parent.mkdir(parents=True,exist_ok=True); self.conn=duckdb.connect(str(path))
    def tables(self): return [x[0] for x in self.conn.execute("SHOW TABLES").fetchall()]
    def columns(self,table): return [x[0] for x in self.conn.execute("DESCRIBE "+qi(table)).fetchall()]
    def load_rows(self,table,rows,progress=None):
        rows=iter(rows); first=next(rows,None)
        if first is None: raise ValueError("No source rows")
        cols=list(first); self.conn.execute("DROP TABLE IF EXISTS "+qi(table)); self.conn.execute("CREATE TABLE "+qi(table)+" ("+",".join(qi(c)+" VARCHAR" for c in cols)+")")
        batch=[]
        for index,row in enumerate(chain((first,),rows),1):
            batch.append(tuple("" if row.get(c) is None else str(row.get(c)) for c in cols))
            if len(batch)>=5000: self.conn.executemany("INSERT INTO "+qi(table)+" VALUES ("+",".join("?" for _ in cols)+")",batch); batch=[]
            if progress and index%5000==0: progress(index)
        if batch:self.conn.executemany("INSERT INTO "+qi(table)+" VALUES ("+",".join("?" for _ in cols)+")",batch)
        return cols
    def load_file(self,path,table,progress=None):
        p=Path(path)
        if p.suffix.lower()==".csv":
            for enc in ("utf-8-sig","utf-8","cp874","tis-620"):
                try:
                    with p.open(encoding=enc,newline="") as f: return self.load_rows(table,csv.DictReader(f),progress)
                except UnicodeDecodeError: continue
        if p.suffix.lower() in (".xlsx",".xlsm"):
            from openpyxl import load_workbook
            ws=load_workbook(p,read_only=True,data_only=True).active; rows=ws.iter_rows(values_only=True); headers=[str(x or "") for x in next(rows)]
            return self.load_rows(table,({headers[i]:v for i,v in enumerate(r) if headers[i]} for r in rows),progress)
        if p.suffix.lower()==".dbf":
            from dbfread import DBF
            return self.load_rows(table,DBF(str(p),encoding="cp874",char_decode_errors="replace"),progress)
        raise ValueError("Supported files: CSV, XLSX, XLSM, DBF")
    def query(self,sql,params=None): return self.conn.execute(sql,params or []).fetchall()
    def profile(self,table,debit="",credit=""):
        cols=self.columns(table); total=self.conn.execute("SELECT COUNT(*) FROM "+qi(table)).fetchone()[0]
        nulls={c:self.conn.execute("SELECT COUNT(*) FROM "+qi(table)+" WHERE "+qi(c)+" IS NULL OR TRIM("+qi(c)+")='' ").fetchone()[0] for c in cols}
        def amount(c):
            return self.conn.execute("SELECT COALESCE(SUM(TRY_CAST(REPLACE("+qi(c)+",',','') AS DECIMAL(18,2))),CAST(0 AS DECIMAL(18,2))) FROM "+qi(table)).fetchone()[0] if c else Decimal(0)
        d=amount(debit); c=amount(credit); return {"records":total,"debit":Decimal(str(d)),"credit":Decimal(str(c)),"difference":Decimal(str(d))-Decimal(str(c)),"nulls":nulls}
