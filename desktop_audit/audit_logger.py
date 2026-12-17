import hashlib, json, sqlite3
from datetime import datetime, timezone
from pathlib import Path

class AuditLogger:
    def __init__(self, path):
        self.path=Path(path); self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY, happened_at TEXT, user_name TEXT, project TEXT, action TEXT, parameters TEXT, source_query TEXT, seed TEXT, found INTEGER, previous_hash TEXT, entry_hash TEXT UNIQUE)")
            c.execute("CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT,'audit log is immutable'); END")
            c.execute("CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log BEGIN SELECT RAISE(ABORT,'audit log is immutable'); END")
    def connect(self): return sqlite3.connect(self.path)
    def log(self,user,project,action,parameters,query="",seed="",found=0):
        now=datetime.now(timezone.utc).isoformat(); payload=json.dumps(parameters,ensure_ascii=False,sort_keys=True,default=str)
        with self.connect() as c:
            previous=c.execute("SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone(); previous=previous[0] if previous else "GENESIS"
            digest=hashlib.sha256((previous+now+user+project+action+payload+query+str(seed)+str(found)).encode()).hexdigest()
            c.execute("INSERT INTO audit_log(happened_at,user_name,project,action,parameters,source_query,seed,found,previous_hash,entry_hash) VALUES(?,?,?,?,?,?,?,?,?,?)",(now,user,project,action,payload,query,str(seed),found,previous,digest))
    def entries(self):
        with self.connect() as c: return c.execute("SELECT happened_at,user_name,project,action,parameters,seed,found,entry_hash FROM audit_log ORDER BY id DESC").fetchall()
