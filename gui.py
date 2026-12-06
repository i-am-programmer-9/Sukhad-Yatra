"""Native desktop GUI for the Pan-India Multi-Modal Journey Optimizer (Windows-ready)."""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from datetime import date, timedelta
from tkinter import messagebox, ttk

from config import (
    DEFAULT_DEST_RADIUS_KM,
    DEFAULT_DESTINATION_CITY,
    DEFAULT_ORIGIN_CITY,
    DEFAULT_ORIGIN_RADIUS_KM,
    FLIGHT_BOOKING_WINDOW_DAYS,
    LOCAL_TRANSFER_RATE_PER_KM,
    TRAIN_BOOKING_WINDOW_DAYS,
)
from models import AvailabilityStatus, OptimizationResult, PreferenceMode, RouteOption, TransportMode
from optimizer import optimize_routes
from providers import get_hub_provider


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


class JourneyOptimizerApp:
    """Tkinter/ttk native desktop interface for multi-modal route planning."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Pan-India Multi-Modal Journey Optimizer")
        self.root.geometry("1220x760")
        self.root.minsize(980, 620)

        self._configure_theme()
        self.cities = [c.name for c in get_hub_provider().load_cities()]
        self._routes_by_iid: dict[str, RouteOption] = {}

        self.origin_var = tk.StringVar(value=DEFAULT_ORIGIN_CITY)
        self.dest_var = tk.StringVar(value=DEFAULT_DESTINATION_CITY)
        self.date_var = tk.StringVar(value=(date.today() + timedelta(days=10)).isoformat())
        self.origin_radius_var = tk.StringVar(value=f"{DEFAULT_ORIGIN_RADIUS_KM:g}")
        self.dest_radius_var = tk.StringVar(value=f"{DEFAULT_DEST_RADIUS_KM:g}")
        self.preference_var = tk.StringVar(value="balanced")
        self.mode_var = tk.StringVar(value="all")
        self.budget_var = tk.StringVar(value="")

        self.banner_var = tk.StringVar(value="Choose cities, date, and radius to compare routes.")
        self.hubs_var = tk.StringVar(value="")
        self.detail_var = tk.StringVar(value="Click any route row to inspect its 3-leg breakdown.")

        self._build_layout()
        self.run_search()

    def _configure_theme(self) -> None:
        style = ttk.Style(self.root)
        available = style.theme_names()
        if sys.platform == "win32" and "vista" in available:
            style.theme_use("vista")
        elif "clam" in available:
            style.theme_use("clam")

        base_font = ("Segoe UI", 10) if sys.platform == "win32" else ("Sans", 10)
        bold_font = ("Segoe UI", 10, "bold") if sys.platform == "win32" else ("Sans", 10, "bold")
        title_font = ("Segoe UI", 14, "bold") if sys.platform == "win32" else ("Sans", 14, "bold")

        style.configure(".", font=base_font)
        style.configure("Title.TLabel", font=title_font)
        style.configure("Banner.TLabel", font=bold_font)
        style.configure("Treeview", rowheight=26, font=base_font)
        style.configure("Treeview.Heading", font=bold_font)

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
        ttk.Label(
            header,
            text=(
                f"Trains: 0–{TRAIN_BOOKING_WINDOW_DAYS}d  ·  "
                f"Flights: 0–{FLIGHT_BOOKING_WINDOW_DAYS}d  ·  "
                f"Bus + Auto: ₹{LOCAL_TRANSFER_RATE_PER_KM:g}/km"
            ),
        ).pack(side=tk.RIGHT)

        controls = ttk.LabelFrame(outer, text="Trip Parameters", padding=10)
        controls.pack(fill=tk.X, pady=(0, 10))

        # Row 0: From, Swap, To, Date, Quick date buttons
        ttk.Label(controls, text="From City:").grid(row=0, column=0, sticky=tk.W, padx=4, pady=4)
        origin_combo = ttk.Combobox(
            controls, textvariable=self.origin_var, values=self.cities, width=18
        )
        origin_combo.grid(row=0, column=1, sticky=tk.W, padx=4, pady=4)

        ttk.Button(controls, text="⇄", width=3, command=self._swap_cities).grid(
            row=0, column=2, padx=4, pady=4
        )

        ttk.Label(controls, text="To City:").grid(row=0, column=3, sticky=tk.W, padx=4, pady=4)
        dest_combo = ttk.Combobox(
            controls, textvariable=self.dest_var, values=self.cities, width=18
        )
        dest_combo.grid(row=0, column=4, sticky=tk.W, padx=4, pady=4)

        ttk.Label(controls, text="Travel Date:").grid(row=0, column=5, sticky=tk.W, padx=(12, 4), pady=4)
        ttk.Entry(controls, textvariable=self.date_var, width=13).grid(
            row=0, column=6, sticky=tk.W, padx=4, pady=4
        )

        quick_dates = ttk.Frame(controls)
        quick_dates.grid(row=0, column=7, columnspan=3, sticky=tk.W, padx=4, pady=4)
        for label, offset in (("+1d", 1), ("+15d", 15), ("+45d", 45), ("+90d (Air)", 90)):
            ttk.Button(
                quick_dates,
                text=label,
                command=lambda d=offset: self._set_days_ahead(d),
            ).pack(side=tk.LEFT, padx=2)

        # Row 1: Radii, Preference, Mode, Budget, Search button
        ttk.Label(controls, text="Origin Radius (km):").grid(row=1, column=0, sticky=tk.W, padx=4, pady=4)
        ttk.Spinbox(
            controls, from_=10, to=300, increment=10, textvariable=self.origin_radius_var, width=8
        ).grid(row=1, column=1, sticky=tk.W, padx=4, pady=4)

        ttk.Label(controls, text="Dest Radius (km):").grid(row=1, column=3, sticky=tk.W, padx=4, pady=4)
        ttk.Spinbox(
            controls, from_=10, to=300, increment=10, textvariable=self.dest_radius_var, width=8
        ).grid(row=1, column=4, sticky=tk.W, padx=4, pady=4)

        ttk.Label(controls, text="Priority:").grid(row=1, column=5, sticky=tk.W, padx=(12, 4), pady=4)
        ttk.Combobox(
            controls,
            textvariable=self.preference_var,
            values=["balanced", "cheapest", "fastest", "reliable"],
            state="readonly",
            width=11,
        ).grid(row=1, column=6, sticky=tk.W, padx=4, pady=4)

        ttk.Label(controls, text="Mode:").grid(row=1, column=7, sticky=tk.W, padx=(8, 4), pady=4)
        ttk.Combobox(
            controls,
            textvariable=self.mode_var,
            values=["all", "rail", "flight"],
            state="readonly",
            width=8,
        ).grid(row=1, column=8, sticky=tk.W, padx=4, pady=4)

        budget_frame = ttk.Frame(controls)
        budget_frame.grid(row=1, column=9, sticky=tk.E, padx=4, pady=4)
        ttk.Label(budget_frame, text="Max ₹:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(budget_frame, textvariable=self.budget_var, width=8).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(budget_frame, text="Find Best Routes", command=self.run_search).pack(side=tk.LEFT)

        # Summary Banner
        summary = ttk.LabelFrame(outer, text="Summary", padding=8)
        summary.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(summary, textvariable=self.banner_var, style="Banner.TLabel").pack(anchor=tk.W)
        ttk.Label(summary, textvariable=self.hubs_var, wraplength=1160).pack(anchor=tk.W, pady=(2, 0))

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

        self.tree.tag_configure("avl", foreground="#166534", background="#dcfce7")
        self.tree.tag_configure("warn", foreground="#92400e", background="#fef3c7")
        self.tree.tag_configure("danger", foreground="#991b1b", background="#fee2e2")
        self.tree.tag_configure("regret", foreground="#ffffff", background="#b91c1c")

        yscroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", self._on_row_select)

        # Detail Strip
        detail_box = ttk.LabelFrame(outer, text="Selected Route Breakdown", padding=8)
        detail_box.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(detail_box, textvariable=self.detail_var, wraplength=1160).pack(anchor=tk.W)

    def _swap_cities(self) -> None:
        orig, dest = self.origin_var.get(), self.dest_var.get()
        self.origin_var.set(dest)
        self.dest_var.set(orig)

    def _set_days_ahead(self, days: int) -> None:
        self.date_var.set((date.today() + timedelta(days=days)).isoformat())
        self.run_search()

    def _on_row_select(self, _event: tk.Event[tk.Misc]) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        route = self._routes_by_iid.get(selection[0])
        if route is not None:
            self.detail_var.set(format_route_breakdown(route))

    def run_search(self) -> None:
        """Validate inputs, run the optimizer, and populate the results table."""
        try:
            travel_date = date.fromisoformat(self.date_var.get().strip())
            origin_radius = float(self.origin_radius_var.get().strip())
            dest_radius = float(self.dest_radius_var.get().strip())
            raw_budget = self.budget_var.get().strip()
            max_budget = float(raw_budget) if raw_budget else None
        except ValueError as exc:
            messagebox.showerror("Invalid Input", f"Please check your date or numbers:\n{exc}")
            return

        mode_val = self.mode_var.get()
        mode_filter: TransportMode | None = None if mode_val == "all" else mode_val  # type: ignore[assignment]
        pref: PreferenceMode = self.preference_var.get()  # type: ignore[assignment]

        try:
            result = optimize_routes(
                origin_city=self.origin_var.get().strip(),
                destination_city=self.dest_var.get().strip(),
                travel_date=travel_date,
                origin_radius_km=origin_radius,
                dest_radius_km=dest_radius,
                preference=pref,
                mode_filter=mode_filter,
                max_budget_inr=max_budget,
            )
        except ValueError as exc:
            messagebox.showerror("Search Error", str(exc))
            return

        self._render_result(result, travel_date, origin_radius, dest_radius)

    def _render_result(
        self,
        result: OptimizationResult,
        travel_date: date,
        origin_radius: float,
        dest_radius: float,
    ) -> None:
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
