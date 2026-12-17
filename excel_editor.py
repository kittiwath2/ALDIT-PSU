"""Simple Thai-friendly spreadsheet editor built with tkinter only (plus openpyxl for XLSX)."""
import csv
import re
import tkinter as tk
import tkinter.font as tkfont
from tkinter import colorchooser, filedialog, messagebox, ttk

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill


ROWS, COLS = 30, 15
# Cell reference and range patterns (for example A1 and A1:A5).
CELL_RE = re.compile(r"\b([A-O](?:[1-9]|[12]\d|30))\b", re.IGNORECASE)
RANGE_RE = re.compile(r"([A-O](?:[1-9]|[12]\d|30)):([A-O](?:[1-9]|[12]\d|30))", re.IGNORECASE)


def column_name(index):
    return chr(ord("A") + index)


class ExcelEditor(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Thai Excel Editor")
        self.geometry("1460x850")
        self.minsize(1050, 620)
        self.cells, self.formulas, self.formats = {}, {}, {}
        self.selected = "A1"
        self.name_var, self.formula_var, self.status_var = tk.StringVar(value="พร้อมใช้งาน"), tk.StringVar(), tk.StringVar(value="พร้อมใช้งาน")
        self._make_menu()
        self._make_toolbar()
        self._make_grid()
        self.select("A1")

    def _make_menu(self):
        menu = tk.Menu(self)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="เปิด...", command=self.open_file, accelerator="Ctrl+O")
        file_menu.add_command(label="บันทึกเป็น Excel (.xlsx)...", command=lambda: self.save_file("xlsx"), accelerator="Ctrl+S")
        file_menu.add_command(label="ส่งออก CSV (.csv)...", command=lambda: self.save_file("csv"))
        file_menu.add_separator(); file_menu.add_command(label="ออก", command=self.destroy)
        menu.add_cascade(label="ไฟล์", menu=file_menu)
        self.config(menu=menu)
        self.bind_all("<Control-o>", lambda _e: self.open_file())
        self.bind_all("<Control-s>", lambda _e: self.save_file("xlsx"))

    def _make_toolbar(self):
        outer = tk.Frame(self, bg="#e9eef5", padx=8, pady=7)
        outer.pack(fill="x")
        self.name_box = ttk.Entry(outer, textvariable=self.name_var, width=9, justify="center")
        self.name_box.pack(side="left", padx=(0, 7)); self.name_box.bind("<Return>", self.goto_name)
        ttk.Separator(outer, orient="vertical").pack(side="left", fill="y", padx=5)
        for text, action in (("B", lambda: self.toggle("bold")), ("I", lambda: self.toggle("italic")), ("U", lambda: self.toggle("underline"))):
            tk.Button(outer, text=text, command=action, width=3, font=("Segoe UI", 10, "bold" if text == "B" else "normal")).pack(side="left", padx=1)
        tk.Button(outer, text="A สี", command=lambda: self.pick_color("foreground"), padx=7).pack(side="left", padx=(8, 1))
        tk.Button(outer, text="พื้นหลัง", command=lambda: self.pick_color("background"), padx=7).pack(side="left", padx=1)
        ttk.Separator(outer, orient="vertical").pack(side="left", fill="y", padx=7)
        for text, align in (("ชิดซ้าย", "left"), ("กึ่งกลาง", "center"), ("ชิดขวา", "right")):
            tk.Button(outer, text=text, command=lambda a=align: self.set_format("align", a), padx=6).pack(side="left", padx=1)
        ttk.Separator(outer, orient="vertical").pack(side="left", fill="y", padx=7)
        for text, fmt in (("1,000.00", "number"), ("฿ 1,000.00", "currency"), ("50%", "percent")):
            tk.Button(outer, text=text, command=lambda f=fmt: self.set_format("number", f), padx=6).pack(side="left", padx=1)
        formula = ttk.Entry(outer, textvariable=self.formula_var)
        formula.pack(side="left", fill="x", expand=True, padx=(12, 0))
        formula.bind("<Return>", self.apply_formula_bar)
        tk.Label(self, textvariable=self.status_var, bg="#12355b", fg="white", anchor="w", padx=10).pack(side="bottom", fill="x")

    def _make_grid(self):
        container = tk.Frame(self, bg="#c9d3df")
        container.pack(fill="both", expand=True)
        canvas = tk.Canvas(container, bg="#f8fafc", highlightthickness=0)
        scroll_y = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        scroll_x = ttk.Scrollbar(container, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
        scroll_y.pack(side="right", fill="y"); scroll_x.pack(side="bottom", fill="x"); canvas.pack(side="left", fill="both", expand=True)
        sheet = tk.Frame(canvas, bg="#d9e2ec")
        canvas.create_window((0, 0), window=sheet, anchor="nw")
        sheet.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        tk.Label(sheet, text="", width=5, bg="#d9e2ec").grid(row=0, column=0, sticky="nsew")
        for col in range(COLS):
            tk.Label(sheet, text=column_name(col), width=15, bg="#d9e2ec", font=("Segoe UI", 10, "bold"), relief="ridge").grid(row=0, column=col + 1, sticky="nsew")
        for row in range(1, ROWS + 1):
            tk.Label(sheet, text=row, width=5, bg="#d9e2ec", font=("Segoe UI", 10, "bold"), relief="ridge").grid(row=row, column=0, sticky="nsew")
            for col in range(COLS):
                address = f"{column_name(col)}{row}"
                cell = tk.Entry(sheet, width=16, relief="solid", bd=1, font=("Tahoma", 10))
                cell.grid(row=row, column=col + 1, sticky="nsew", padx=1, pady=1, ipady=4)
                cell.bind("<FocusIn>", lambda _e, addr=address: self.select(addr))
                cell.bind("<Return>", lambda _e, addr=address: self.commit(addr))
                cell.bind("<FocusOut>", lambda _e, addr=address: self.commit(addr, quiet=True))
                cell.bind("<Up>", lambda e, addr=address: self.move(addr, -1, 0))
                cell.bind("<Down>", lambda e, addr=address: self.move(addr, 1, 0))
                cell.bind("<Left>", lambda e, addr=address: self.move(addr, 0, -1))
                cell.bind("<Right>", lambda e, addr=address: self.move(addr, 0, 1))
                self.cells[address] = cell

    def select(self, address):
        if address not in self.cells: return
        self.selected = address; self.name_var.set(address)
        self.formula_var.set(self.formulas.get(address, self.cells[address].get()))
        for addr, cell in self.cells.items():
            cell.configure(highlightthickness=2 if addr == address else 0, highlightbackground="#1f6feb", highlightcolor="#1f6feb")

    def goto_name(self, _event=None):
        address = self.name_var.get().strip().upper()
        if address in self.cells: self.cells[address].focus_set(); self.select(address)
        else: self.status_var.set("ไม่พบเซลล์: " + address)

    def move(self, address, row_delta, col_delta):
        col, row = ord(address[0]) - 65 + col_delta, int(address[1:]) + row_delta
        target = f"{column_name(col)}{row}" if 0 <= col < COLS and 1 <= row <= ROWS else address
        self.cells[target].focus_set(); self.select(target)
        return "break"

    def commit(self, address, quiet=False):
        raw = self.cells[address].get()
        if raw.startswith("="): self.formulas[address] = raw
        else: self.formulas.pop(address, None)
        self.recalculate()
        if not quiet: self.status_var.set("คำนวณแล้ว")

    def apply_formula_bar(self, _event=None):
        self.cells[self.selected].delete(0, "end"); self.cells[self.selected].insert(0, self.formula_var.get())
        self.commit(self.selected); self.cells[self.selected].focus_set()

    def values_in_range(self, start, end, stack):
        c1, r1, c2, r2 = ord(start[0]) - 65, int(start[1:]), ord(end[0]) - 65, int(end[1:])
        return [self.value(f"{column_name(c)}{r}", stack) for r in range(min(r1,r2), max(r1,r2)+1) for c in range(min(c1,c2), max(c1,c2)+1)]

    def value(self, address, stack=None):
        stack = set() if stack is None else stack
        if address in stack: return 0
        raw = self.formulas.get(address)
        if raw: return self.evaluate(raw[1:], stack | {address})
        text = self.cells[address].get().replace(",", "")
        try: return float(text) if text else 0
        except ValueError: return text

    def evaluate(self, expression, stack):
        try:
            def range_fn(match): return repr(self.values_in_range(match.group(1).upper(), match.group(2).upper(), stack))
            exp = RANGE_RE.sub(range_fn, expression)
            exp = re.sub(r"\bSUM\(", "sum(", exp, flags=re.I); exp = re.sub(r"\bAVERAGE\(", "avg(", exp, flags=re.I)
            exp = re.sub(r"\bCOUNT\(", "count(", exp, flags=re.I); exp = re.sub(r"\bMAX\(", "maxv(", exp, flags=re.I); exp = re.sub(r"\bMIN\(", "minv(", exp, flags=re.I)
            exp = re.sub(r"\bIF\(", "iff(", exp, flags=re.I).replace("=", "==").replace(">==", ">=").replace("<==", "<=").replace("!==", "!=")
            exp = CELL_RE.sub(lambda m: repr(self.value(m.group(1).upper(), stack)), exp)
            def flat(items): return [x for item in items for x in (item if isinstance(item, list) else [item]) if isinstance(x, (int, float))]
            return eval(exp, {"__builtins__": {}}, {"sum": lambda *x: sum(flat(x)), "avg": lambda *x: sum(flat(x))/len(flat(x)) if flat(x) else 0, "count": lambda *x: len(flat(x)), "maxv": lambda *x: max(flat(x)) if flat(x) else 0, "minv": lambda *x: min(flat(x)) if flat(x) else 0, "iff": lambda condition, yes, no: yes if condition else no})
        except Exception: return "#ERROR!"

    def recalculate(self):
        for address in self.formulas:
            result = self.value(address)
            cell = self.cells[address]; cell.delete(0, "end"); cell.insert(0, self.display(result, self.formats.get(address, {}).get("number")))

    def display(self, value, number_format=None):
        if not isinstance(value, (int, float)): return str(value)
        if number_format == "currency": return f"฿{value:,.2f}"
        if number_format == "percent": return f"{value:.0%}"
        if number_format == "number": return f"{value:,.2f}"
        return str(int(value)) if value == int(value) else str(value)

    def set_format(self, key, value):
        fmt = self.formats.setdefault(self.selected, {"bold": False, "italic": False, "underline": False, "foreground": "#000000", "background": "#ffffff", "align": "left", "number": None})
        fmt[key] = value; self.apply_style(self.selected); self.recalculate()

    def toggle(self, key): self.set_format(key, not self.formats.setdefault(self.selected, {}).get(key, False))
    def pick_color(self, key):
        color = colorchooser.askcolor(parent=self)[1]
        if color: self.set_format(key, color)

    def apply_style(self, address):
        fmt = self.formats.setdefault(address, {"bold": False, "italic": False, "underline": False, "foreground": "#000000", "background": "#ffffff", "align": "left", "number": None})
        self.cells[address].configure(font=tkfont.Font(family="Tahoma", size=10, weight="bold" if fmt["bold"] else "normal", slant="italic" if fmt["italic"] else "roman", underline=fmt["underline"]), fg=fmt["foreground"], bg=fmt["background"], justify=fmt["align"])

    def save_file(self, kind):
        path = filedialog.asksaveasfilename(defaultextension="." + kind, filetypes=[("Excel workbook", "*.xlsx")] if kind == "xlsx" else [("CSV", "*.csv")])
        if not path: return
        if kind == "csv":
            with open(path, "w", newline="", encoding="utf-8-sig") as file: csv.writer(file).writerows([[self.cells[f"{column_name(c)}{r}"].get() for c in range(COLS)] for r in range(1, ROWS+1)])
        else:
            book=Workbook(); sheet=book.active; sheet.title="Sheet1"
            for address, cell in self.cells.items():
                row, col = int(address[1:]), ord(address[0])-64; sheet.cell(row, col).value=self.formulas.get(address, cell.get())
                fmt=self.formats.get(address, {}); target=sheet.cell(row,col)
                target.font=Font(name="Tahoma", bold=fmt.get("bold",False), italic=fmt.get("italic",False), underline="single" if fmt.get("underline") else None, color=fmt.get("foreground","000000").replace("#",""))
                target.fill=PatternFill("solid", fgColor=fmt.get("background","FFFFFF").replace("#","")); target.alignment=Alignment(horizontal=fmt.get("align","left"))
                target.number_format={"number":"#,##0.00", "currency":"฿#,##0.00", "percent":"0%"}.get(fmt.get("number"), "General")
            book.save(path)
        self.status_var.set("บันทึกแล้ว: " + path)

    def open_file(self):
        path=filedialog.askopenfilename(filetypes=[("Excel workbook", "*.xlsx"), ("CSV", "*.csv")])
        if not path:return
        self.formulas.clear(); self.formats.clear()
        if path.lower().endswith(".csv"):
            with open(path, encoding="utf-8-sig") as file: data=list(csv.reader(file))
            for r, row in enumerate(data[:ROWS], 1):
                for c, value in enumerate(row[:COLS]): self.cells[f"{column_name(c)}{r}"].delete(0,"end"); self.cells[f"{column_name(c)}{r}"].insert(0,value)
        else:
            sheet=load_workbook(path, data_only=False).active
            for r in range(1, ROWS+1):
                for c in range(1, COLS+1):
                    addr=f"{column_name(c-1)}{r}"; source=sheet.cell(r,c); value="" if source.value is None else str(source.value); self.cells[addr].delete(0,"end"); self.cells[addr].insert(0,value)
                    if value.startswith("="): self.formulas[addr]=value
                    self.formats[addr]={"bold":source.font.bold,"italic":source.font.italic,"underline":bool(source.font.underline),"foreground":"#"+((source.font.color.rgb[-6:] if source.font.color and source.font.color.type == "rgb" else "000000")),"background":"#"+((source.fill.fgColor.rgb[-6:] if source.fill.fgColor and source.fill.fgColor.type == "rgb" else "FFFFFF")),"align":source.alignment.horizontal or "left","number":None}; self.apply_style(addr)
        self.recalculate(); self.status_var.set("เปิดไฟล์แล้ว: " + path)


if __name__ == "__main__":
    ExcelEditor().mainloop()
