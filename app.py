"""Extraction Item Scanner -- desktop price lookup for Passport POS extractions.

Load a JSON or XML extraction file, then find any item by scanning its barcode
with a USB scanner (keyboard-wedge) or by typing part of the SKU / description.
The matched price is shown in a large, register-friendly panel. Items and
department sales can be rung up into a running sale with tax and a total.

Build a standalone Windows .exe with:  python build.py   (see README.md)
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import webbrowser
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

import item_index as ix
import register as reg
import updater
from version import __version__

APP_TITLE = "Extraction Item Scanner"
REPO_URL = "https://github.com/ghostrdr-ctrl/Extraction-Item-Scanner"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".extraction_scanner.json")

DISCLAIMER = (
    "Extraction Item Scanner is an independent, unofficial tool.\n\n"
    "It is NOT approved, endorsed, sponsored by, or affiliated with "
    "Gilbarco Inc., Gilbarco Veeder-Root, or any of their parent, subsidiary, "
    "or affiliated companies. “Gilbarco”, “Passport”, and all "
    "related names, marks, and logos are the property of their respective "
    "owners and are used here only to describe file compatibility.\n\n"
    "This software is provided “as is”, without warranty of any kind, "
    "express or implied. Always verify prices against your official POS system "
    "before relying on them. Use at your own risk."
)

# Palette (light, high-contrast, works on a shop counter monitor)
BG = "#f4f6f8"
CARD = "#ffffff"
ACCENT = "#0b6e4f"
ACCENT_DK = "#08533b"
MUTED = "#6b7280"
HIT = "#0b6e4f"
MISS = "#b91c1c"
INACTIVE = "#b45309"


# ---------------------------------------------------------------------------
# Tiny config persistence (remember the last file opened)
# ---------------------------------------------------------------------------

def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
    except OSError:
        pass


def resource_path(name: str) -> str:
    """Path to a bundled resource, working both from source and the frozen exe."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


# ---------------------------------------------------------------------------
# High-DPI support (Windows)
# ---------------------------------------------------------------------------

def enable_dpi_awareness() -> None:
    """Tell Windows this process handles its own DPI scaling.

    Without this, Windows bitmap-stretches the whole window on displays scaled
    above 100%, so text and controls look blurry. Must be called *before* the
    Tk root is created so Tk reports the monitor's real DPI. Once aware, Tk
    already sets its font scaling to dpi/72 automatically -- so point-sized
    fonts come out crisp and correctly sized; only pixel dimensions (handled by
    ScannerApp._px) still need manual scaling.

    We request "System DPI aware", which is the most reliable mode for Tk 8.6:
    crisp on the primary display and correctly sized, without the mixed-monitor
    repaint bugs that Per-Monitor awareness triggers in Tk.
    """
    if sys.platform != "win32":
        return
    import ctypes

    try:  # Windows 8.1+ : PROCESS_SYSTEM_DPI_AWARE = 1
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except (AttributeError, OSError):
        pass
    try:  # Vista+ fallback
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

ALL_DEPTS = "All departments"


class ScannerApp(tk.Tk):
    def __init__(self):
        enable_dpi_awareness()  # must run before the Tk root is created
        super().__init__()

        # Scale pixel dimensions for the monitor's DPI. Point-sized fonts are
        # already handled by Tk's own dpi/72 scaling; this covers everything
        # specified in raw pixels (geometry, row height, column widths, …).
        self.scale = max(1.0, self.winfo_fpixels("1i") / 96.0)

        self.title(f"{APP_TITLE}  v{__version__}")
        try:
            self.iconbitmap(resource_path("icon.ico"))
        except Exception:
            pass  # icon is cosmetic; never let it block startup
        self.geometry(f"{self._px(1280)}x{self._px(720)}")
        self.minsize(self._px(1040), self._px(600))
        self.configure(bg=BG)

        self.cfg = load_config()
        self.index: ix.ItemIndex | None = None
        self.extraction: ix.Extraction = ix.Extraction()
        self.taxes: dict[str, ix.TaxStrategy] = {}  # file taxes + overrides
        self.current_file: str = ""
        self.sale = reg.Sale()
        self._shown_item: ix.Item | None = None
        self._search_after: str | None = None
        self._load_queue: queue.Queue = queue.Queue()
        self._load_seq = 0  # only the newest load's result is applied
        self._update_queue: queue.Queue = queue.Queue()
        self._pending_update: updater.UpdateInfo | None = None

        self._build_fonts()
        self._build_styles()
        self._build_menu()
        self._build_widgets()
        self._refresh_sale()

        # Clean up any leftover file from a previous self-update, then check
        # GitHub for a newer release in the background (silent if none / offline).
        self._cleanup_old_retry(6)
        self.after(800, lambda: self.check_updates(manual=False))

        last = self.cfg.get("last_file", "")
        if last and os.path.exists(last):
            self.after(150, lambda: self.load_file(last))
        else:
            self._set_status("Open an extraction file (JSON or XML) to begin.")

    def _px(self, n: float) -> int:
        """Scale a 96-DPI pixel value to the current display's DPI."""
        return int(round(n * self.scale))

    # -- look & feel --------------------------------------------------------

    def _build_fonts(self):
        self.f_price = tkfont.Font(family="Segoe UI", size=48, weight="bold")
        self.f_desc = tkfont.Font(family="Segoe UI", size=20, weight="bold")
        self.f_meta = tkfont.Font(family="Segoe UI", size=11)
        self.f_search = tkfont.Font(family="Segoe UI", size=18)
        self.f_label = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        self.f_sum = tkfont.Font(family="Segoe UI", size=12)
        self.f_total = tkfont.Font(family="Segoe UI", size=28, weight="bold")

    def _build_styles(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=self._px(26), font=("Segoe UI", 10),
                        background=CARD, fieldbackground=CARD)
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", ACCENT)],
                  foreground=[("selected", "#ffffff")])
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))

    def _build_menu(self):
        menubar = tk.Menu(self)

        filemenu = tk.Menu(menubar, tearoff=0)
        filemenu.add_command(label="Open Extraction File…", command=self.open_dialog)
        filemenu.add_command(label="Reload", command=self.reload_file)
        filemenu.add_separator()
        filemenu.add_command(label="Exit", command=self.destroy)
        menubar.add_cascade(label="File", menu=filemenu)

        self.scan_adds = tk.BooleanVar(value=bool(self.cfg.get("scan_adds", False)))
        self.charge_tax = tk.BooleanVar(value=bool(self.cfg.get("charge_tax", True)))
        salemenu = tk.Menu(menubar, tearoff=0)
        salemenu.add_command(label="Add Item to Sale", accelerator="F2",
                             command=self.add_shown_item)
        salemenu.add_command(label="Department Sale…", accelerator="F3",
                             command=self.department_sale)
        salemenu.add_command(label="Change Quantity…", accelerator="F4",
                             command=self.change_qty)
        salemenu.add_command(label="Void Line", accelerator="Del",
                             command=self.void_line)
        salemenu.add_command(label="Clear Sale", accelerator="F12",
                             command=self.clear_sale)
        salemenu.add_separator()
        salemenu.add_checkbutton(label="Add Scans to Sale", variable=self.scan_adds,
                                 command=self._save_toggles)
        salemenu.add_checkbutton(label="Charge Tax", variable=self.charge_tax,
                                 command=self._on_tax_toggle)
        salemenu.add_separator()
        salemenu.add_command(label="Departments…", command=self.show_departments)
        salemenu.add_command(label="Tax Rates…", command=self.show_taxes)
        menubar.add_cascade(label="Sale", menu=salemenu)

        helpmenu = tk.Menu(menubar, tearoff=0)
        helpmenu.add_command(label="Check for Updates…",
                             command=lambda: self.check_updates(manual=True))
        helpmenu.add_command(label="View on GitHub",
                             command=lambda: webbrowser.open(REPO_URL))
        helpmenu.add_separator()
        helpmenu.add_command(label="About", command=self.show_about)
        menubar.add_cascade(label="Help", menu=helpmenu)
        self.config(menu=menubar)

        self.bind_all("<F2>", lambda e: self.add_shown_item())
        self.bind_all("<F3>", lambda e: self.department_sale())
        self.bind_all("<F4>", lambda e: self.change_qty())
        self.bind_all("<F12>", lambda e: self.clear_sale())

    def _button(self, parent, text, command, bg="#e5e7eb", fg="#111827",
                active="#d1d5db", **kw):
        return tk.Button(parent, text=text, command=command, font=self.f_label,
                         bg=bg, fg=fg, activebackground=active, activeforeground=fg,
                         relief="flat", padx=10, pady=6, cursor="hand2", **kw)

    def _build_widgets(self):
        # ---- status bar (packed first so it keeps its row at any height) ----
        self.status = tk.Label(self, text="", font=self.f_meta, bg="#111827",
                               fg="#e5e7eb", anchor="w", padx=12, pady=5)
        self.status.pack(fill="x", side="bottom")

        # ---- top bar: file controls ----
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 6))

        self._button(top, "Open Extraction File…", self.open_dialog, bg=ACCENT,
                     fg="white", active=ACCENT_DK).pack(side="left")
        self._button(top, "Reload", self.reload_file).pack(side="left", padx=(8, 0))

        # Update button -- hidden until a newer release is found on GitHub.
        self.update_btn = tk.Button(top, text="", command=self.on_update_click,
                                    font=self.f_label, bg="#b45309", fg="white",
                                    activebackground="#92400e", activeforeground="white",
                                    relief="flat", padx=12, pady=6, cursor="hand2")
        # not packed yet

        self.file_lbl = tk.Label(top, text="No file loaded", font=self.f_meta,
                                 bg=BG, fg=MUTED, anchor="w")
        self.file_lbl.pack(side="left", padx=12)

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True)
        self._build_sale_panel(body)

        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="both", expand=True)

        # ---- search box + department filter ----
        sbar = tk.Frame(left, bg=BG)
        sbar.pack(fill="x", padx=(16, 8), pady=(4, 8))
        tk.Label(sbar, text="Scan or search:", font=self.f_label, bg=BG,
                 fg="#111827").pack(side="left", padx=(0, 10))
        self.dept_filter = tk.StringVar(value=ALL_DEPTS)
        self.dept_box = ttk.Combobox(sbar, textvariable=self.dept_filter,
                                     state="readonly", width=20,
                                     values=[ALL_DEPTS], font=("Segoe UI", 10))
        self.dept_box.pack(side="right", padx=(10, 0))
        self.dept_box.bind("<<ComboboxSelected>>", self._on_dept_filter)
        self.query = tk.StringVar()
        self.entry = tk.Entry(sbar, textvariable=self.query, font=self.f_search,
                              relief="solid", bd=1, bg="white")
        self.entry.pack(side="left", fill="x", expand=True, ipady=self._px(6))
        self.entry.bind("<KeyRelease>", self._on_key)
        self.entry.bind("<Return>", self._on_enter)
        self.entry.bind("<Escape>", lambda e: self._clear_search())

        # ---- result card ----
        card = tk.Frame(left, bg=CARD, relief="flat", highlightbackground="#e5e7eb",
                        highlightthickness=1)
        card.pack(fill="x", padx=(16, 8), pady=(0, 10))
        # Keep the description wrap width matched to the card so it stays correct
        # at any DPI and any window width.
        card.bind("<Configure>",
                  lambda e: (self.desc_lbl.config(wraplength=max(self._px(200),
                                                                 e.width - self._px(40))),
                             self.meta_lbl.config(wraplength=max(self._px(200),
                                                                 e.width - self._px(40)))))
        self.desc_lbl = tk.Label(card, text="-", font=self.f_desc, bg=CARD,
                                 fg="#111827", anchor="w", justify="left",
                                 wraplength=self._px(700))
        self.desc_lbl.pack(fill="x", padx=18, pady=(14, 2))
        price_row = tk.Frame(card, bg=CARD)
        price_row.pack(fill="x", padx=16, pady=(0, 2))
        self.price_lbl = tk.Label(price_row, text="", font=self.f_price, bg=CARD,
                                  fg=ACCENT, anchor="w")
        self.price_lbl.pack(side="left")
        self.add_btn = self._button(price_row, "+ Add to Sale  (F2)",
                                    self.add_shown_item, bg=ACCENT, fg="white",
                                    active=ACCENT_DK)
        # packed only while an item is shown
        self.meta_lbl = tk.Label(card, text="Scan a barcode or start typing.",
                                 font=self.f_meta, bg=CARD, fg=MUTED, anchor="w",
                                 justify="left")
        self.meta_lbl.pack(fill="x", padx=18, pady=(0, 16))

        # ---- results table ----
        wrap = tk.Frame(left, bg=BG)
        wrap.pack(fill="both", expand=True, padx=(16, 8), pady=(0, 6))
        cols = ("desc", "price", "dept", "code", "id", "status")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="browse")
        headings = {
            "desc": ("Description", 280, "w"),
            "price": ("Price", 80, "e"),
            "dept": ("Department", 110, "w"),
            "code": ("Scan Code", 130, "w"),
            "id": ("Item ID", 120, "w"),
            "status": ("", 64, "center"),
        }
        for key, (text, width, anchor) in headings.items():
            self.tree.heading(key, text=text)
            self.tree.column(key, width=self._px(width), anchor=anchor,
                             stretch=(key == "desc"))
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.tag_configure("inactive", foreground=INACTIVE)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Return>", self._on_tree_enter)
        self.tree.bind("<Double-1>", self._on_tree_double)

        self._row_items: list[ix.Item] = []
        self.entry.focus_set()

    def _build_sale_panel(self, parent):
        panel = tk.Frame(parent, bg=CARD, highlightbackground="#e5e7eb",
                         highlightthickness=1, width=self._px(380))
        panel.pack(side="right", fill="y", padx=(0, 16), pady=(4, 6))
        panel.pack_propagate(False)

        head = tk.Frame(panel, bg=CARD)
        head.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(head, text="Sale", font=self.f_desc, bg=CARD,
                 fg="#111827").pack(side="left")
        tk.Checkbutton(head, text="Add scans to sale", variable=self.scan_adds,
                       command=self._save_toggles, font=self.f_meta, bg=CARD,
                       activebackground=CARD, cursor="hand2").pack(side="right")

        # Bottom-up so the totals and Clear button always stay visible.
        self.clear_btn = tk.Button(panel, text="CLEAR SALE  (F12)", command=self.clear_sale,
                                   font=self.f_label, bg=MISS, fg="white",
                                   activebackground="#7f1d1d", activeforeground="white",
                                   relief="flat", pady=10, cursor="hand2")
        self.clear_btn.pack(side="bottom", fill="x", padx=12, pady=(4, 12))

        totals = tk.Frame(panel, bg=CARD)
        totals.pack(side="bottom", fill="x", padx=12, pady=(6, 4))
        tk.Frame(totals, bg="#e5e7eb", height=1).pack(fill="x", pady=(0, 6))
        self.sub_row = self._total_row(totals, "Subtotal")
        self.tax_rows = tk.Frame(totals, bg=CARD)
        self.tax_rows.pack(fill="x")
        total_row = tk.Frame(totals, bg=CARD)
        total_row.pack(fill="x", pady=(4, 0))
        tk.Label(total_row, text="TOTAL", font=self.f_total, bg=CARD,
                 fg="#111827").pack(side="left")
        self.total_lbl = tk.Label(total_row, text="$0.00", font=self.f_total, bg=CARD,
                                  fg=ACCENT)
        self.total_lbl.pack(side="right")
        tk.Checkbutton(totals, text="Charge tax", variable=self.charge_tax,
                       command=self._on_tax_toggle, font=self.f_meta, bg=CARD,
                       activebackground=CARD, cursor="hand2").pack(anchor="w")

        btns = tk.Frame(panel, bg=CARD)
        btns.pack(side="bottom", fill="x", padx=12, pady=(6, 0))
        for col in range(3):
            btns.columnconfigure(col, weight=1)
        self._button(btns, "Dept Sale (F3)", self.department_sale).grid(
            row=0, column=0, sticky="ew", padx=(0, 3))
        self._button(btns, "Qty (F4)", self.change_qty).grid(
            row=0, column=1, sticky="ew", padx=3)
        self._button(btns, "Void Line", self.void_line).grid(
            row=0, column=2, sticky="ew", padx=(3, 0))

        wrap = tk.Frame(panel, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=12)
        cols = ("qty", "desc", "tax", "amount")
        self.sale_tree = ttk.Treeview(wrap, columns=cols, show="headings",
                                      selectmode="browse")
        for key, text, width, anchor in (("qty", "Qty", 40, "center"),
                                         ("desc", "Item", 160, "w"),
                                         ("tax", "Tax", 60, "e"),
                                         ("amount", "Amount", 76, "e")):
            self.sale_tree.heading(key, text=text)
            self.sale_tree.column(key, width=self._px(width), anchor=anchor,
                                  stretch=(key == "desc"))
        svsb = ttk.Scrollbar(wrap, orient="vertical", command=self.sale_tree.yview)
        self.sale_tree.configure(yscrollcommand=svsb.set)
        self.sale_tree.pack(side="left", fill="both", expand=True)
        svsb.pack(side="right", fill="y")
        self.sale_tree.tag_configure("notax", foreground=INACTIVE)
        self.sale_tree.bind("<Delete>", lambda e: self.void_line())
        self.sale_tree.bind("<Double-1>", lambda e: self.change_qty())

    def _total_row(self, parent, label: str) -> tk.Label:
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x")
        tk.Label(row, text=label, font=self.f_sum, bg=CARD, fg="#374151").pack(side="left")
        value = tk.Label(row, text="$0.00", font=self.f_sum, bg=CARD, fg="#111827")
        value.pack(side="right")
        return value

    # -- loading ------------------------------------------------------------

    def open_dialog(self):
        path = filedialog.askopenfilename(
            title="Open extraction file",
            filetypes=[("Extraction files", "*.json *.xml"),
                       ("JSON", "*.json"), ("XML", "*.xml"), ("All files", "*.*")],
        )
        if path:
            self.load_file(path)

    def reload_file(self):
        if self.current_file:
            self.load_file(self.current_file)
        else:
            self.open_dialog()

    def load_file(self, path: str):
        self._set_status(f"Loading {os.path.basename(path)} …")
        self.file_lbl.config(text=os.path.basename(path))
        self.config(cursor="watch")
        self._load_seq += 1
        seq = self._load_seq

        def worker():
            # Never touch Tk from this thread; hand results back via the queue,
            # which the main loop drains in _poll_load().
            try:
                ext = ix.load_extraction(path)
                index = ix.ItemIndex(ext.items)
                self._load_queue.put((seq, "ok", path, (ext, index)))
            except Exception as exc:  # surface any parse error to the user
                self._load_queue.put((seq, "err", path, exc))

        threading.Thread(target=worker, daemon=True).start()
        self.after(50, self._poll_load)

    def _poll_load(self):
        try:
            seq, kind, path, payload = self._load_queue.get_nowait()
        except queue.Empty:
            self.after(50, self._poll_load)
            return
        if seq != self._load_seq:
            return  # a newer file was opened while this one was loading
        if kind == "ok":
            self._on_loaded(path, *payload)
        else:
            self._on_load_error(path, payload)

    def _on_loaded(self, path: str, ext: ix.Extraction, index: ix.ItemIndex):
        same_file = path == self.current_file
        self.extraction = ext
        self.index = index
        self.current_file = path
        self.config(cursor="")
        self.cfg["last_file"] = path
        save_config(self.cfg)
        self._rebuild_taxes()
        if not same_file and len(self.sale):
            # Prices and taxes from another store do not mix with this sale.
            self.sale.clear()
        self._refresh_sale()

        depts = ext.sorted_departments()
        self.dept_box.config(values=[ALL_DEPTS] + [d.label for d in depts])
        self.dept_filter.set(ALL_DEPTS)

        priced = sum(1 for i in index.items if i.price > 0)
        store_txt = f"  •  {ext.store}" if ext.store else ""
        if ext.is_full:
            kind = (f"{ext.defined_department_count} departments, "
                    f"{len(ext.taxes)} tax rates")
        else:
            kind = "items only: set tax rates under Sale > Tax Rates"
        fixed = (f"  •  {ext.repaired_bytes} non-UTF-8 character(s) read as Windows-1252"
                 if ext.repaired_bytes else "")
        self._set_status(
            f"Loaded {len(index):,} items ({priced:,} priced), {kind}{store_txt}  •  "
            f"{os.path.basename(path)}{fixed}"
        )
        self.file_lbl.config(text=f"{os.path.basename(path)}  ({len(index):,} items)")
        self._clear_search()
        self.entry.focus_set()

    def _on_load_error(self, path: str, exc: Exception):
        self.config(cursor="")
        self._set_status(f"Failed to load {os.path.basename(path)}: {exc}")
        messagebox.showerror(APP_TITLE, f"Could not load file:\n\n{exc}")

    # -- departments + taxes -------------------------------------------------

    def _tax_overrides(self) -> dict[str, float]:
        """Tax rates (percent) the user set by hand for the current file."""
        return self.cfg.get("tax_overrides", {}).get(self.current_file, {})

    def _rebuild_taxes(self):
        """File taxes with the user's overrides on top; re-taxes the open sale."""
        taxes = dict(self.extraction.taxes)
        for tax_id, pct in self._tax_overrides().items():
            base = taxes.get(tax_id)
            name = base.description if base else f"Tax {tax_id}"
            taxes[tax_id] = ix.TaxStrategy(
                tax_id=tax_id, description=name,
                levels=[ix.TaxLevel(level_id=f"set-{tax_id}", description=name,
                                    rate=round(pct / 100, 6))],
            )
        self.taxes = taxes
        for line in self.sale.lines:
            if line.item is not None:
                line.tax = self._tax_for_item(line.item)
            else:
                line.tax = self._tax_for_dept(line.department)

    def _tax_for_item(self, item: ix.Item) -> ix.TaxStrategy | None:
        tax_id = self.extraction.tax_id_for(item)
        return self.taxes.get(tax_id) if tax_id else None

    def _tax_for_dept(self, code: str) -> ix.TaxStrategy | None:
        dept = self.extraction.departments.get(code)
        return self.taxes.get(dept.tax_id) if dept and dept.tax_id else None

    def _dept_label(self, code: str) -> str:
        if not code:
            return ""
        dept = self.extraction.departments.get(code)
        return dept.label if dept else code

    def _on_dept_filter(self, event=None):
        self.query.set("")  # browse the department; type to narrow it down
        self._run_search()
        self.entry.focus_set()

    def _selected_dept_code(self) -> str:
        label = self.dept_filter.get()
        if label == ALL_DEPTS:
            return ""
        for dept in self.extraction.departments.values():
            if dept.label == label:
                return dept.code
        return ""

    def show_departments(self):
        """Read-only list of departments with their tax and item count."""
        if not self._require_file():
            return
        dlg = self._dialog("Departments")
        counts: dict[str, int] = {}
        for it in self.extraction.items:
            counts[it.department] = counts.get(it.department, 0) + 1
        tree = self._dialog_tree(dlg, (("code", "Dept", 60, "e"),
                                       ("name", "Name", 180, "w"),
                                       ("tax", "Tax", 220, "w"),
                                       ("items", "Items", 70, "e")))
        for dept in self.extraction.sorted_departments():
            tax = self.taxes.get(dept.tax_id)
            tax_txt = tax.label if tax else (f"{dept.tax_id} - (no rate)"
                                             if dept.tax_id else "-")
            name = dept.name or ("" if dept.in_file else "(not in file)")
            tree.insert("", "end", values=(dept.code, name, tax_txt,
                                           f"{counts.get(dept.code, 0):,}"))
        note = ("Departments come from the extraction's merchandise codes."
                if self.extraction.is_full else
                "This file has items only, so department names are unknown; "
                "codes are taken from the items.")
        tk.Label(dlg, text=note, font=self.f_meta, bg=CARD, fg=MUTED, justify="left",
                 wraplength=self._px(520)).pack(anchor="w", padx=self._px(16))
        bar = tk.Frame(dlg, bg=CARD)
        bar.pack(fill="x", padx=self._px(16), pady=self._px(12))

        def ring():
            sel = tree.selection()
            code = tree.item(sel[0], "values")[0] if sel else ""
            dlg.destroy()
            self.department_sale(code)

        self._button(bar, "Department Sale…", ring).pack(side="left")
        self._button(bar, "Close", dlg.destroy, bg=ACCENT, fg="white",
                     active=ACCENT_DK).pack(side="right")
        tree.bind("<Double-1>", lambda e: ring())
        self._place_dialog(dlg)

    def show_taxes(self):
        """List tax rates and let the user set or clear a rate by hand."""
        if not self._require_file():
            return
        dlg = self._dialog("Tax Rates")
        tree = self._dialog_tree(dlg, (("id", "Tax ID", 60, "e"),
                                       ("name", "Name", 150, "w"),
                                       ("file", "In File", 90, "e"),
                                       ("used", "Used", 90, "e")))

        def fill():
            tree.delete(*tree.get_children())
            overrides = self._tax_overrides()
            for tax_id in self.extraction.tax_ids_in_use():
                base = self.extraction.taxes.get(tax_id)
                file_txt = reg.pct_text(base.rate) if base else "(none)"
                used = self.taxes.get(tax_id)
                used_txt = reg.pct_text(used.rate) if used else "not taxed"
                if tax_id in overrides:
                    used_txt += " (set)"
                name = base.description if base else ""
                tree.insert("", "end", iid=tax_id,
                            values=(tax_id, name, file_txt, used_txt))

        fill()
        tk.Label(dlg, text="Select a tax and type a rate to set it by hand (for an "
                           "items-only file, or to correct one). Clear goes back to "
                           "the file's rate. Rates set here are saved for this file.",
                 font=self.f_meta, bg=CARD, fg=MUTED, justify="left",
                 wraplength=self._px(440)).pack(anchor="w", padx=self._px(16))
        bar = tk.Frame(dlg, bg=CARD)
        bar.pack(fill="x", padx=self._px(16), pady=self._px(12))
        tk.Label(bar, text="Rate %", font=self.f_label, bg=CARD).pack(side="left")
        rate_var = tk.StringVar()
        rate_entry = tk.Entry(bar, textvariable=rate_var, width=8, font=self.f_sum,
                              relief="solid", bd=1)
        rate_entry.pack(side="left", padx=(6, 6))

        def selected() -> str:
            sel = tree.selection()
            return sel[0] if sel else ""

        def on_select(event=None):
            tax_id = selected()
            used = self.taxes.get(tax_id)
            rate_var.set(f"{used.rate * 100:.4f}".rstrip("0").rstrip(".") if used else "")

        def store(pct: float | None):
            tax_id = selected()
            if not tax_id:
                messagebox.showinfo(APP_TITLE, "Select a tax first.", parent=dlg)
                return
            all_over = self.cfg.setdefault("tax_overrides", {})
            mine = all_over.setdefault(self.current_file, {})
            if pct is None:
                mine.pop(tax_id, None)
            else:
                mine[tax_id] = pct
            if not mine:
                all_over.pop(self.current_file, None)
            save_config(self.cfg)
            self._rebuild_taxes()
            self._refresh_sale()
            fill()
            tree.selection_set(tax_id)

        def set_rate(event=None):
            try:
                pct = float(rate_var.get().strip().rstrip("%"))
            except ValueError:
                messagebox.showerror(APP_TITLE, "Enter a rate such as 7.75",
                                     parent=dlg)
                return
            if not 0 <= pct < 100:
                messagebox.showerror(APP_TITLE, "Enter a rate from 0 to 99.99",
                                     parent=dlg)
                return
            store(pct)

        tree.bind("<<TreeviewSelect>>", on_select)
        rate_entry.bind("<Return>", set_rate)
        self._button(bar, "Set", set_rate).pack(side="left")
        self._button(bar, "Clear", lambda: store(None)).pack(side="left", padx=(6, 0))
        self._button(bar, "Close", dlg.destroy, bg=ACCENT, fg="white",
                     active=ACCENT_DK).pack(side="right")
        self._place_dialog(dlg)

    # -- dialog helpers -----------------------------------------------------

    def _require_file(self) -> bool:
        if self.index is None:
            messagebox.showinfo(APP_TITLE, "Open an extraction file first.")
            return False
        return True

    def _dialog(self, title: str) -> tk.Toplevel:
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.configure(bg=CARD)
        dlg.transient(self)
        dlg.resizable(False, False)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        return dlg

    def _dialog_tree(self, dlg, columns) -> ttk.Treeview:
        wrap = tk.Frame(dlg, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=self._px(16), pady=(self._px(16), 8))
        tree = ttk.Treeview(wrap, columns=[c[0] for c in columns], show="headings",
                            selectmode="browse", height=12)
        for key, text, width, anchor in columns:
            tree.heading(key, text=text)
            tree.column(key, width=self._px(width), anchor=anchor)
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        return tree

    def _place_dialog(self, dlg: tk.Toplevel):
        dlg.update_idletasks()
        x = self.winfo_rootx() + (self.winfo_width() - dlg.winfo_width()) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dlg.winfo_height()) // 3
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.grab_set()
        dlg.focus_set()

    # -- sale ---------------------------------------------------------------

    def _save_toggles(self):
        self.cfg["scan_adds"] = bool(self.scan_adds.get())
        self.cfg["charge_tax"] = bool(self.charge_tax.get())
        save_config(self.cfg)
        self.entry.focus_set()

    def _on_tax_toggle(self):
        self._save_toggles()
        self._refresh_sale()

    def add_item_to_sale(self, item: ix.Item):
        price = None
        if item.price <= 0:
            price = simpledialog.askfloat(
                APP_TITLE, f"{item.description or item.item_id}\n\nThis item has no "
                           "price in the file. Enter the price:",
                parent=self, minvalue=0.0)
            if price is None:
                self.entry.focus_set()
                return
        line = self.sale.add_item(item, self._tax_for_item(item), price=price)
        self._refresh_sale(select=line)
        self.entry.focus_set()

    def add_shown_item(self):
        if self._shown_item is None:
            self._set_status("Scan or pick an item first, then add it to the sale.")
            return
        self.add_item_to_sale(self._shown_item)

    def department_sale(self, preset: str = ""):
        """Ring an open amount to a department, like a department key."""
        if not self._require_file():
            return
        depts = self.extraction.sorted_departments()
        if not depts:
            messagebox.showinfo(APP_TITLE, "This file has no departments.")
            return
        dlg = self._dialog("Department Sale")
        pad = self._px(16)
        tk.Label(dlg, text="Department", font=self.f_label, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=pad, pady=(pad, 4))
        labels = [d.label for d in depts]
        dept_var = tk.StringVar()
        preset = preset or self._selected_dept_code()
        for d in depts:
            if d.code == preset:
                dept_var.set(d.label)
        if not dept_var.get():
            dept_var.set(labels[0])
        box = ttk.Combobox(dlg, textvariable=dept_var, values=labels, state="readonly",
                           width=28, font=("Segoe UI", 11))
        box.grid(row=0, column=1, sticky="ew", padx=(0, pad), pady=(pad, 4))
        tax_lbl = tk.Label(dlg, text="", font=self.f_meta, bg=CARD, fg=MUTED)
        tax_lbl.grid(row=1, column=1, sticky="w", padx=(0, pad))

        tk.Label(dlg, text="Amount $", font=self.f_label, bg=CARD).grid(
            row=2, column=0, sticky="w", padx=pad, pady=4)
        amount_var = tk.StringVar()
        amount = tk.Entry(dlg, textvariable=amount_var, font=self.f_search, width=10,
                          relief="solid", bd=1)
        amount.grid(row=2, column=1, sticky="w", padx=(0, pad), pady=4)
        tk.Label(dlg, text="Qty", font=self.f_label, bg=CARD).grid(
            row=3, column=0, sticky="w", padx=pad, pady=4)
        qty_var = tk.StringVar(value="1")
        tk.Entry(dlg, textvariable=qty_var, font=self.f_sum, width=5, relief="solid",
                 bd=1).grid(row=3, column=1, sticky="w", padx=(0, pad), pady=4)

        def chosen() -> ix.Department:
            return depts[labels.index(dept_var.get())]

        def show_tax(event=None):
            tax = self._tax_for_dept(chosen().code)
            tax_lbl.config(text=f"Tax: {tax.label}" if tax else
                           "Tax: none set (Sale > Tax Rates)")

        def ok(event=None):
            try:
                value = float(amount_var.get().strip().lstrip("$"))
                qty = int(qty_var.get().strip() or "1")
            except ValueError:
                messagebox.showerror(APP_TITLE, "Enter an amount such as 4.99 and a "
                                                "whole-number quantity.", parent=dlg)
                return
            if value <= 0 or qty <= 0:
                messagebox.showerror(APP_TITLE, "Amount and quantity must be above "
                                                "zero.", parent=dlg)
                return
            dept = chosen()
            line = self.sale.add_department(dept, value, self._tax_for_dept(dept.code),
                                            qty=qty)
            dlg.destroy()
            self._refresh_sale(select=line)
            self.entry.focus_set()

        box.bind("<<ComboboxSelected>>", show_tax)
        show_tax()
        dlg.bind("<Return>", ok)
        bar = tk.Frame(dlg, bg=CARD)
        bar.grid(row=4, column=0, columnspan=2, sticky="ew", padx=pad, pady=pad)
        self._button(bar, "Cancel", dlg.destroy).pack(side="right", padx=(6, 0))
        self._button(bar, "Add to Sale", ok, bg=ACCENT, fg="white",
                     active=ACCENT_DK).pack(side="right")
        self._place_dialog(dlg)
        amount.focus_set()

    def _selected_line(self) -> int | None:
        sel = self.sale_tree.selection()
        if sel:
            return int(sel[0])
        return len(self.sale) - 1 if len(self.sale) else None

    def change_qty(self):
        idx = self._selected_line()
        if idx is None:
            return
        line = self.sale.lines[idx]
        qty = simpledialog.askinteger(APP_TITLE, f"Quantity for\n{line.description}:",
                                      parent=self, initialvalue=line.qty, minvalue=0,
                                      maxvalue=9999)
        if qty is not None:
            self.sale.set_qty(idx, qty)
            self._refresh_sale(select=min(idx, len(self.sale) - 1))
        self.entry.focus_set()

    def void_line(self):
        idx = self._selected_line()
        if idx is None:
            return
        self.sale.void(idx)
        self._refresh_sale(select=min(idx, len(self.sale) - 1))
        self.entry.focus_set()

    def clear_sale(self):
        self.sale.clear()
        self._refresh_sale()
        self._set_status("Sale cleared.")
        self.entry.focus_set()

    def _refresh_sale(self, select: int | None = None):
        tree = self.sale_tree
        tree.delete(*tree.get_children())
        for i, line in enumerate(self.sale.lines):
            tags = ("notax",) if line.tax is None else ()
            tree.insert("", "end", iid=str(i), tags=tags,
                        values=(line.qty, line.description, line.tax_label,
                                _money(line.amount)))
        if select is not None and 0 <= select < len(self.sale):
            tree.selection_set(str(select))
            tree.see(str(select))

        totals = self.sale.totals(charge_tax=bool(self.charge_tax.get()))
        self.sub_row.config(text=_money(totals.subtotal))
        for child in self.tax_rows.winfo_children():
            child.destroy()
        if not self.charge_tax.get():
            self._total_row(self.tax_rows, "Tax (off)").config(text=_money(0))
        elif not totals.taxes:
            self._total_row(self.tax_rows, "Tax").config(text=_money(0))
        for tl in totals.taxes:
            self._total_row(self.tax_rows, tl.label).config(text=_money(tl.amount))
        self.total_lbl.config(text=_money(totals.total))

    # -- search / scan ------------------------------------------------------

    def _on_key(self, event):
        # Ignore navigation keys; debounce live search.
        if event.keysym in ("Return", "Up", "Down", "Escape") or (
                event.keysym[:1] == "F" and event.keysym[1:].isdigit()):
            return
        if self._search_after:
            self.after_cancel(self._search_after)
        self._search_after = self.after(120, self._run_search)

    def _run_search(self):
        self._search_after = None
        if not self.index:
            return
        results = self.index.search(self.query.get(),
                                    department=self._selected_dept_code())
        self._fill_tree(results)

    def _on_enter(self, event):
        """USB scanners send the code followed by Enter -- exact lookup here."""
        if not self.index:
            self.open_dialog()
            return
        code = self.query.get().strip()
        if not code:
            return
        dept = self._selected_dept_code()
        hit = self.index.lookup_code(code)
        if hit is not None:
            self._show_item(hit, scanned=True)
            self._fill_tree([hit] + [i for i in self.index.search(code, department=dept)
                                     if i is not hit])
            if self.scan_adds.get():
                self.add_item_to_sale(hit)
        else:
            results = self.index.search(code, department=dept)
            if results:
                self._show_item(results[0], scanned=False)
                self._fill_tree(results)
            else:
                self._show_miss(code)
                self._fill_tree([])
        # Select-all so the next scan overwrites the box.
        self.entry.select_range(0, "end")

    def _clear_search(self):
        self.query.set("")
        self._fill_tree([])
        self._shown_item = None
        self.add_btn.pack_forget()
        self.desc_lbl.config(text="-")
        self.price_lbl.config(text="")
        self.meta_lbl.config(text="Scan a barcode or start typing.", fg=MUTED)
        if self._selected_dept_code():
            self._run_search()
        self.entry.focus_set()

    # -- table --------------------------------------------------------------

    def _fill_tree(self, items: list[ix.Item]):
        self.tree.delete(*self.tree.get_children())
        self._row_items = items
        for i, it in enumerate(items):
            tags = () if it.active else ("inactive",)
            dept = self.extraction.department_name(it.department) or it.department
            self.tree.insert(
                "", "end", iid=str(i),
                values=(it.description or "-", _money(it.price), dept,
                        it.primary_code, it.item_id,
                        "" if it.active else "inactive"),
                tags=tags,
            )

    def _on_select(self, event):
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._row_items):
            self._show_item(self._row_items[idx], scanned=False)

    def _on_tree_enter(self, event):
        self._on_select(event)

    def _on_tree_double(self, event):
        row = self.tree.identify_row(event.y)
        if row and 0 <= int(row) < len(self._row_items):
            self.add_item_to_sale(self._row_items[int(row)])

    # -- result card --------------------------------------------------------

    def _show_item(self, it: ix.Item, scanned: bool):
        self._shown_item = it
        self.add_btn.pack(side="right", pady=(8, 0))
        self.desc_lbl.config(text=it.description or "(no description)")
        self.price_lbl.config(text=_money(it.price), fg=HIT if it.active else INACTIVE)
        codes = ", ".join(it.scan_codes) if it.scan_codes else "(no barcode)"
        bits = [f"Item ID: {it.item_id or '-'}", f"Barcode: {codes}"]
        if it.department:
            bits.append(f"Dept: {self._dept_label(it.department)}")
        tax = self._tax_for_item(it)
        tax_id = self.extraction.tax_id_for(it)
        if tax is not None:
            bits.append(f"Tax: {tax.label}")
        elif tax_id:
            bits.append(f"Tax: {tax_id} (no rate set)")
        if it.code_format:
            bits.append(f"Format: {it.code_format}")
        if not it.active:
            bits.append("⚠ INACTIVE ITEM")
        prefix = "✓ Scanned  " if scanned else ""
        self.meta_lbl.config(text=prefix + "   ".join(bits),
                            fg=INACTIVE if not it.active else MUTED)

    def _show_miss(self, code: str):
        self._shown_item = None
        self.add_btn.pack_forget()
        self.desc_lbl.config(text="No match")
        self.price_lbl.config(text="-", fg=MISS)
        self.meta_lbl.config(text=f"✗ Nothing found for “{code}”. "
                                  f"Check the code or search by description.", fg=MISS)

    # -- updates ------------------------------------------------------------

    def _cleanup_old_retry(self, attempts: int):
        """Delete the leftover *.old from a self-update, retrying while the
        just-replaced process still holds it locked."""
        if updater.cleanup_old() or attempts <= 0:
            return
        self.after(2500, lambda: self._cleanup_old_retry(attempts - 1))

    def check_updates(self, manual: bool):
        """Kick off a background check against GitHub Releases.

        *manual* True comes from the Help menu and reports "you're up to date"
        or errors; the silent startup check stays quiet unless an update exists.
        """
        if manual:
            self._set_status("Checking for updates…")

        def worker():
            try:
                info = updater.check_for_update()
                self._update_queue.put(("ok", info, manual))
            except Exception as exc:
                self._update_queue.put(("err", exc, manual))

        threading.Thread(target=worker, daemon=True).start()
        self.after(50, self._poll_update_check)

    def _poll_update_check(self):
        try:
            kind, payload, manual = self._update_queue.get_nowait()
        except queue.Empty:
            self.after(50, self._poll_update_check)
            return
        if kind == "err":
            if manual:
                messagebox.showwarning(
                    APP_TITLE,
                    "Could not check for updates.\n\n"
                    f"{payload}\n\nCheck your internet connection and try again.",
                )
                self._set_status("Update check failed.")
            return

        info: updater.UpdateInfo = payload
        if info.available:
            self._pending_update = info
            self.update_btn.config(text=f"⬆  Update to {info.latest_tag}")
            self.update_btn.pack(side="right")
            self._set_status(
                f"Update available: {info.latest_tag} (you have v{__version__}). "
                f"Click “Update” at the top right."
            )
        elif manual:
            messagebox.showinfo(
                APP_TITLE,
                f"You're up to date.\n\nInstalled version: v{__version__}",
            )
            self._set_status(f"Up to date (v{__version__}).")

    def on_update_click(self):
        info = self._pending_update
        if not info:
            return
        if not updater.is_frozen():
            messagebox.showinfo(
                APP_TITLE,
                f"A newer version ({info.latest_tag}) is available.\n\n"
                "You're running from source, so update with 'git pull' (or "
                "download the new .exe from the Releases page).",
            )
            webbrowser.open(info.page)
            return

        notes = (info.notes or "").strip()
        if len(notes) > 500:
            notes = notes[:500] + "…"
        msg = (f"Update from v{__version__} to {info.latest_tag}?\n\n"
               "The app will download the new version, replace itself, and "
               "restart automatically.")
        if notes:
            msg += f"\n\nWhat's new:\n{notes}"
        if not messagebox.askyesno(APP_TITLE, msg):
            return
        self._run_self_update(info)

    def _run_self_update(self, info: updater.UpdateInfo):
        # Modal progress dialog.
        dlg = tk.Toplevel(self)
        dlg.title("Updating…")
        dlg.configure(bg=BG)
        dlg.transient(self)
        dlg.resizable(False, False)
        dlg.protocol("WM_DELETE_WINDOW", lambda: None)  # no close mid-update
        tk.Label(dlg, text=f"Downloading {info.latest_tag}…", font=self.f_label,
                 bg=BG, fg="#111827").pack(padx=self._px(24), pady=(self._px(18), self._px(8)))
        bar = ttk.Progressbar(dlg, mode="determinate", length=self._px(320),
                              maximum=100)
        bar.pack(padx=self._px(24), pady=(0, self._px(6)))
        pct = tk.Label(dlg, text="0%", font=self.f_meta, bg=BG, fg=MUTED)
        pct.pack(padx=self._px(24), pady=(0, self._px(18)))
        dlg.update_idletasks()
        dlg.grab_set()

        progress_q: queue.Queue = queue.Queue()

        def progress_cb(done, total):
            progress_q.put(("progress", done, total))

        def worker():
            try:
                updater.download_and_apply(info.url, progress_cb)
                progress_q.put(("done", None, None))
            except Exception as exc:
                progress_q.put(("error", exc, None))

        threading.Thread(target=worker, daemon=True).start()

        def poll():
            try:
                kind, a, b = progress_q.get_nowait()
            except queue.Empty:
                self.after(60, poll)
                return
            if kind == "progress":
                done, total = a, b
                if total:
                    p = int(done * 100 / total)
                    bar.config(mode="determinate", value=p)
                    pct.config(text=f"{p}%  ({done // 1024:,} / {total // 1024:,} KB)")
                else:
                    bar.config(mode="indeterminate")
                    bar.start(12)
                    pct.config(text=f"{done // 1024:,} KB")
                self.after(60, poll)
            elif kind == "done":
                pct.config(text="Restarting…")
                self.after(400, self._finish_update)
            else:  # error
                dlg.grab_release()
                dlg.destroy()
                messagebox.showerror(
                    APP_TITLE,
                    f"Update failed:\n\n{a}\n\n"
                    "Your current version is unchanged. You can download the "
                    "latest .exe manually from the Releases page.",
                )
                self._set_status("Update failed - current version kept.")

        self.after(60, poll)

    def _finish_update(self):
        # The new copy has been launched by updater.download_and_apply(); quit
        # this one so it can take over.
        self.destroy()

    # -- about --------------------------------------------------------------

    def show_about(self):
        dlg = tk.Toplevel(self)
        dlg.title(f"About {APP_TITLE}")
        dlg.configure(bg=CARD)
        dlg.transient(self)
        dlg.resizable(False, False)

        pad = self._px(24)
        tk.Label(dlg, text=APP_TITLE, font=self.f_desc, bg=CARD, fg="#111827"
                 ).pack(anchor="w", padx=pad, pady=(pad, 0))
        tk.Label(dlg, text=f"Version {__version__}", font=self.f_meta, bg=CARD,
                 fg=MUTED).pack(anchor="w", padx=pad, pady=(0, self._px(12)))

        legal = tk.Label(dlg, text=DISCLAIMER, font=self.f_meta, bg=CARD,
                         fg="#374151", justify="left", wraplength=self._px(440))
        legal.pack(anchor="w", padx=pad)

        link = tk.Label(dlg, text=REPO_URL, font=self.f_meta, bg=CARD,
                        fg=ACCENT, cursor="hand2")
        link.pack(anchor="w", padx=pad, pady=(self._px(12), 0))
        link.bind("<Button-1>", lambda e: webbrowser.open(REPO_URL))

        btns = tk.Frame(dlg, bg=CARD)
        btns.pack(fill="x", padx=pad, pady=pad)
        tk.Button(btns, text="Check for Updates…", font=self.f_label,
                  bg="#e5e7eb", fg="#111827", relief="flat", padx=12, pady=6,
                  cursor="hand2",
                  command=lambda: self.check_updates(manual=True)).pack(side="left")
        tk.Button(btns, text="Close", font=self.f_label, bg=ACCENT, fg="white",
                  activebackground=ACCENT_DK, activeforeground="white", relief="flat",
                  padx=16, pady=6, cursor="hand2",
                  command=dlg.destroy).pack(side="right")

        dlg.update_idletasks()
        # center over the main window
        x = self.winfo_rootx() + (self.winfo_width() - dlg.winfo_width()) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dlg.winfo_height()) // 3
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.grab_set()

    # -- misc ---------------------------------------------------------------

    def _set_status(self, text: str):
        self.status.config(text=text)


def _money(value) -> str:
    return f"${value:,.2f}"


def main():
    enable_dpi_awareness()  # ScannerApp() also calls this; harmless if repeated
    app = ScannerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
