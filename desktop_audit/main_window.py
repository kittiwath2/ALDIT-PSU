import getpass, json, os, sys
from decimal import Decimal
from pathlib import Path
from PySide6.QtCore import Qt, QAbstractTableModel, QModelIndex, QObject, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import *
from openpyxl import Workbook
from openpyxl.styles import Font, Border, Side
from staging_engine import StagingEngine, qi
from audit_logger import AuditLogger
from acl_functions import gaps_and_duplicates, random_sample, mus_sample
from db_connector import mssql_rows, oracle_rows

ROOT=Path(__file__).parent; DATA=ROOT/"workspace"; DATA.mkdir(exist_ok=True)
class RowsModel(QAbstractTableModel):
    def __init__(self,headers=(),rows=()): super().__init__(); self.headers=list(headers); self.rows=list(rows)
    def rowCount(self,parent=QModelIndex()): return len(self.rows)
    def columnCount(self,parent=QModelIndex()): return len(self.headers)
    def data(self,index,role=Qt.DisplayRole): return str(self.rows[index.row()][index.column()]) if role==Qt.DisplayRole and index.isValid() else None
    def headerData(self,s,o,r=Qt.DisplayRole): return self.headers[s] if r==Qt.DisplayRole and o==Qt.Horizontal and s<len(self.headers) else None
class Worker(QObject):
    progress=Signal(int); done=Signal(object); failed=Signal(str)
    def __init__(self,fn): super().__init__(); self.fn=fn
    def run(self):
        try:self.done.emit(self.fn(self.progress.emit))
        except Exception as e:self.failed.emit(str(e))
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__(); self.setWindowTitle("Cooperative Audit Desktop | Read-only CAATs"); self.resize(1440,850)
        self.engine=StagingEngine(DATA/"audit_staging.duckdb"); self.log=AuditLogger(DATA/"audit_log.sqlite"); self.table=""; self.result=[]
        self.build_ui(); self.refresh_tables()
    def build_ui(self):
        for name in ("File","Data","Analyze","Sampling","Log"):
            menu=self.menuBar().addMenu(name); action=QAction("Import file" if name=="File" else name,self); menu.addAction(action)
            if name=="File": action.triggered.connect(self.import_file)
            if name=="Data":
                menu.addAction("Import MSSQL SELECT...",self.import_mssql)
                menu.addAction("Import Oracle SELECT...",self.import_oracle)
            if name=="Analyze": menu.addAction("Gaps / Duplicates",self.run_gaps)
            if name=="Sampling": menu.addAction("Statistical sample",self.run_sampling)
            if name=="Log": menu.addAction("Export Excel",self.export_excel)
        dock=QDockWidget("Navigator",self); self.nav=QTreeWidget(); self.nav.setHeaderLabels(["Tables / Results / Audit Log"]); self.nav.itemClicked.connect(self.select_table); dock.setWidget(self.nav); self.addDockWidget(Qt.LeftDockWidgetArea,dock)
        center=QWidget(); layout=QVBoxLayout(center); bar=QHBoxLayout(); self.filter=QLineEdit(); self.filter.setPlaceholderText("Quick Filter (column contains text)"); self.filter.returnPressed.connect(self.load_grid); bar.addWidget(self.filter); self.profile=QLabel("No table selected"); bar.addWidget(self.profile); layout.addLayout(bar)
        self.grid=QTableView(); self.grid.setModel(RowsModel()); self.grid.setAlternatingRowColors(True); self.grid.setSortingEnabled(False); layout.addWidget(self.grid); self.setCentralWidget(center)
        self.status=QStatusBar(); self.setStatusBar(self.status); self.progress=QProgressBar(); self.progress.setMaximumWidth(260); self.status.addPermanentWidget(self.progress)
    def refresh_tables(self):
        self.nav.clear(); root=QTreeWidgetItem(["Tables"]); self.nav.addTopLevelItem(root)
        for t in self.engine.tables(): root.addChild(QTreeWidgetItem([t]))
        self.nav.addTopLevelItem(QTreeWidgetItem(["Results"])); self.nav.addTopLevelItem(QTreeWidgetItem(["Audit Log"])); root.setExpanded(True)
    def select_table(self,item,_):
        name=item.text(0)
        if name in self.engine.tables(): self.table=name; self.load_grid(); self.show_profile()
    def background(self,fn,finished):
        self.thread=QThread(self); self.worker=Worker(fn); self.worker.moveToThread(self.thread); self.thread.started.connect(self.worker.run); self.worker.progress.connect(self.progress.setValue); self.worker.done.connect(finished); self.worker.done.connect(self.thread.quit); self.worker.failed.connect(lambda x: QMessageBox.critical(self,"Error",x)); self.worker.failed.connect(self.thread.quit); self.thread.finished.connect(self.worker.deleteLater); self.thread.start()
    def import_file(self):
        path,_=QFileDialog.getOpenFileName(self,"Import read-only source","","Data (*.csv *.xlsx *.xlsm *.dbf)")
        if not path:return
        name=Path(path).stem.replace("-","_").replace(" ","_")
        self.progress.setRange(0,0); self.status.showMessage("Importing into local DuckDB staging...")
        self.background(lambda p:self.engine.load_file(path,name,p),lambda cols:self.imported(name,cols,path))
    def import_mssql(self):
        cs,ok=QInputDialog.getText(self,"MSSQL read-only","ODBC connection string:");
        if not ok or not cs:return
        sql,ok=QInputDialog.getMultiLineText(self,"MSSQL read-only","SELECT query:","SELECT * FROM ")
        if not ok:return
        name,ok=QInputDialog.getText(self,"Local table","Staging table name:",text="mssql_import")
        if ok and name:self.import_source_rows(lambda:mssql_rows(cs,sql),name,"MSSQL SELECT")
    def import_oracle(self):
        user,ok=QInputDialog.getText(self,"Oracle read-only","Username:");
        if not ok:return
        password,ok=QInputDialog.getText(self,"Oracle read-only","Password:",QLineEdit.Password)
        if not ok:return
        dsn,ok=QInputDialog.getText(self,"Oracle read-only","DSN:");
        if not ok:return
        sql,ok=QInputDialog.getMultiLineText(self,"Oracle read-only","SELECT query:","SELECT * FROM ")
        if not ok:return
        name,ok=QInputDialog.getText(self,"Local table","Staging table name:",text="oracle_import")
        if ok and name:self.import_source_rows(lambda:oracle_rows(user,password,dsn,sql),name,"Oracle SELECT")
    def import_source_rows(self,source,name,label):
        self.progress.setRange(0,0); self.status.showMessage("Importing %s into local staging..."%label)
        self.background(lambda p:self.engine.load_rows(name,source(),p),lambda cols:self.imported(name,cols,label))
    def imported(self,name,cols,path):
        self.progress.setRange(0,100); self.progress.setValue(100); self.table=name; self.log.log(getpass.getuser(),"default","IMPORT",{"table":name,"columns":cols,"path":Path(path).name}); self.refresh_tables(); self.load_grid(); self.show_profile()
    def load_grid(self):
        if not self.table:return
        cols=self.engine.columns(self.table); sql="SELECT * FROM "+qi(self.table); term=self.filter.text().strip()
        if term: sql+=" WHERE "+" OR ".join("CAST("+qi(c)+" AS VARCHAR) ILIKE ?" for c in cols); rows=self.engine.query(sql,["%"+term+"%"]*len(cols))
        else: rows=self.engine.query(sql+" LIMIT 100000")
        self.grid.setModel(RowsModel(cols,rows)); self.status.showMessage("%d record(s) displayed"%len(rows))
    def show_profile(self):
        p=self.engine.profile(self.table); self.profile.setText("Records: %s | Debit/Credit: select columns in Control Totals dialog"%p["records"])
    def run_gaps(self):
        if not self.table:return
        cols=self.engine.columns(self.table); number,ok=QInputDialog.getItem(self,"Gaps / duplicates","Voucher number column",cols,0,False)
        if not ok:return
        group,ok=QInputDialog.getItem(self,"Gaps / duplicates","Group column (optional)",[""]+cols,0,False)
        rows=[dict(zip(cols,r)) for r in self.engine.query("SELECT * FROM "+qi(self.table))]; gaps,dups=gaps_and_duplicates(rows,number,group or None); self.result=gaps+dups; self.log.log(getpass.getuser(),"default","GAPS_DUPLICATES",{"table":self.table,"number":number,"group":group},found=len(self.result)); QMessageBox.information(self,"Result","Gaps: %d | Duplicates: %d"%(len(gaps),len(dups)))
    def run_sampling(self):
        if not self.table:return
        dialog=QDialog(self); form=QFormLayout(dialog); kind=QComboBox(); kind.addItems(["Random","MUS"]); size=QSpinBox(); size.setRange(1,100000); size.setValue(60); seed=QLineEdit("20260101"); amount=QComboBox(); amount.addItems(self.engine.columns(self.table)); form.addRow("Method",kind); form.addRow("Minimum/sample size",size); form.addRow("Random seed",seed); form.addRow("MUS amount column",amount); buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel); form.addRow(buttons); buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject)
        if dialog.exec()!=QDialog.Accepted:return
        cols=self.engine.columns(self.table); rows=[dict(zip(cols,r)) for r in self.engine.query("SELECT * FROM "+qi(self.table))]; result=mus_sample(rows,amount.currentText(),.95,size.value(),seed.text()) if kind.currentText()=="MUS" else random_sample(rows,size.value(),seed.text()); self.result=result; self.log.log(getpass.getuser(),"default","SAMPLING",{"table":self.table,"method":kind.currentText(),"size":size.value(),"amount":amount.currentText()},seed.text(),len(result)); QMessageBox.information(self,"Sampling","Selected %d rows; seed %s"%(len(result),seed.text()))
    def export_excel(self):
        path,_=QFileDialog.getSaveFileName(self,"Export audit report","audit_report.xlsx","Excel (*.xlsx)")
        if not path:return
        wb=Workbook(); summary=wb.active; summary.title="Summary & Audit Log"; summary.append(["Audit export",str(self.table)]); summary.append([]); summary.append(["Timestamp","User","Project","Action","Parameters","Seed","Found","Hash"])
        for row in self.log.entries(): summary.append(row)
        details=wb.create_sheet("Results");
        if self.result:
            keys=sorted(set().union(*(x.keys() for x in self.result if isinstance(x,dict)))); details.append(keys)
            for row in self.result: details.append([row.get(k,"") for k in keys])
        thin=Side(style="thin",color="B7C7D7")
        for sheet in wb.worksheets:
            for cell in sheet[1]: cell.font=Font(bold=True)
            for row in sheet.iter_rows():
                for cell in row: cell.border=Border(bottom=thin); cell.number_format="#,##0.00"
            sheet.freeze_panes="A2"
        wb.save(path); self.status.showMessage("Exported "+path)
def main():
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps); app=QApplication(sys.argv); app.setStyle("Fusion"); w=MainWindow(); w.show(); sys.exit(app.exec())
if __name__=="__main__": main()
