"""Native desktop GUI for the Pan-India Multi-Modal Journey Optimizer (Windows-ready)."""

from __future__ import annotations

import calendar
import ctypes
import sys
import threading
import tkinter as tk
from datetime import date, timedelta
from tkinter import messagebox, ttk

from typing import Callable

from config import (
    DEFAULT_DEST_RADIUS_KM,
    DEFAULT_DESTINATION_CITY,
    DEFAULT_ORIGIN_CITY,
    DEFAULT_ORIGIN_RADIUS_KM,
    FLIGHT_BOOKING_WINDOW_DAYS,
    LOCAL_TRANSFER_RATE_PER_KM,
    MAX_RAIL_PAIRS,
    MAX_TRAINS_TOTAL,
    TRAIN_BOOKING_WINDOW_DAYS,
    use_mock_providers,
)
from models import AvailabilityStatus, OptimizationResult, PreferenceMode, RouteOption, TransportMode
from optimizer import optimize_routes
from providers import get_flight_provider, get_hub_provider, get_train_provider


def format_duration(minutes: int) -> str:
    """Format duration in minutes as 'Xh Ym'."""
    hours, rem = divmod(minutes, 60)
    if hours == 0:
        return f"{rem}m"
    return f"{hours}h {rem:02d}m"


def status_tag_for(status: AvailabilityStatus) -> str:
    """Map availability status to a Treeview row color tag."""
    kind = status.status_type
    if kind in {"AVL", "CNF"}:
        return "avl"
    if kind == "REGRET":
        return "regret"
    if kind == "RAC":
        return "warn"
    if kind in {"GNWL", "WL"} and status.waitlist_number <= 15:
        return "warn"
    if kind == "RLWL" and status.waitlist_number <= 8:
        return "warn"
    return "danger"


def format_route_row(route: RouteOption) -> tuple[str, ...]:
    """Format a RouteOption into display cells for the GUI table."""
    leg = route.transit_leg
    fm = route.first_mile_leg
    lm = route.last_mile_leg
    local_cost = fm.cost_inr + lm.cost_inr
    mode_label = "Train" if leg.mode == "rail" else "Flight"

    return (
        f"#{route.rank}",
        f"{route.origin_hub.code} → {route.dest_hub.code}",
        mode_label,
        f"{leg.service_id} · {leg.service_name}",
        leg.cabin_or_class,
        f"{leg.departure_time} → {leg.arrival_time}",
        f"₹{local_cost:,.0f} ({fm.cost_inr:,.0f}+{lm.cost_inr:,.0f})",
        f"₹{leg.cost_inr:,.0f} ({format_duration(leg.duration_minutes)})",
        leg.availability.raw_label,
        f"₹{route.total_cost_inr:,.0f}",
        format_duration(route.total_duration_minutes),
        f"{route.score:.3f}",
    )


def format_route_breakdown(route: RouteOption) -> str:
    """Build a human-friendly 3-leg summary string for the selected route."""
    fm = route.first_mile_leg
    leg = route.transit_leg
    lm = route.last_mile_leg
    return (
        f"Selected #{route.rank}: {route.origin_hub.name} ({route.origin_hub.code}) → "
        f"{route.dest_hub.name} ({route.dest_hub.code})\n"
        f"1) First-Mile ({fm.label}): {fm.road_distance_km:.1f} km · "
        f"~{format_duration(fm.duration_minutes)} · ₹{fm.cost_inr:,.0f}   |   "
        f"2) Main {leg.mode.title()}: {leg.service_id} ({leg.cabin_or_class}, "
        f"{leg.availability.raw_label}) · {format_duration(leg.duration_minutes)} "
        f"(+{route.buffer_minutes}m boarding buffer) · ₹{leg.cost_inr:,.0f}   |   "
        f"3) Last-Mile ({lm.label}): {lm.road_distance_km:.1f} km · "
        f"~{format_duration(lm.duration_minutes)} · ₹{lm.cost_inr:,.0f}"
    )


def _enable_windows_hidpi() -> None:
    """Improve font and widget sharpness on Windows 10/11 HiDPI screens."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def parse_class_choice(
    choice: str,
) -> tuple[tuple[str, ...] | None, int | None, bool]:
    """Map GUI class selector value to (preferred_classes, max_classes_per_train, strict_classes)."""
    val = choice.strip()
    if val == "Auto (1/train)":
        return (None, 1, False)
    if val == "Top 2 (Pref)":
        return (None, 2, False)
    if val == "Top 3 (Pref)":
        return (None, 3, False)
    if val:
        return ((val.upper(),), 1, True)
    return (None, None, False)


DEFAULT_TRANSPORT_MODE = "rail"


def filter_cities(cities: list[str], query: str) -> list[str]:
    """Filter city names case-insensitively, ranking prefix matches before substring matches."""
    q = query.strip().lower()
    if not q:
        return list(cities)
    starts = [c for c in cities if c.lower().startswith(q)]
    contains = [c for c in cities if q in c.lower() and not c.lower().startswith(q)]
    return starts + contains


THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#0f172a",
        "surface": "#1e293b",
        "surface_alt": "#263348",
        "border": "#334155",
        "fg": "#f1f5f9",
        "muted": "#94a3b8",
        "input_bg": "#0f172a",
        "input_fg": "#f8fafc",
        "button_bg": "#334155",
        "button_active": "#475569",
        "accent": "#2563eb",
        "accent_active": "#1d4ed8",
        "accent_fg": "#ffffff",
        "select_bg": "#1d4ed8",
        "select_fg": "#ffffff",
        "avl_bg": "#064e3b",
        "avl_fg": "#6ee7b7",
        "warn_bg": "#451a03",
        "warn_fg": "#fcd34d",
        "danger_bg": "#450a0a",
        "danger_fg": "#fca5a5",
        "regret_bg": "#7f1d1d",
        "regret_fg": "#ffffff",
        "today_bg": "#1e3a8a",
    },
    "light": {
        "bg": "#f1f5f9",
        "surface": "#ffffff",
        "surface_alt": "#e2e8f0",
        "border": "#cbd5e1",
        "fg": "#0f172a",
        "muted": "#475569",
        "input_bg": "#ffffff",
        "input_fg": "#0f172a",
        "button_bg": "#e2e8f0",
        "button_active": "#cbd5e1",
        "accent": "#2563eb",
        "accent_active": "#1d4ed8",
        "accent_fg": "#ffffff",
        "select_bg": "#2563eb",
        "select_fg": "#ffffff",
        "avl_bg": "#dcfce7",
        "avl_fg": "#166534",
        "warn_bg": "#fef3c7",
        "warn_fg": "#92400e",
        "danger_bg": "#fee2e2",
        "danger_fg": "#991b1b",
        "regret_bg": "#b91c1c",
        "regret_fg": "#ffffff",
        "today_bg": "#dbeafe",
    },
}


class CitySearchDialog(tk.Toplevel):
    """Modal searchable city picker dialog."""

    def __init__(
        self,
        parent: tk.Misc,
        title: str,
        cities: list[str],
        initial_query: str,
        palette: dict[str, str],
        on_select: Callable[[str], None],
    ) -> None:
        super().__init__(parent)
        self.title(title)
        self.transient(parent)  # type: ignore[arg-type]
        self.grab_set()
        self.resizable(True, True)
        self.geometry("360x420")
        self.configure(bg=palette["bg"])

        self._cities = cities
        self._on_select = on_select
        self._query_var = tk.StringVar(value=initial_query if initial_query not in cities else "")

        container = ttk.Frame(self, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        ttk.Label(container, text="Type to search cities:", style="Banner.TLabel").pack(
            anchor=tk.W, pady=(0, 6)
        )
        self._entry = ttk.Entry(container, textvariable=self._query_var)
        self._entry.pack(fill=tk.X, pady=(0, 8))

        list_frame = ttk.Frame(container)
        list_frame.pack(fill=tk.BOTH, expand=True)

        self._listbox = tk.Listbox(
            list_frame,
            bg=palette["input_bg"],
            fg=palette["input_fg"],
            selectbackground=palette["select_bg"],
            selectforeground=palette["select_fg"],
            highlightthickness=1,
            highlightbackground=palette["border"],
            relief=tk.FLAT,
            activestyle="none",
            font=("Segoe UI", 10) if sys.platform == "win32" else ("Sans", 10),
        )
        scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self._listbox.yview)
        self._listbox.configure(yscrollcommand=scroll.set)
        self._listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        btn_row = ttk.Frame(container)
        btn_row.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(btn_row, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="Select", style="Accent.TButton", command=self._confirm).pack(
            side=tk.RIGHT, padx=(0, 6)
        )

        self._query_var.trace_add("write", lambda *_: self._refresh())
        self._listbox.bind("<Double-Button-1>", lambda _e: self._confirm())
        self._listbox.bind("<Return>", lambda _e: self._confirm())
        self._entry.bind("<Return>", lambda _e: self._confirm())
        self._entry.bind("<Down>", self._focus_list)
        self.bind("<Escape>", lambda _e: self.destroy())

        self._refresh()
        self._entry.focus_set()

    def _refresh(self) -> None:
        matches = filter_cities(self._cities, self._query_var.get())
        self._listbox.delete(0, tk.END)
        for city in matches:
            self._listbox.insert(tk.END, city)
        if matches:
            self._listbox.selection_set(0)

    def _focus_list(self, _event: tk.Event[tk.Misc]) -> str:
        self._listbox.focus_set()
        return "break"

    def _confirm(self) -> None:
        sel = self._listbox.curselection()
        if not sel:
            return
        city = self._listbox.get(sel[0])
        self._on_select(city)
        self.destroy()


class CalendarDialog(tk.Toplevel):
    """Modal calendar date picker dialog using Python's stdlib calendar."""

    def __init__(
        self,
        parent: tk.Misc,
        initial_date: date,
        palette: dict[str, str],
        on_select: Callable[[date], None],
    ) -> None:
        super().__init__(parent)
        self.title("Select Travel Date")
        self.transient(parent)  # type: ignore[arg-type]
        self.grab_set()
        self.resizable(False, False)
        self.configure(bg=palette["bg"])

        self._palette = palette
        self._on_select = on_select
        self._selected = initial_date
        self._year = initial_date.year
        self._month = initial_date.month

        container = ttk.Frame(self, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        nav = ttk.Frame(container)
        nav.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(nav, text="◀", width=3, command=self._prev_month).pack(side=tk.LEFT)
        self._month_label = ttk.Label(nav, text="", style="Banner.TLabel", anchor=tk.CENTER)
        self._month_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        ttk.Button(nav, text="▶", width=3, command=self._next_month).pack(side=tk.RIGHT)

        self._grid = ttk.Frame(container)
        self._grid.pack()

        footer = ttk.Frame(container)
        footer.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(footer, text="Today", command=self._pick_today).pack(side=tk.LEFT)
        ttk.Button(footer, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)

        self.bind("<Escape>", lambda _e: self.destroy())
        self._render_month()

    def _prev_month(self) -> None:
        if self._month == 1:
            self._month = 12
            self._year -= 1
        else:
            self._month -= 1
        self._render_month()

    def _next_month(self) -> None:
        if self._month == 12:
            self._month = 1
            self._year += 1
        else:
            self._month += 1
        self._render_month()

    def _pick_today(self) -> None:
        self._on_select(date.today())
        self.destroy()

    def _pick_day(self, day: int) -> None:
        self._on_select(date(self._year, self._month, day))
        self.destroy()

    def _render_month(self) -> None:
        for child in self._grid.winfo_children():
            child.destroy()

        self._month_label.configure(text=f"{calendar.month_name[self._month]} {self._year}")
        p = self._palette
        today = date.today()

        for col, name in enumerate(("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")):
            ttk.Label(self._grid, text=name, width=4, anchor=tk.CENTER, style="Muted.TLabel").grid(
                row=0, column=col, padx=2, pady=(0, 4)
            )

        for row_idx, week in enumerate(calendar.monthcalendar(self._year, self._month), start=1):
            for col_idx, day in enumerate(week):
                if day == 0:
                    ttk.Label(self._grid, text="", width=4).grid(row=row_idx, column=col_idx, padx=2, pady=2)
                    continue
                current = date(self._year, self._month, day)
                bg = p["button_bg"]
                fg = p["fg"]
                if current == self._selected:
                    bg = p["accent"]
                    fg = p["accent_fg"]
                elif current == today:
                    bg = p["today_bg"]
                elif current < today:
                    fg = p["muted"]

                btn = tk.Button(
                    self._grid,
                    text=str(day),
                    width=3,
                    relief=tk.FLAT,
                    bd=0,
                    bg=bg,
                    fg=fg,
                    activebackground=p["accent_active"],
                    activeforeground=p["accent_fg"],
                    cursor="hand2",
                    command=lambda d=day: self._pick_day(d),
                )
                btn.grid(row=row_idx, column=col_idx, padx=2, pady=2)


class JourneyOptimizerApp:
    """Tkinter/ttk native desktop interface for multi-modal route planning."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Pan-India Multi-Modal Journey Optimizer")
        self.root.geometry("1220x760")
        self.root.minsize(980, 620)

        self._theme_name = "dark"
        self.theme_btn_var = tk.StringVar(value="☀ Light")
        self._configure_theme()
        self.cities = sorted(c.name for c in get_hub_provider().load_cities())
        self._routes_by_iid: dict[str, RouteOption] = {}

        self.origin_var = tk.StringVar(value=DEFAULT_ORIGIN_CITY)
        self.dest_var = tk.StringVar(value=DEFAULT_DESTINATION_CITY)
        self.date_var = tk.StringVar(value=(date.today() + timedelta(days=10)).isoformat())
        self.origin_radius_var = tk.StringVar(value=f"{DEFAULT_ORIGIN_RADIUS_KM:g}")
        self.dest_radius_var = tk.StringVar(value=f"{DEFAULT_DEST_RADIUS_KM:g}")
        self.preference_var = tk.StringVar(value="balanced")
        self.mode_var = tk.StringVar(value=DEFAULT_TRANSPORT_MODE)
        self.class_var = tk.StringVar(value="Top 2 (Pref)")
        self.budget_var = tk.StringVar(value="")
        self.use_mock_var = tk.BooleanVar(value=use_mock_providers())
        self._search_gen = 0

        self.banner_var = tk.StringVar(
            value="Ready — click 'Find Best Routes' to search (no API credits used until you search)."
        )
        self.hubs_var = tk.StringVar(value="")
        self.detail_var = tk.StringVar(value="Click any route row to inspect its 3-leg breakdown.")

        self._build_layout()

    def _configure_theme(self) -> None:
        style = ttk.Style(self.root)
        available = style.theme_names()
        if "clam" in available:
            style.theme_use("clam")
        elif sys.platform == "win32" and "vista" in available:
            style.theme_use("vista")

        p = THEMES[self._theme_name]
        base_font = ("Segoe UI", 10) if sys.platform == "win32" else ("Sans", 10)
        bold_font = ("Segoe UI", 10, "bold") if sys.platform == "win32" else ("Sans", 10, "bold")
        title_font = ("Segoe UI", 14, "bold") if sys.platform == "win32" else ("Sans", 14, "bold")

        self.root.configure(bg=p["bg"])
        self.root.option_add("*TCombobox*Listbox.background", p["input_bg"])
        self.root.option_add("*TCombobox*Listbox.foreground", p["input_fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", p["select_bg"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", p["select_fg"])

        style.configure(".", font=base_font, background=p["bg"], foreground=p["fg"])
        style.configure("TFrame", background=p["bg"])
        style.configure("Card.TFrame", background=p["surface"])
        style.configure("TLabel", background=p["bg"], foreground=p["fg"])
        style.configure("Muted.TLabel", background=p["bg"], foreground=p["muted"])
        style.configure("Title.TLabel", font=title_font, background=p["bg"], foreground=p["fg"])
        style.configure("Banner.TLabel", font=bold_font, background=p["surface"], foreground=p["fg"])

        style.configure(
            "TLabelframe",
            background=p["surface"],
            foreground=p["fg"],
            bordercolor=p["border"],
            lightcolor=p["border"],
            darkcolor=p["border"],
        )
        style.configure("TLabelframe.Label", font=bold_font, background=p["surface"], foreground=p["fg"])
        style.configure("Card.TLabel", background=p["surface"], foreground=p["fg"])

        style.configure(
            "TButton",
            background=p["button_bg"],
            foreground=p["fg"],
            bordercolor=p["border"],
            padding=(8, 4),
        )
        style.map(
            "TButton",
            background=[("active", p["button_active"]), ("pressed", p["button_active"])],
        )

        style.configure(
            "Accent.TButton",
            font=bold_font,
            background=p["accent"],
            foreground=p["accent_fg"],
            bordercolor=p["accent"],
            padding=(12, 5),
        )
        style.map(
            "Accent.TButton",
            background=[("active", p["accent_active"]), ("pressed", p["accent_active"])],
            foreground=[("active", p["accent_fg"])],
        )

        style.configure(
            "TEntry",
            fieldbackground=p["input_bg"],
            foreground=p["input_fg"],
            insertcolor=p["fg"],
            bordercolor=p["border"],
        )
        style.configure(
            "TCombobox",
            fieldbackground=p["input_bg"],
            background=p["button_bg"],
            foreground=p["input_fg"],
            arrowcolor=p["fg"],
            bordercolor=p["border"],
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", p["input_bg"])],
            foreground=[("readonly", p["input_fg"])],
            selectbackground=[("readonly", p["select_bg"])],
            selectforeground=[("readonly", p["select_fg"])],
        )
        style.configure(
            "TSpinbox",
            fieldbackground=p["input_bg"],
            background=p["button_bg"],
            foreground=p["input_fg"],
            arrowcolor=p["fg"],
            bordercolor=p["border"],
        )
        style.configure("TCheckbutton", background=p["surface"], foreground=p["fg"])
        style.map("TCheckbutton", background=[("active", p["surface"])])

        style.configure(
            "Treeview",
            rowheight=26,
            font=base_font,
            background=p["surface"],
            fieldbackground=p["surface"],
            foreground=p["fg"],
            bordercolor=p["border"],
        )
        style.map(
            "Treeview",
            background=[("selected", p["select_bg"])],
            foreground=[("selected", p["select_fg"])],
        )
        style.configure(
            "Treeview.Heading",
            font=bold_font,
            background=p["surface_alt"],
            foreground=p["fg"],
            bordercolor=p["border"],
        )
        style.map("Treeview.Heading", background=[("active", p["button_active"])])
        style.configure(
            "Vertical.TScrollbar",
            background=p["button_bg"],
            troughcolor=p["bg"],
            arrowcolor=p["fg"],
            bordercolor=p["border"],
        )

        if hasattr(self, "tree"):
            self._apply_tree_tags()

    def _apply_tree_tags(self) -> None:
        p = THEMES[self._theme_name]
        self.tree.tag_configure("avl", foreground=p["avl_fg"], background=p["avl_bg"])
        self.tree.tag_configure("warn", foreground=p["warn_fg"], background=p["warn_bg"])
        self.tree.tag_configure("danger", foreground=p["danger_fg"], background=p["danger_bg"])
        self.tree.tag_configure("regret", foreground=p["regret_fg"], background=p["regret_bg"])

    def _toggle_theme(self) -> None:
        self._theme_name = "light" if self._theme_name == "dark" else "dark"
        self.theme_btn_var.set("☀ Light" if self._theme_name == "dark" else "🌙 Dark")
        self._configure_theme()

    def _build_layout(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(
            header,
            text="Pan-India Multi-Modal Journey Optimizer",
            style="Title.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Button(
            header,
            textvariable=self.theme_btn_var,
            width=9,
            command=self._toggle_theme,
        ).pack(side=tk.RIGHT, padx=(10, 0))
        ttk.Label(
            header,
            text=(
                f"Trains: 0–{TRAIN_BOOKING_WINDOW_DAYS}d  ·  "
                f"Flights: 0–{FLIGHT_BOOKING_WINDOW_DAYS}d  ·  "
                f"Bus + Auto: ₹{LOCAL_TRANSFER_RATE_PER_KM:g}/km"
            ),
            style="Muted.TLabel",
        ).pack(side=tk.RIGHT)

        controls = ttk.LabelFrame(outer, text="Trip Parameters", padding=10)
        controls.pack(fill=tk.X, pady=(0, 10))

        # Row 0: From (searchable), Swap, To (searchable), Date + Calendar, Quick date buttons
        ttk.Label(controls, text="From City:", style="Card.TLabel").grid(
            row=0, column=0, sticky=tk.W, padx=4, pady=4
        )
        origin_box = ttk.Frame(controls, style="Card.TFrame")
        origin_box.grid(row=0, column=1, sticky=tk.W, padx=4, pady=4)
        self.origin_combo = ttk.Combobox(
            origin_box, textvariable=self.origin_var, values=self.cities, width=16
        )
        self.origin_combo.pack(side=tk.LEFT)
        self.origin_combo.bind(
            "<KeyRelease>", lambda _e: self._filter_combo(self.origin_combo, self.origin_var)
        )
        ttk.Button(
            origin_box,
            text="🔍",
            width=3,
            command=lambda: self._open_city_search("Select Origin City", self.origin_var),
        ).pack(side=tk.LEFT, padx=(3, 0))

        ttk.Button(controls, text="⇄", width=3, command=self._swap_cities).grid(
            row=0, column=2, padx=4, pady=4
        )

        ttk.Label(controls, text="To City:", style="Card.TLabel").grid(
            row=0, column=3, sticky=tk.W, padx=4, pady=4
        )
        dest_box = ttk.Frame(controls, style="Card.TFrame")
        dest_box.grid(row=0, column=4, sticky=tk.W, padx=4, pady=4)
        self.dest_combo = ttk.Combobox(
            dest_box, textvariable=self.dest_var, values=self.cities, width=16
        )
        self.dest_combo.pack(side=tk.LEFT)
        self.dest_combo.bind(
            "<KeyRelease>", lambda _e: self._filter_combo(self.dest_combo, self.dest_var)
        )
        ttk.Button(
            dest_box,
            text="🔍",
            width=3,
            command=lambda: self._open_city_search("Select Destination City", self.dest_var),
        ).pack(side=tk.LEFT, padx=(3, 0))

        ttk.Label(controls, text="Travel Date:", style="Card.TLabel").grid(
            row=0, column=5, sticky=tk.W, padx=(12, 4), pady=4
        )
        date_box = ttk.Frame(controls, style="Card.TFrame")
        date_box.grid(row=0, column=6, sticky=tk.W, padx=4, pady=4)
        ttk.Entry(date_box, textvariable=self.date_var, width=11).pack(side=tk.LEFT)
        ttk.Button(date_box, text="📅", width=3, command=self._open_calendar).pack(
            side=tk.LEFT, padx=(3, 0)
        )

        quick_dates = ttk.Frame(controls, style="Card.TFrame")
        quick_dates.grid(row=0, column=7, columnspan=3, sticky=tk.W, padx=4, pady=4)
        for label, offset in (("+1d", 1), ("+15d", 15), ("+45d", 45), ("+90d (Air)", 90)):
            ttk.Button(
                quick_dates,
                text=label,
                command=lambda d=offset: self._set_days_ahead(d),
            ).pack(side=tk.LEFT, padx=2)

        # Row 1: Radii, Preference, Mode, Budget, Search button
        ttk.Label(controls, text="Origin Radius (km):", style="Card.TLabel").grid(
            row=1, column=0, sticky=tk.W, padx=4, pady=4
        )
        ttk.Spinbox(
            controls, from_=10, to=300, increment=10, textvariable=self.origin_radius_var, width=8
        ).grid(row=1, column=1, sticky=tk.W, padx=4, pady=4)

        ttk.Label(controls, text="Dest Radius (km):", style="Card.TLabel").grid(
            row=1, column=3, sticky=tk.W, padx=4, pady=4
        )
        ttk.Spinbox(
            controls, from_=10, to=300, increment=10, textvariable=self.dest_radius_var, width=8
        ).grid(row=1, column=4, sticky=tk.W, padx=4, pady=4)

        ttk.Label(controls, text="Priority:", style="Card.TLabel").grid(
            row=1, column=5, sticky=tk.W, padx=(12, 4), pady=4
        )
        ttk.Combobox(
            controls,
            textvariable=self.preference_var,
            values=["balanced", "cheapest", "fastest", "reliable"],
            state="readonly",
            width=11,
        ).grid(row=1, column=6, sticky=tk.W, padx=4, pady=4)

        mode_class_frame = ttk.Frame(controls, style="Card.TFrame")
        mode_class_frame.grid(row=1, column=7, columnspan=2, sticky=tk.W, padx=(8, 4), pady=4)
        ttk.Label(mode_class_frame, text="Mode:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            mode_class_frame,
            textvariable=self.mode_var,
            values=["all", "rail", "flight"],
            state="readonly",
            width=6,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(mode_class_frame, text="Class:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            mode_class_frame,
            textvariable=self.class_var,
            values=[
                "Top 2 (Pref)",
                "Auto (1/train)",
                "Top 3 (Pref)",
                "3A",
                "SL",
                "3E",
                "2A",
                "1A",
                "CC",
                "EC",
                "2S",
            ],
            state="readonly",
            width=13,
        ).pack(side=tk.LEFT)

        budget_frame = ttk.Frame(controls, style="Card.TFrame")
        budget_frame.grid(row=1, column=9, sticky=tk.E, padx=4, pady=4)
        ttk.Checkbutton(
            budget_frame, text="Mock", variable=self.use_mock_var
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(budget_frame, text="Max ₹:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(budget_frame, textvariable=self.budget_var, width=8).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            budget_frame,
            text="Find Best Routes",
            style="Accent.TButton",
            command=self.run_search,
        ).pack(side=tk.LEFT)

        # Summary Banner
        summary = ttk.LabelFrame(outer, text="Summary", padding=8)
        summary.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(summary, textvariable=self.banner_var, style="Banner.TLabel").pack(anchor=tk.W)
        ttk.Label(summary, textvariable=self.hubs_var, style="Card.TLabel", wraplength=1160).pack(
            anchor=tk.W, pady=(2, 0)
        )

        # Results Treeview
        table_frame = ttk.Frame(outer)
        table_frame.pack(fill=tk.BOTH, expand=True)

        columns = (
            "rank",
            "corridor",
            "mode",
            "service",
            "class",
            "timing",
            "local",
            "main",
            "status",
            "total",
            "duration",
            "score",
        )
        headings = {
            "rank": "#",
            "corridor": "Corridor",
            "mode": "Mode",
            "service": "Service",
            "class": "Class",
            "timing": "Dep → Arr",
            "local": "1st+Last (₹4/km)",
            "main": "Main Leg",
            "status": "Availability",
            "total": "Total Cost",
            "duration": "Total Time",
            "score": "Score",
        }
        widths = {
            "rank": 46,
            "corridor": 105,
            "mode": 62,
            "service": 210,
            "class": 72,
            "timing": 110,
            "local": 135,
            "main": 125,
            "status": 96,
            "total": 85,
            "duration": 85,
            "score": 65,
        }

        self.tree = ttk.Treeview(
            table_frame, columns=columns, show="headings", selectmode="browse"
        )
        for col in columns:
            anchor = tk.CENTER if col in {"rank", "mode", "class", "status"} else tk.W
            if col in {"local", "main", "total", "duration", "score"}:
                anchor = tk.E
            self.tree.heading(col, text=headings[col])
            self.tree.column(col, width=widths[col], anchor=anchor, stretch=(col == "service"))

        self._apply_tree_tags()

        yscroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", self._on_row_select)

        # Detail Strip
        detail_box = ttk.LabelFrame(outer, text="Selected Route Breakdown", padding=8)
        detail_box.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(detail_box, textvariable=self.detail_var, style="Card.TLabel", wraplength=1160).pack(
            anchor=tk.W
        )

    def _filter_combo(self, combo: ttk.Combobox, var: tk.StringVar) -> None:
        combo["values"] = filter_cities(self.cities, var.get())

    def _open_city_search(self, title: str, target_var: tk.StringVar) -> None:
        CitySearchDialog(
            parent=self.root,
            title=title,
            cities=self.cities,
            initial_query=target_var.get(),
            palette=THEMES[self._theme_name],
            on_select=target_var.set,
        )

    def _open_calendar(self) -> None:
        try:
            current = date.fromisoformat(self.date_var.get().strip())
        except ValueError:
            current = date.today() + timedelta(days=10)
        CalendarDialog(
            parent=self.root,
            initial_date=current,
            palette=THEMES[self._theme_name],
            on_select=lambda d: self.date_var.set(d.isoformat()),
        )

    def _swap_cities(self) -> None:
        orig, dest = self.origin_var.get(), self.dest_var.get()
        self.origin_var.set(dest)
        self.dest_var.set(orig)

    def _set_days_ahead(self, days: int) -> None:
        self.date_var.set((date.today() + timedelta(days=days)).isoformat())

    def _on_row_select(self, _event: tk.Event[tk.Misc]) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        route = self._routes_by_iid.get(selection[0])
        if route is not None:
            self.detail_var.set(format_route_breakdown(route))

    def run_search(self, show_error_dialog: bool = True) -> None:
        """Validate inputs and run search in a background thread (10 nearest first, up to 20)."""
        try:
            travel_date = date.fromisoformat(self.date_var.get().strip())
            origin_radius = float(self.origin_radius_var.get().strip())
            dest_radius = float(self.dest_radius_var.get().strip())
            raw_budget = self.budget_var.get().strip()
            max_budget = float(raw_budget) if raw_budget else None
        except ValueError as exc:
            if show_error_dialog:
                messagebox.showerror("Invalid Input", f"Please check your date or numbers:\n{exc}")
            return

        mode_val = self.mode_var.get()
        mode_filter: TransportMode | None = None if mode_val == "all" else mode_val  # type: ignore[assignment]
        pref: PreferenceMode = self.preference_var.get()  # type: ignore[assignment]
        use_mock = self.use_mock_var.get()
        origin_city = self.origin_var.get().strip()
        dest_city = self.dest_var.get().strip()
        pref_classes, max_classes, strict_classes = parse_class_choice(self.class_var.get())

        self._search_gen += 1
        gen = self._search_gen
        self.banner_var.set("Searching nearest stations and schedules...")

        def _worker() -> None:
            try:
                result = optimize_routes(
                    origin_city=origin_city,
                    destination_city=dest_city,
                    travel_date=travel_date,
                    origin_radius_km=origin_radius,
                    dest_radius_km=dest_radius,
                    preference=pref,
                    mode_filter=mode_filter,
                    max_budget_inr=max_budget,
                    max_rail_pairs=MAX_RAIL_PAIRS,
                    max_trains_total=MAX_TRAINS_TOTAL,
                    preferred_classes=pref_classes,
                    max_classes_per_train=max_classes,
                    strict_classes=strict_classes,
                    train_provider=get_train_provider(force_mock=use_mock),
                    flight_provider=get_flight_provider(force_mock=use_mock),
                )
            except (ValueError, RuntimeError) as exc:
                self.root.after(0, self._handle_error, gen, exc, show_error_dialog)
                return

            self.root.after(
                0, self._render_result, result, travel_date, origin_radius, dest_radius, gen
            )

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_error(self, gen: int, exc: Exception, show_error_dialog: bool) -> None:
        if gen != self._search_gen:
            return
        self.banner_var.set(f"Search unavailable: {exc}")
        self.detail_var.set(str(exc))
        if show_error_dialog:
            messagebox.showerror("Search Error", str(exc))

    def _render_result(
        self,
        result: OptimizationResult,
        travel_date: date,
        origin_radius: float,
        dest_radius: float,
        gen: int | None = None,
    ) -> None:
        if gen is not None and gen != self._search_gen:
            return
        for item in self.tree.get_children():
            self.tree.delete(item)
        self._routes_by_iid.clear()

        orig_codes = ", ".join(
            f"{h.code} ({h.distance_from_origin_km:.0f}km)"
            for h in result.included_origin_hubs[:7]
        )
        dest_codes = ", ".join(
            f"{h.code} ({h.distance_from_destination_km:.0f}km)"
            for h in result.included_dest_hubs[:7]
        )
        outside = ", ".join(
            f"{h.code} ({h.distance_from_destination_km:.0f}km)"
            for h in result.excluded_dest_hubs[:3]
        )
        hub_text = (
            f"Origin hubs (≤{origin_radius:g}km): {orig_codes or 'None'}   |   "
            f"Dest hubs (≤{dest_radius:g}km): {dest_codes or 'None'}"
        )
        if outside:
            hub_text += f"   |   Nearest outside dest radius: {outside}"
        if result.warnings:
            hub_text += f"\nNotice: {' '.join(result.warnings)}"
        self.hubs_var.set(hub_text)

        if not result.routes:
            self.banner_var.set(
                f"{result.origin_city.name} → {result.destination_city.name} on {travel_date.isoformat()} "
                f"(+{result.days_ahead}d): No matching routes found."
            )
            self.detail_var.set("Try widening the origin/destination radius or adjusting filters.")
            return

        best = result.routes[0]
        self.banner_var.set(
            f"Best Match (#1): {best.origin_hub.code} → {best.dest_hub.code} via "
            f"{best.transit_leg.service_id} ({best.transit_leg.cabin_or_class}, "
            f"{best.transit_leg.availability.raw_label}) · ₹{best.total_cost_inr:,.0f} · "
            f"{format_duration(best.total_duration_minutes)} total   "
            f"[{len(result.routes)} routes found for +{result.days_ahead}d]"
        )

        for route in result.routes:
            tag = status_tag_for(route.transit_leg.availability)
            iid = self.tree.insert("", tk.END, values=format_route_row(route), tags=(tag,))
            self._routes_by_iid[iid] = route

        first_iid = self.tree.get_children()[0]
        self.tree.selection_set(first_iid)
        self.detail_var.set(format_route_breakdown(best))


def main() -> int:
    """Launch the native desktop GUI."""
    _enable_windows_hidpi()
    root = tk.Tk()
    JourneyOptimizerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
