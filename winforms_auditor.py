"""Classic MDI cooperative-audit UI built with Python and .NET Windows Forms.

Install once:  python -m pip install pythonnet
Run:           python winforms_auditor.py
"""
import clr

clr.AddReference("System.Windows.Forms")
clr.AddReference("System.Drawing")

from System.Drawing import Color, Font, FontStyle, Size, Point
from System.Windows.Forms import (
    Application, BorderStyle, Button, CheckBox, ComboBox, DataGridView,
    DataGridViewAutoSizeColumnsMode, DialogResult, DockStyle, Form,
    FormWindowState, Label, ListBox, MenuStrip, MessageBox, MessageBoxButtons,
    MessageBoxIcon, Panel, TextBox, ToolStrip, ToolStripButton, ToolStripItemDisplayStyle,
    ToolStripTextDirection, ToolStripMenuItem, ToolStripLayoutStyle, TextImageRelation, ComboBoxStyle
)


def add_log(log, text):
    log.Items.Add(text)
    log.TopIndex = log.Items.Count - 1


def ui(control_type, **properties):
    """Create a WinForms control; pythonnet requires properties after construction."""
    control = control_type()
    for name, value in properties.items():
        setattr(control, name, value)
    return control


class ChildBase(Form):
    def __init__(self, parent, title):
        Form.__init__(self)
        self.MdiParent = parent
        self.Text = title
        self.Width, self.Height = 950, 620
        self.BackColor = Color.FromArgb(240, 240, 240)

    def header(self, text):
        label = ui(Label, Text=text, Font=Font("Tahoma", 16, FontStyle.Bold), AutoSize=True)
        label.Location = Point(22, 18)
        self.Controls.Add(label)
        return label

    def make_log(self, y):
        log = ui(ListBox, Location=Point(22, y), Size=Size(875, 130), BorderStyle=BorderStyle.FixedSingle)
        self.Controls.Add(log)
        return log


class FormHolidaySetting(ChildBase):
    def __init__(self, parent):
        ChildBase.__init__(self, parent, "กำหนดวันหยุดทำการ")
        self.header("กำหนดวันหยุดทำการ")
        ui(Label, Text="ปี พ.ศ.", Location=Point(25, 70), AutoSize=True).Parent = self
        self.year = ui(ComboBox, Location=Point(95, 66), Width=110, DropDownStyle=ComboBoxStyle.DropDownList)
        self.year.Items.AddRange(["2568", "2569", "2570"]); self.year.SelectedIndex = 1
        self.Controls.Add(self.year)
        self.closed = ui(CheckBox, Text="วันหยุดทั้งสหกรณ์", Location=Point(230, 68), AutoSize=True)
        self.Controls.Add(self.closed)
        ui(Label, Text="รายละเอียด", Location=Point(25, 104), AutoSize=True).Parent = self
        self.detail = ui(TextBox, Location=Point(95, 100), Width=360)
        self.Controls.Add(self.detail)
        self.grid = ui(DataGridView, Location=Point(22, 145), Size=Size(875, 240), BackgroundColor=Color.White,
                                 AutoSizeColumnsMode=DataGridViewAutoSizeColumnsMode.Fill, AllowUserToAddRows=False)
        self.grid.Columns.Add("date", "วันที่")
        self.grid.Columns.Add("description", "รายละเอียด")
        self.grid.Columns.Add("status", "สถานะ")
        self.Controls.Add(self.grid)
        self.log = self.make_log(440)
        self.make_buttons(402)

    def make_buttons(self, y):
        for text, x, handler in [("เพิ่ม", 22, self.add), ("แก้ไข", 108, self.edit), ("ลบ", 194, self.delete), ("ยกเลิก", 280, self.cancel)]:
            button = ui(Button, Text=text, Location=Point(x, y), Size=Size(76, 30))
            button.Click += handler; self.Controls.Add(button)

    def add(self, sender, event):
        detail = self.detail.Text.strip() or "วันหยุดพิเศษ"
        self.grid.Rows.Add("01/01/" + self.year.Text, detail, "วันหยุด")
        add_log(self.log, "เพิ่มรายการ: " + detail)

    def edit(self, sender, event):
        if self.grid.CurrentRow is None: return
        self.grid.CurrentRow.Cells[1].Value = self.detail.Text.strip() or "แก้ไขวันหยุด"
        add_log(self.log, "แก้ไขรายการที่เลือก")

    def delete(self, sender, event):
        if self.grid.CurrentRow is None: return
        if MessageBox.Show("ต้องการลบรายการที่เลือกหรือไม่?", "ยืนยัน", MessageBoxButtons.YesNo, MessageBoxIcon.Question) == DialogResult.Yes:
            self.grid.Rows.Remove(self.grid.CurrentRow); add_log(self.log, "ลบรายการแล้ว")

    def cancel(self, sender, event):
        self.detail.Text = ""; add_log(self.log, "ยกเลิกการแก้ไข")


class FormYearEndClose(ChildBase):
    def __init__(self, parent):
        ChildBase.__init__(self, parent, "ประมวลผลปิดสิ้นปี")
        self.header("ประมวลผลปิดสิ้นปี")
        ui(Label, Text="ปีบัญชี", Location=Point(25, 70), AutoSize=True).Parent = self
        self.year = ui(ComboBox, Location=Point(90, 66), Width=120, DropDownStyle=ComboBoxStyle.DropDownList)
        self.year.Items.AddRange(["2568", "2569", "2570"]); self.year.SelectedIndex = 1; self.Controls.Add(self.year)
        self.confirm = ui(CheckBox, Text="ยืนยันการประมวลผลสิ้นปี", Location=Point(235, 68), AutoSize=True); self.Controls.Add(self.confirm)
        self.grid = ui(DataGridView, Location=Point(22, 110), Size=Size(875, 260), BackgroundColor=Color.White,
                                 AutoSizeColumnsMode=DataGridViewAutoSizeColumnsMode.Fill, AllowUserToAddRows=False)
        self.grid.Columns.Add("step", "ขั้นตอน") ; self.grid.Columns.Add("state", "สถานะ")
        for step in ["ตรวจสอบยอดคงเหลือ", "ปิดงวดบัญชี", "จัดเตรียมปีบัญชีใหม่"]: self.grid.Rows.Add(step, "รอประมวลผล")
        self.Controls.Add(self.grid)
        self.log = self.make_log(430)
        run = ui(Button, Text="ประมวลผล", Location=Point(22, 390), Size=Size(95, 30)); run.Click += self.process; self.Controls.Add(run)
        cancel = ui(Button, Text="ยกเลิก", Location=Point(125, 390), Size=Size(80, 30)); cancel.Click += self.cancel; self.Controls.Add(cancel)

    def process(self, sender, event):
        if not self.confirm.Checked:
            MessageBox.Show("กรุณาติ๊กยืนยันก่อนประมวลผล", "แจ้งเตือน", MessageBoxButtons.OK, MessageBoxIcon.Warning); return
        if MessageBox.Show("ยืนยันประมวลผลปิดสิ้นปี?", "ยืนยัน", MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes: return
        for row in self.grid.Rows:
            if not row.IsNewRow: row.Cells[1].Value = "สำเร็จ"
        add_log(self.log, "ประมวลผลปีบัญชี " + self.year.Text + " สำเร็จ")
        MessageBox.Show("ประมวลผลเสร็จสิ้น", "สำเร็จ", MessageBoxButtons.OK, MessageBoxIcon.Information)

    def cancel(self, sender, event):
        self.confirm.Checked = False; add_log(self.log, "ยกเลิกการประมวลผล")


class FormModuleMenu(ChildBase):
    """Reusable MDI child shown when a user enters a main work module."""
    def __init__(self, parent, title, actions):
        ChildBase.__init__(self, parent, title)
        self.header(title)
        ui(Label, Text="เลือกรายการทำงาน", Location=Point(25, 70), AutoSize=True).Parent = self
        self.actions = ui(ListBox, Location=Point(25, 95), Size=Size(380, 320))
        for action in actions: self.actions.Items.Add(action)
        self.actions.DoubleClick += self.run_action
        self.Controls.Add(self.actions)
        run = ui(Button, Text="เปิดรายการ", Location=Point(25, 435), Size=Size(100, 30)); run.Click += self.run_action; self.Controls.Add(run)
        self.log = self.make_log(480)

    def run_action(self, sender, event):
        if self.actions.SelectedItem is None:
            MessageBox.Show("กรุณาเลือกรายการ", "ระบบงานสหกรณ์", MessageBoxButtons.OK, MessageBoxIcon.Information); return
        text = str(self.actions.SelectedItem)
        add_log(self.log, "เปิดเมนู: " + text)
        MessageBox.Show("เปิดรายการ “%s”" % text, "ระบบงานสหกรณ์", MessageBoxButtons.OK, MessageBoxIcon.Information)


class MainForm(Form):
    def __init__(self):
        Form.__init__(self)
        self.Text = "ระบบตรวจสอบข้อมูลระบบงานสหกรณ์"
        self.IsMdiContainer = True
        self.WindowState = FormWindowState.Maximized
        self.Font = Font("Tahoma", 9)
        self.build_menu(); self.build_toolbar()

    def open_child(self, child_type):
        for child in self.MdiChildren:
            if isinstance(child, child_type): child.Activate(); return
        child_type(self).Show()

    def open_module(self, title, actions):
        FormModuleMenu(self, title, actions).Show()

    def build_menu(self):
        menu = MenuStrip()
        modules = {
            "1. ระบบงานประจำวัน": ["รับฝากเงิน", "ถอนเงิน", "โอนเงิน", "สอบถามยอดคงเหลือ"],
            "2. งานสิ้นวัน": ["ตรวจสอบรายการประจำวัน", "ประมวลผลสิ้นวัน", "พิมพ์รายงานสิ้นวัน"],
            "3. แก้ไขข้อมูล": ["แก้ไขข้อมูลสมาชิก", "แก้ไขข้อมูลบัญชี", "แก้ไขรายการ"],
            "4. งานประจำเดือน": ["คำนวณดอกเบี้ย", "สรุปรายงานประจำเดือน"],
            "5. งานประจำปี": ["กำหนดวันหยุดทำการ", "ปิดสิ้นปี"],
            "6. กำหนดค่าเริ่มต้น": ["กำหนดประเภทเงินฝาก", "กำหนดรหัสระบบ"],
            "7. อื่นๆ": ["นำเข้าข้อมูล", "ส่งออกข้อมูล", "ตรวจสอบข้อมูล"],
            "8. ทะเบียนสมาชิก": ["เพิ่มสมาชิก", "แก้ไขสมาชิก", "รายงานทะเบียนสมาชิก"],
            "9. ระบบตรวจสอบข้อมูล": ["เชื่อมต่อฐานข้อมูล", "กำหนดงวดตรวจสอบ", "LOAN: SQL_MEM-01", "SAVING: SQL_DEP-01", "SAVING: SQL_DEP-02", "GLCOOP: SQL_GL-01"],
        }
        for title, actions in modules.items():
            item = ToolStripMenuItem(title)
            if title.startswith("5."):
                holiday = ToolStripMenuItem("กำหนดวันหยุดทำการ"); holiday.Click += lambda s,e: self.open_child(FormHolidaySetting)
                year_end = ToolStripMenuItem("ปิดสิ้นปี"); year_end.Click += lambda s,e: self.open_child(FormYearEndClose)
                item.DropDownItems.Add(holiday); item.DropDownItems.Add(year_end)
            else:
                for action in actions:
                    child = ToolStripMenuItem(action)
                    child.Click += lambda s,e,t=title,a=actions: self.open_module(t, a)
                    item.DropDownItems.Add(child)
            menu.Items.Add(item)
        self.MainMenuStrip = menu; self.Controls.Add(menu)

    def build_toolbar(self):
        bar = ui(ToolStrip, Dock=DockStyle.Left, TextDirection=ToolStripTextDirection.Horizontal)
        bar.LayoutStyle = ToolStripLayoutStyle.VerticalStackWithOverflow
        for text in ["ฉุกเฉิน", "จ่ายเงินกู้", "ชำระหนี้", "หมุนเวียน", "ปันผล", "คำร้อง", "สอบถาม", "ออก"]:
            button = ToolStripButton()
            button.Text = text
            button.DisplayStyle = ToolStripItemDisplayStyle.Text
            button.TextImageRelation = TextImageRelation.ImageAboveText
            if text == "ออก": button.Click += lambda s,e: self.Close()
            elif text == "คำร้อง": button.Click += lambda s,e: self.open_child(FormHolidaySetting)
            elif text == "ปันผล": button.Click += lambda s,e: self.open_child(FormYearEndClose)
            else: button.Click += lambda s,e,t=text: MessageBox.Show("เปิดเมนู " + t, "ระบบงานสหกรณ์")
            bar.Items.Add(button)
        self.Controls.Add(bar)


if __name__ == "__main__":
    Application.EnableVisualStyles()
    Application.Run(MainForm())
