"""Native Windows screens for setup, update, and rollback."""

import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
import webbrowser


TITLE = "CRM 数据更新助手"
DRIVER = "ODBC Driver 18 for SQL Server"
SQL_DOWNLOAD = "https://www.microsoft.com/sql-server/sql-server-downloads"
ODBC_DOWNLOAD = "https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server"
SETTINGS = ("sql_instance", "driver", "backup_dir", "data_dir", "report_dir", "reader_login", "adapter_profile", "existing_copy")
STEP_NAMES = ("选择本机实例", "选择数据目录", "验证并保存")


def check_lines(result, secret=None):
    labels = {"PASS": "通过", "OK": "通过", "FAIL": "失败", "ERROR": "失败",
              "WARN": "待确认", "WARNING": "待确认", "PENDING": "待配置", "BLOCKED": "阻塞"}
    for item in result.get("checks", []):
        status = str(item.get("status", "")).upper()
        line = f"[{labels.get(status, status)}] {item.get('name', '')}  {item.get('detail', '')}".strip()
        yield line.replace(secret, "[已隐藏]") if secret else line


def log_box(parent, height):
    return scrolledtext.ScrolledText(parent, height=height, wrap="word", state="disabled", relief="flat",
                                     bg="#f5f7fa", fg="#172b43", padx=10, pady=9)


def append(box, message):
    box.configure(state="normal")
    box.insert("end", str(message) + "\n")
    box.see("end")
    box.configure(state="disabled")


def clear(box):
    box.configure(state="normal")
    box.delete("1.0", "end")
    box.configure(state="disabled")


class Desktop:
    def __init__(self, root, controller):
        self.root = root
        self.controller = controller
        self.busy = False
        self.wizard = None
        self.events = SimpleQueue()
        self.config_error = None
        try:
            self.settings = controller.load() or {}
        except (OSError, ValueError, RuntimeError) as exc:
            self.settings = {}
            self.config_error = str(exc)

        root.title(TITLE)
        root.geometry("880x650")
        root.minsize(760, 550)
        root.protocol("WM_DELETE_WINDOW", self.close)
        style = ttk.Style(root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 21, "bold"), foreground="#153451")
        style.configure("Hint.TLabel", foreground="#455a70", font=("Microsoft YaHei UI", 10))
        style.configure("Section.TLabel", font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("Action.TButton", padding=(13, 8))

        panel = ttk.Frame(root, padding=24)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(panel, text="从已下载的CRM 备份恢复本机副本，验证通过后发布给 MCP。", style="Hint.TLabel").pack(anchor="w", pady=(4, 16))
        self.summary = tk.StringVar()
        ttk.Label(panel, textvariable=self.summary, wraplength=740, justify="left").pack(anchor="w")
        actions = ttk.Frame(panel)
        actions.pack(fill="x", pady=(14, 14))
        self.buttons = {}
        for text, command in (("检查并更新", self.update), ("环境检查", self.check), ("回退快照", self.rollback),
                              ("配置向导", self.setup), ("MCP 接入", self.show_mcp), ("打开报告目录", self.open_reports)):
            button = ttk.Button(actions, text=text, command=command, style="Action.TButton")
            button.pack(side="left", padx=(0, 6))
            self.buttons[text] = button
        self.output = log_box(panel, 12)
        self.output.pack(fill="both", expand=True)
        footer = ttk.Frame(panel)
        footer.pack(fill="x", pady=(12, 0))
        self.status = tk.StringVar(value="等待操作")
        ttk.Label(footer, textvariable=self.status, style="Hint.TLabel").pack(side="left")
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=160)
        self.progress.pack(side="right")
        self.refresh()
        root.after(80, self.poll)
        if not self.settings:
            if self.config_error:
                append(self.output, self.config_error)
            root.after_idle(self.setup)

    def refresh(self):
        if self.settings:
            instance = self.settings.get("sql_instance") or "默认实例"
            self.summary.set(f"本机实例  {instance}\n备份目录  {self.settings.get('backup_dir', '')}\n报告目录  {self.settings.get('report_dir', '')}")
        else:
            self.summary.set("首次使用，请完成本机配置向导。")
        for label, button in self.buttons.items():
            enabled = not self.busy and (bool(self.settings) or label == "配置向导")
            button.configure(state="normal" if enabled else "disabled")

    def work(self, label, operation, done, failed=None, output=None, redact=None):
        if self.busy:
            return
        self.busy = True
        self.status.set(label)
        self.progress.start(14)
        self.refresh()
        self.job = (done, failed, output or self.output)

        def clean(value):
            text = str(value)
            return text.replace(redact, "[已隐藏]") if redact else text

        def run_job():
            try:
                value = operation(lambda line: self.events.put(("progress", clean(line))))
            except Exception as exc:
                self.events.put(("error", clean(exc)))
            else:
                self.events.put(("done", value))

        Thread(target=run_job, daemon=True).start()

    def poll(self):
        while True:
            try:
                event, data = self.events.get_nowait()
            except Empty:
                break
            done, failed, output = self.job
            if event == "progress":
                append(output, data)
                continue
            self.busy = False
            self.progress.stop()
            self.status.set("操作完成" if event == "done" else "操作未完成")
            self.refresh()
            if event == "done":
                done(data)
            elif failed:
                failed(data)
            else:
                append(output, data)
                messagebox.showerror(TITLE, data, parent=self.root)
        self.root.after(80, self.poll)

    def close(self):
        if self.busy:
            messagebox.showinfo(TITLE, "当前操作正在进行，请等待结果。", parent=self.wizard.window if self.wizard else self.root)
        else:
            self.root.destroy()

    def setup(self):
        if self.wizard:
            self.wizard.window.lift()
        elif not self.busy:
            self.wizard = Setup(self)

    def display_check(self, result):
        for line in check_lines(result):
            append(self.output, line)
        self.status.set("环境检查通过" if result.get("ok") else "请处理环境检查结果")

    def check(self):
        clear(self.output)
        self.work("正在检查本机环境…", lambda notify: self.controller.preflight(self.settings, check_backup=True), self.display_check)

    def display_update(self, result):
        labels = {"UPDATED": "更新成功", "ROLLED_BACK": "已回退", "ALREADY_PROCESSED": "当前备份已处理",
                  "OLDER_BACKUP": "没有更新的备份", "FAILED": "更新失败", "BLOCKED": "未切换快照"}
        state = str(result.get("status", "")).upper()
        self.status.set(labels.get(state, state or "请查看运行结果"))
        append(self.output, self.status.get())
        for field, title in (("snapshot_id", "快照"), ("backup_file", "备份文件"), ("backup_finished_at", "备份完成时间"),
                             ("report", "报告"), ("report_path", "报告路径"), ("error", "原因"), ("message", "结果说明")):
            if result.get(field):
                append(self.output, f"{title}  {result[field]}")

    def update(self):
        clear(self.output)
        self.work("正在检查备份和更新副本…", self.controller.update, self.display_update)

    def rollback(self):
        if not messagebox.askyesno(TITLE, "将新查询切回上一有效快照？已固定的任务仍读取各自的快照。", parent=self.root):
            return
        clear(self.output)
        self.work("正在验证并回退快照…", self.controller.rollback, self.display_update)

    def open_reports(self):
        folder = self.settings.get("report_dir")
        if not folder or not Path(folder).is_dir():
            messagebox.showinfo(TITLE, "报告目录尚未生成。", parent=self.root)
            return
        try:
            os.startfile(folder)
        except OSError as exc:
            messagebox.showerror(TITLE, str(exc), parent=self.root)

    def show_mcp(self):
        try:
            snippet = self.controller.mcp_configuration()
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showerror(TITLE, str(exc), parent=self.root)
            return
        content = snippet if isinstance(snippet, str) else json.dumps(snippet, ensure_ascii=False, indent=2)
        dialog = tk.Toplevel(self.root)
        dialog.title("MCP 接入配置")
        dialog.transient(self.root)
        dialog.geometry("690x390")
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="本机 stdio 配置", style="Section.TLabel").pack(anchor="w")
        ttk.Label(body, text="复制给支持本地 stdio 的 MCP 客户端。查询需要先发布通过验证的快照。", wraplength=650).pack(anchor="w", pady=8)
        box = log_box(body, 10)
        box.pack(fill="both", expand=True)
        append(box, content)

        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            button.configure(text="已复制")

        button = ttk.Button(body, text="复制配置", command=copy)
        button.pack(anchor="e", pady=(10, 0))


class Setup:
    def __init__(self, desktop):
        self.desktop = desktop
        self.controller = desktop.controller
        self.window = tk.Toplevel(desktop.root)
        self.window.title("CRM 数据更新助手 · 本机配置向导")
        self.window.geometry("800x650")
        self.window.minsize(690, 570)
        self.window.transient(desktop.root)
        self.window.grab_set()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.initial = {**self.controller.default_settings(), **desktop.settings}
        self.values = {key: tk.StringVar(self.window, value=self.initial.get(key) or (DRIVER if key == "driver" else "")) for key in SETTINGS}
        self.password = tk.StringVar(self.window)
        self.step = 0

        outer = ttk.Frame(self.window, padding=22)
        outer.pack(fill="both", expand=True)
        self.heading = ttk.Label(outer, style="Title.TLabel")
        self.heading.pack(anchor="w", pady=(0, 13))
        self.body = ttk.Frame(outer)
        self.body.pack(fill="both", expand=True)
        self.pages = [ttk.Frame(self.body) for _ in STEP_NAMES]
        self.instance_page()
        self.directories_page()
        self.verify_page()

        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(16, 0))
        self.import_button = ttk.Button(footer, text="导入部署模板", command=self.import_template)
        self.import_button.pack(side="left", padx=(0, 6))
        self.export_button = ttk.Button(footer, text="导出部署模板", command=self.export_template)
        self.export_button.pack(side="left")
        self.next_button = ttk.Button(footer, text="下一步", command=self.next)
        self.next_button.pack(side="right")
        self.back_button = ttk.Button(footer, text="上一步", command=lambda: self.show(self.step - 1))
        self.back_button.pack(side="right", padx=8)
        self.show(0)
        self.window.after_idle(self.detect)

    def instance_page(self):
        page = self.pages[0]
        page.columnconfigure(1, weight=1)
        ttk.Label(page, text="用当前 Windows 身份连接本机 SQL Server 并检查恢复权限。", style="Hint.TLabel", wraplength=720).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))
        ttk.Label(page, text="本机 SQL 实例").grid(row=1, column=0, sticky="w", padx=(0, 10))
        self.instances = ttk.Combobox(page, textvariable=self.values["sql_instance"])
        self.instances.grid(row=1, column=1, sticky="ew", pady=5)
        self.detect_button = ttk.Button(page, text="重新检测", command=self.detect)
        self.detect_button.grid(row=1, column=2, padx=(8, 0))
        self.entry(page, 2, "ODBC 驱动", self.values["driver"])
        self.entry(page, 3, "MCP 读取账号", self.values["reader_login"])
        self.entry(page, 4, "读取账号密码", self.password, show="•")
        self.entry(page, 5, "已有本地只读恢复副本（可选）", self.values["existing_copy"])
        ttk.Label(page, text="读取账号使用本机 Windows 身份。已有本机凭据时可留空，填写的新密码由 Windows 加密保存。", wraplength=710, style="Hint.TLabel").grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 10))
        self.detection = log_box(page, 7)
        self.detection.grid(row=7, column=0, columnspan=3, sticky="nsew")
        page.rowconfigure(7, weight=1)
        links = ttk.Frame(page)
        links.grid(row=8, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Button(links, text="SQL Server 官方下载", command=lambda: webbrowser.open(SQL_DOWNLOAD)).pack(side="left", padx=(0, 8))
        ttk.Button(links, text="ODBC 驱动官方安装说明", command=lambda: webbrowser.open(ODBC_DOWNLOAD)).pack(side="left")

    def directories_page(self):
        page = self.pages[1]
        page.columnconfigure(1, weight=1)
        ttk.Label(page, text="把备份、数据库文件和报告放在各自的目录。", style="Hint.TLabel").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))
        for row, (key, title) in enumerate((("backup_dir", "备份文件夹"), ("data_dir", "数据库文件目录"), ("report_dir", "报告目录"), ("adapter_profile", "企业适配包")), start=1):
            self.entry(page, row, title, self.values[key])
            ttk.Button(page, text="选择…", command=lambda field=key: self.choose(field)).grid(row=row, column=2, padx=(8, 0))
        ttk.Label(page, text="备份目录及数据库文件目录需要本机 SQL Server 服务可以访问。企业适配包用于核对备份来源和已审核的业务字段。", style="Hint.TLabel", wraplength=700).grid(row=5, column=0, columnspan=3, sticky="w", pady=16)

    def verify_page(self):
        page = self.pages[2]
        ttk.Label(page, text="执行真实连接、服务状态、备份、磁盘空间及读取身份检查。通过后保存到此电脑。", style="Hint.TLabel", wraplength=700).pack(anchor="w", pady=(0, 10))
        self.review = tk.StringVar(self.window)
        ttk.Label(page, textvariable=self.review, justify="left", wraplength=730).pack(anchor="w", pady=(0, 10))
        config_path = getattr(self.controller, "config_path", self.initial.get("config_path"))
        if config_path:
            ttk.Label(page, text=f"本机配置  {config_path}", style="Hint.TLabel", wraplength=730).pack(anchor="w", pady=(0, 8))
        self.checks = log_box(page, 12)
        self.checks.pack(fill="both", expand=True)

    @staticmethod
    def entry(page, row, title, variable, **options):
        ttk.Label(page, text=title).grid(row=row, column=0, sticky="w", padx=(0, 10))
        ttk.Entry(page, textvariable=variable, **options).grid(row=row, column=1, sticky="ew", pady=5)

    def choose(self, field):
        if self.desktop.busy:
            return
        if field == "adapter_profile":
            selected = filedialog.askopenfilename(parent=self.window, title="选择审核过的企业适配包", filetypes=[("企业适配包", "*.zip"), ("所有文件", "*.*")])
        else:
            path = self.values[field].get()
            options = {"initialdir": path} if path and Path(path).is_dir() else {}
            selected = filedialog.askdirectory(parent=self.window, mustexist=True, **options)
        if selected:
            self.values[field].set(os.path.normpath(selected))

    def detect(self):
        if self.desktop.busy:
            return
        clear(self.detection)
        append(self.detection, "正在检测本机 Windows SQL Server 服务…")
        self.enable(False)

        def found(instances):
            self.enable(True)
            clear(self.detection)
            names = [item["name"] for item in instances if item.get("name")]
            self.instances.configure(values=names)
            if not self.values["sql_instance"].get() and len(names) == 1:
                self.values["sql_instance"].set(names[0])
            if not instances:
                append(self.detection, "未发现本机 SQL Server 实例。请通过下方官方入口安装适合的 SQL Server 和 ODBC 驱动，启动实例服务后重新检测。")
            for item in instances:
                name = item.get("name") or "默认实例"
                service = item.get("state") or "状态未知"
                version = item.get("version") or "连接后读取版本"
                append(self.detection, f"{name}  ·  {service}  ·  {version}")
            if not self.initial.get("sql_instance") and names:
                append(self.detection, "请选择本机实例。验证时会连接实例检查版本、服务和权限。")

        def failed(message):
            self.enable(True)
            append(self.detection, message)

        self.desktop.work("正在检测本机实例…", lambda notify: self.controller.discover_instances(), found, failed, self.detection)

    def show(self, step):
        if self.desktop.busy or not 0 <= step < len(self.pages):
            return
        self.pages[self.step].pack_forget()
        self.step = step
        self.heading.configure(text=f"{step + 1} / {len(self.pages)}  {STEP_NAMES[step]}")
        self.pages[step].pack(fill="both", expand=True)
        self.next_button.configure(text="验证并保存" if step == 2 else "下一步")
        self.enable(True)
        if step == 2:
            values = self.settings()
            instance = values["sql_instance"] or "默认实例"
            self.review.set(f"SQL 实例  {instance}\n备份目录  {values['backup_dir']}\n数据目录  {values['data_dir']}\n报告目录  {values['report_dir']}")

    def enable(self, enabled):
        mode = "normal" if enabled else "disabled"
        for button in (self.import_button, self.export_button, self.next_button, self.detect_button):
            button.configure(state=mode)
        self.back_button.configure(state=mode if self.step else "disabled")
        for page in self.pages[:2]:
            for widget in page.winfo_children():
                if isinstance(widget, (ttk.Entry, ttk.Button)):
                    widget.configure(state=mode)

    def settings(self):
        return {**self.initial, **{key: value.get().strip() for key, value in self.values.items()}}

    def next(self):
        if self.step < 2:
            self.show(self.step + 1)
            return
        values = self.settings()
        password = self.password.get() or None
        clear(self.checks)
        self.enable(False)
        append(self.checks, "正在连接所选实例并检查恢复条件…")

        def verify(notify):
            result = self.controller.preflight(values, check_backup=True, reader_password=password)
            if result.get("ok"):
                self.controller.save(values, reader_password=password)
            return result

        def done(result):
            for line in check_lines(result, secret=password):
                append(self.checks, line)
                append(self.desktop.output, line)
            self.enable(True)
            if not result.get("ok"):
                append(self.checks, "配置尚未保存。请返回对应步骤修正后再验证。")
                self.desktop.status.set("配置验证未通过")
                return
            self.password.set("")
            self.desktop.settings = self.controller.load() or values
            self.desktop.refresh()
            self.desktop.status.set("本机配置已保存")
            append(self.desktop.output, "本机配置已保存。")
            self.close()

        def failed(message):
            self.enable(True)
            append(self.checks, message)

        self.desktop.work("正在验证并保存本机配置…", verify, done, failed, self.checks, redact=password)

    def import_template(self):
        selected = filedialog.askopenfilename(parent=self.window, title="导入部署模板", filetypes=[("JSON 模板", "*.json")])
        if not selected:
            return
        try:
            self.initial = {**self.initial, **self.controller.import_template(selected)}
            for key in SETTINGS:
                self.values[key].set(self.initial.get(key) or "")
            self.password.set("")
            self.show(0)
            append(self.detection, "已载入模板。请核对本机实例和目录，再验证保存。")
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showerror(TITLE, str(exc), parent=self.window)

    def export_template(self):
        selected = filedialog.asksaveasfilename(parent=self.window, title="导出部署模板", defaultextension=".json", filetypes=[("JSON 模板", "*.json")])
        if selected:
            try:
                self.controller.export_template(selected, self.settings())
                messagebox.showinfo(TITLE, "部署模板已导出。", parent=self.window)
            except (OSError, ValueError, RuntimeError) as exc:
                messagebox.showerror(TITLE, str(exc), parent=self.window)

    def close(self):
        if self.desktop.busy:
            messagebox.showinfo(TITLE, "请等待本机检查完成。", parent=self.window)
            return
        self.password.set("")
        self.desktop.wizard = None
        self.window.destroy()


def run(controller):
    root = tk.Tk()
    Desktop(root, controller)
    root.mainloop()
