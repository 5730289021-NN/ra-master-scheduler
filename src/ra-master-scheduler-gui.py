"""
A window for the RA master scheduler: choose the settings on the left, click days
to mark them, and press "Make plan". The planning itself is done by
ra-master-scheduler.py, which must be in the same folder.
"""
import calendar
import csv
import datetime
import functools
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import webbrowser

try:
    import pygame
except ImportError:
    print("This window requires 'pygame-ce'.")
    print("Install it using: pip install pygame-ce")
    sys.exit(1)

if not getattr(pygame, "IS_CE", False):
    print("This window requires 'pygame-ce', but the older 'pygame' is installed.")
    print("Replace it using: pip uninstall pygame, then pip install pygame-ce")
    sys.exit(1)


def _load_planner():
    """Import ra-master-scheduler.py, whose name does not work with 'import'."""
    path = pathlib.Path(__file__).resolve().with_name("ra-master-scheduler.py")
    spec = importlib.util.spec_from_file_location("ra_master_scheduler", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


planner = _load_planner()

TITLE = "RA Master Scheduler"
RULE_SUMMARY = pathlib.Path(__file__).resolve().parent.parent / "aist-contract-rule-summary.pdf"
MAX_MONTHS = 24
SIDEBAR = 312
PAD = 20
CELL_H = 40
NOTE_H = 18
DONE = pygame.event.custom_type()  # sent by the planning thread when it finishes
CHOSEN = pygame.event.custom_type()  # sent when a file dialog closes
FONTS = ["segoeui", "arial", "liberationsans", "dejavusans"]

BACKGROUND = (243, 245, 247)
PANEL = (255, 255, 255)
LINE = (214, 220, 227)
TEXT = (31, 41, 51)
MUTED = (92, 104, 117)
NAVY = (31, 58, 95)
NAVY_HOVER = (44, 78, 124)
HOVER = (236, 240, 245)
WHITE = (255, 255, 255)
RED = (180, 40, 40)
LINK = (26, 95, 180)

DARK = (16, 24, 32)

# (fill, border, text) of a day. The fills are those of the Color Legend in
# documentation.svg, so change them there too.
DAY_COLORS = {
    "forced": ((0, 150, 136), (0, 150, 136), DARK),
    "working": ((76, 175, 80), (76, 175, 80), DARK),
    "outdated": ((214, 236, 215), (165, 213, 167), (38, 84, 41)),  # a lighter "working"
    "weekend": ((255, 205, 210), (255, 205, 210), (110, 20, 20)),
    "holiday": ((239, 154, 154), (239, 154, 154), (110, 20, 20)),
    "disabled": ((233, 30, 99), (233, 30, 99), WHITE),
    "free": (WHITE, LINE, TEXT),
}
LEGEND = [("forced", "Forced"), ("working", "Workday"), ("weekend", "Weekend"),
          ("holiday", "Holiday"), ("disabled", "Disabled"), ("free", "Free")]

# (fill, text) of the message bar
BANNER_COLORS = {
    "info": ((226, 233, 242), (38, 62, 94)),
    "ok": ((222, 240, 228), (24, 86, 50)),
    "warning": ((253, 240, 208), (110, 72, 0)),
    "error": ((252, 226, 226), (150, 28, 28)),
}


@functools.lru_cache(maxsize=64)
def _font(size, bold):
    return pygame.font.SysFont(FONTS, size, bold=bold)


@functools.lru_cache(maxsize=2048)
def _text_image(text, size, bold, color):
    return _font(size, bold).render(text, True, color)


@functools.lru_cache(maxsize=256)
def _rounded_image(width, height, radius, fill, border, thickness):
    """Draw a rounded rectangle large and shrink it, which gives smooth corners."""
    big = pygame.Surface((width * 3, height * 3), pygame.SRCALPHA)
    big.fill((*(border or fill), 0))
    pygame.draw.rect(big, border or fill, big.get_rect(), border_radius=radius * 3)
    if border:
        inner = big.get_rect().inflate(-6 * thickness, -6 * thickness)
        pygame.draw.rect(big, fill, inner, border_radius=max(0, radius - thickness) * 3)
    return pygame.transform.smoothscale(big, (width, height))


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


# ---- CSV files ----

CSV_COLUMNS = ["Date", "Weekday", "Type", "Hours", "Remark"]
BEFORE_START = "before start"  # type of the days whose hours were worked before the plan
# A spreadsheet may rewrite the dates when it saves the file
DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%d/%m/%y"]


def write_csv(path, settings, plan):
    """Save a plan and the settings it was made with."""
    forced, disabled = set(settings["forced"]), set(settings["disabled"])

    def holiday_names(year):
        return planner.get_holiday_names(year, settings["aist_rule"])

    rows = [(datetime.date.fromisoformat(d), BEFORE_START, float(hours)) for d, hours in settings["prior"].items()]
    for day, hours in sorted(plan.items()):
        if str(day) in forced:
            kind = "forced"
        elif day in holiday_names(day.year):
            kind = "holiday"
        elif day.weekday() >= 5:
            kind = "weekend"
        elif str(day) in disabled:
            kind = "disabled"
        else:
            kind = "working" if hours > 0 else "free"
        rows.append((day, kind, hours))
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(CSV_COLUMNS)
        for day, kind, hours in sorted(rows):
            writer.writerow([day, calendar.day_abbr[day.weekday()], kind, f"{hours:g}",
                             holiday_names(day.year).get(day, "")])
        writer.writerow([])
        writer.writerow(["Setting", "Value"])
        writer.writerow(["Workdays per month", settings["workdays"]])
        writer.writerow(["Overtime", "yes" if settings["overtime"] else "no"])
        writer.writerow(["Weekdays to favor",
                         " ".join(calendar.day_abbr[i] for i in settings["favored"]) or "none"])
        writer.writerow(["AIST contract rule", "yes" if settings["aist_rule"] else "no"])


def _read_dates(texts, weekdays):
    """Read all dates in the one format that fits every one of them and its weekday."""
    for date_format in DATE_FORMATS:
        try:
            days = [datetime.datetime.strptime(text, date_format).date() for text in texts]
        except ValueError:
            continue
        if all(name[:3].lower() in ("", calendar.day_abbr[d.weekday()].lower()) for d, name in zip(days, weekdays)):
            return days
    for text in texts:
        try:
            datetime.date.fromisoformat(text)
        except ValueError:
            raise ValueError(f"'{text}' is not a date like 2027-01-14") from None
    raise ValueError("the dates do not match their weekdays")


def read_csv(path):
    """
    Read a file made by write_csv, possibly changed in a spreadsheet. Returns the
    settings it has and the plan. Raises ValueError if it is not such a file.
    """
    with open(path, newline="", encoding="utf-8-sig") as file:
        rows = [[cell.strip() for cell in row] for row in csv.reader(file)]
    rows = [row for row in rows if any(row)]
    names = [name.lower() for name in rows[0]] if rows else []
    if "date" not in names or "hours" not in names:
        raise ValueError("the first row must have the columns Date and Hours")

    split = next((i for i, row in enumerate(rows) if row[0].lower() == "setting"), len(rows))
    records = [dict(zip(names, row + [""] * len(names))) for row in rows[1:split]]
    if not records:
        raise ValueError("it has no days")
    days = _read_dates([record["date"] for record in records], [record.get("weekday", "") for record in records])

    plan, prior, marks = {}, {}, {"disabled": [], "forced": []}
    for day, record in zip(days, records):
        kind = record.get("type", "").lower()
        try:
            hours = float(record["hours"] or 0)
        except ValueError:
            hours = -1
        if not 0 <= hours <= 24:
            raise ValueError(f"the hours of {day} are '{record['hours']}', not a number from 0 to 24")
        if day in plan or day in prior:
            raise ValueError(f"{day} is in it twice")
        if kind == BEFORE_START:
            prior[day] = hours
        else:
            plan[day] = hours
            if kind in marks:
                marks[kind].append(day)
    if not plan:
        raise ValueError("it has no days")

    first, last = min(plan), max(plan)
    planner._check_year_month(first.year, first.month)
    planner._check_year_month(last.year, last.month)
    months = (last.year - first.year) * 12 + last.month - first.month + 1
    if months > MAX_MONTHS:
        raise ValueError(f"it covers {months} months, more than {MAX_MONTHS}")
    # Rows of free days may have been removed
    all_days = planner.generate_date_list(first.year, first.month, last.year, last.month)
    settings = {
        "start": (first.year, first.month), "months": months,
        "disabled": set(marks["disabled"]), "forced": set(marks["forced"]),
        "prior_text": {d: f"{hours:g}" for d, hours in prior.items() if hours},
    }
    for name, value in ((row[0].lower(), (row + [""])[1]) for row in rows[split + 1:]):
        if name == "workdays per month":
            if not value.isdigit() or not 1 <= int(value) <= planner.MAX_WORKDAYS:
                raise ValueError(f"Workdays per month is '{value}', not a number from 1 to {planner.MAX_WORKDAYS}")
            settings["workdays"] = int(value)
        elif name == "overtime":
            settings["overtime"] = value.lower() in ("yes", "y", "true", "1")
        elif name == "weekdays to favor":
            settings["favored"] = planner.parse_favored_days(value)
        elif name == "aist contract rule":
            settings["aist_rule"] = value.lower() in ("yes", "y", "true", "1")
    return settings, {day: plan.get(day, 0.0) for day in all_days}


# pygame has no file dialogs. This runs in a Python of its own, so that its
# window system does not disturb the one of pygame.
TK_DIALOG = """
import sys, tkinter
from tkinter import filedialog
root = tkinter.Tk()
root.withdraw()
root.attributes("-topmost", True)
types = [("CSV files", "*.csv"), ("All files", "*")]
if sys.argv[1] == "save":
    path = filedialog.asksaveasfilename(initialfile=sys.argv[2], defaultextension=".csv", filetypes=types)
else:
    path = filedialog.askopenfilename(filetypes=types)
print(path or "")
"""


def ask_path(action, name):
    """Show the system's dialog to 'save' or 'load' a file. Returns "" if it was cancelled."""
    if sys.platform == "darwin":
        if action == "save":
            dialog = f'choose file name with prompt "Save the plan as" default name "{name}"'
        else:
            dialog = 'choose file with prompt "Choose a saved plan (CSV)"'
        command = ["osascript", "-e", "activate", "-e", f"POSIX path of ({dialog})"]
    else:
        command = [sys.executable, "-c", TK_DIALOG, action, name]
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    if done.returncode and "-128" not in done.stderr:  # -128: cancelled on macOS
        raise OSError((done.stderr.strip().splitlines() or ["unknown error"])[-1])
    path = done.stdout.strip("\r\n")
    if path and action == "save" and not path.lower().endswith(".csv"):
        path += ".csv"
        if pathlib.Path(path).exists():  # the dialog only asked about the name without .csv
            raise OSError(f"{pathlib.Path(path).name} already exists. Choose it by its full name to replace it.")
    return path


def open_file(path):
    """Show a file in the system's program for it. Raises OSError if that fails."""
    if not path.exists():
        raise OSError(f"{path.name} is missing from {path.parent}")
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        done = subprocess.run(["open", str(path)], capture_output=True, text=True)
        if done.returncode:
            raise OSError((done.stderr.strip().splitlines() or ["unknown error"])[-1])
    else:
        subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class App:
    def __init__(self, window, state_path=None):
        self.window = window
        self.state_path = state_path

        next_month = datetime.date.today().replace(day=1) + datetime.timedelta(days=32)
        self.start = (next_month.year, next_month.month)
        self.months = 2
        self.workdays = 10
        self.overtime = False
        self.favored = list(planner.DEFAULT_FAVORED_DAYS)  # most wanted first
        self.aist_rule = True  # whether December 29 to January 3 are holidays
        self.prior_text = {}   # {date: text typed for the hours worked that day}
        self.disabled = set()
        self.forced = set()
        # {"settings", "plan", "messages", "conflict"} of the last finished plan
        self.result = None

        self.tool = "disabled"  # what clicking a day marks it as
        self.history = []       # earlier {name: value} of the marks (and the plan if it was cleared), for undo
        self.flash = None       # (kind, text) shown until the next change
        self.focus = None       # date whose hours are being typed
        self.painting = None    # (tool, add) while dragging over days
        self.asking = None      # "plan" or "marks" while asking whether to clear them
        self.scroll = 0.0
        self.scrolling = False
        self.job = 0            # number of the latest planning job
        self.job_started = None
        self.job_settings = None
        self.choosing = False   # while a file dialog is open
        self.advanced = False   # whether the advanced settings are shown

        self.mouse = (-1, -1)
        self.hits = []          # (rect, action) of everything clickable, from the last draw
        self.day_hits = []      # (rect, date)
        self.notes = []         # (rect, lines to show while the mouse is there)
        self.view = pygame.Rect(0, 0, 0, 0)
        self.content_height = 0
        self.showing = None     # date to scroll to in the next draw
        self.running = True
        self.unsaved = False
        self.load()

    # ---- Settings ----

    def period(self):
        """Return the first and last planned date."""
        end = planner._add_months(*self.start, self.months - 1)
        return datetime.date(*self.start, 1), planner._last_day_of_month(*end)

    def prior_days(self):
        """Return the 6 days before the plan, whose hours count towards its first weeks."""
        first = datetime.date(*self.start, 1)
        return [first - datetime.timedelta(days=i) for i in range(6, 0, -1)]

    def settings(self):
        """Return everything that decides the plan. A plan is up to date while this is the same."""
        first, last = self.period()
        return {
            "start": list(self.start),
            "months": self.months,
            "workdays": self.workdays,
            "overtime": self.overtime,
            "favored": list(self.favored),
            "aist_rule": self.aist_rule,
            "prior": {str(d): self.prior_text[d] for d in self.prior_days() if self.prior_text.get(d)},
            "disabled": [str(d) for d in sorted(self.disabled) if first <= d <= last],
            "forced": [str(d) for d in sorted(self.forced) if first <= d <= last],
        }

    def holiday_names(self, year):
        """Return {date: name} of the holidays in a year, apart from weekends."""
        return planner.get_holiday_names(year, self.aist_rule)

    def prior_hours(self):
        """Return {date: hours} typed for the days before the plan, or raise ValueError."""
        line = ",".join(f"{d.day}={self.prior_text[d]}" for d in self.prior_days() if self.prior_text.get(d))
        return planner.parse_prior_hours(line, datetime.date(*self.start, 1))

    def prior_is_valid(self, day):
        try:
            planner.parse_prior_hours(f"{day.day}={self.prior_text.get(day) or 0}", datetime.date(*self.start, 1))
            return True
        except ValueError:
            return False

    def load(self):
        """Restore what was saved when the window was last used, if anything."""
        try:
            saved = json.loads(pathlib.Path(self.state_path).read_text(encoding="utf-8"))
            to_date = datetime.date.fromisoformat
            start = (int(saved["start"][0]), int(saved["start"][1]))
            planner._check_year_month(*start)
            months = min(max(int(saved["months"]), 1), MAX_MONTHS)
            if planner._add_months(*start, months - 1)[0] > planner.MAX_YEAR:
                raise ValueError
            values = {
                "start": start,
                "months": months,
                "workdays": min(max(int(saved["workdays"]), 1), planner.MAX_WORKDAYS),
                "overtime": bool(saved["overtime"]),
                "favored": [int(i) for i in saved["favored"] if int(i) in range(5)],
                "aist_rule": bool(saved.get("aist_rule", True)),
                "prior_text": {to_date(d): str(text) for d, text in saved["prior"].items()},
                "disabled": {to_date(d) for d in saved["disabled"]},
                "forced": {to_date(d) for d in saved["forced"]},
                "result": saved["result"] and {
                    "settings": {"aist_rule": True, **saved["result"]["settings"]},
                    "plan": {to_date(d): float(h) for d, h in saved["result"]["plan"].items()},
                    "messages": [str(m) for m in saved["result"]["messages"]],
                    "conflict": saved["result"]["conflict"] and {
                        "days": [str(d) for d in saved["result"]["conflict"]["days"]],
                        "months": [list(ym) for ym in saved["result"]["conflict"]["months"]],
                        "day": str(to_date(saved["result"]["conflict"]["day"])),
                        "prior": bool(saved["result"]["conflict"].get("prior")),
                    },
                },
            }
        except (TypeError, OSError, ValueError, KeyError, IndexError, AttributeError):
            return  # nothing saved yet, or not readable: keep the defaults
        for name, value in values.items():
            setattr(self, name, value)
        self.advanced = bool(saved.get("advanced"))
        # The plan may be from before the holidays were updated
        if self.plan() and not self.outdated():
            self.result["messages"] += [m for m in self.broken_rules(self.plan()) if m not in self.result["messages"]]

    def broken_rules(self, plan):
        """Return messages for the current settings that a plan does not follow."""
        try:
            messages = planner.check_plan(
                plan, self.workdays, self.disabled, self.forced, self.prior_hours(), self.aist_rule)
        except ValueError as e:
            messages = [f"{e}."]
        return [m.removeprefix("[!] ") for m in messages]

    def save(self):
        self.unsaved = False
        if self.state_path is None:
            return
        saved = self.settings()
        # Marks and hours outside the current period are kept too
        saved["prior"] = {str(d): text for d, text in self.prior_text.items() if text}
        saved["disabled"] = [str(d) for d in sorted(self.disabled)]
        saved["forced"] = [str(d) for d in sorted(self.forced)]
        saved["advanced"] = self.advanced
        saved["result"] = self.result and {
            **self.result, "plan": {str(d): h for d, h in self.result["plan"].items()}}
        try:
            pathlib.Path(self.state_path).write_text(json.dumps(saved, indent=1), encoding="utf-8")
        except OSError as e:
            self.flash = ("warning", f"Your settings could not be saved: {e}")

    # ---- Actions ----

    def changed(self):
        self.flash = None
        self.unsaved = True

    def move_start(self, step):
        start = planner._add_months(*self.start, step)
        end = planner._add_months(*start, self.months - 1)
        if start[0] >= planner.MIN_YEAR and end[0] <= planner.MAX_YEAR:
            self.start = start
            self.focus = None
            self.changed()

    def change_months(self, step):
        months = self.months + step
        if 1 <= months <= MAX_MONTHS and planner._add_months(*self.start, months - 1)[0] <= planner.MAX_YEAR:
            self.months = months
            self.changed()

    def set_workdays(self, workdays):
        if 1 <= workdays <= planner.MAX_WORKDAYS:
            self.workdays = workdays
            self.changed()

    def set_overtime(self, overtime):
        self.overtime = overtime
        self.changed()

    def toggle_favored(self, weekday):
        if weekday in self.favored:
            self.favored.remove(weekday)
        else:
            self.favored.append(weekday)
        self.changed()

    def toggle_advanced(self):
        self.advanced = not self.advanced
        self.unsaved = True

    def toggle_rule(self):
        self.aist_rule = not self.aist_rule
        self.changed()

    def show_summary(self):
        """Open the summary of the AIST rule that comes with this program."""
        try:
            open_file(RULE_SUMMARY)
        except OSError as e:
            self.flash = ("error", f"Could not open the summary: {e}.")

    def show_original(self):
        """Open the AIST rule on the website of AIST."""
        if not webbrowser.open(planner.AIST_RULE_URL):
            self.flash = ("error", f"Could not open a browser. The rule is at {planner.AIST_RULE_URL}")

    def set_tool(self, tool):
        self.tool = tool

    def remember(self, **more):
        self.history = self.history[-99:] + [{"disabled": set(self.disabled), "forced": set(self.forced), **more}]

    def undo(self):
        if self.history:
            for name, value in self.history.pop().items():
                setattr(self, name, value)
            self.changed()

    def off_kind(self, day):
        """Return "weekend" or "holiday" if a day is off unless it is forced, otherwise None."""
        if day.weekday() >= 5:
            return "weekend"
        return "holiday" if day in self.holiday_names(day.year) else None

    def mark(self, day, tool, add):
        """Mark a day with the tool, or remove that mark. A day has one mark at most."""
        chosen, other = (self.disabled, self.forced) if tool == "disabled" else (self.forced, self.disabled)
        if add:
            other.discard(day)
            if tool == "disabled" and self.off_kind(day):
                return  # already off
            chosen.add(day)
        else:
            chosen.discard(day)

    def press_day(self, day):
        marked = self.disabled if self.tool == "disabled" else self.forced
        if self.tool == "disabled" and self.off_kind(day) and day not in marked | self.forced:
            self.flash = ("info", "Weekends and holidays are already off. Choose Forced to work on one.")
            return
        self.remember()
        self.painting = (self.tool, day not in marked)
        self.mark(day, *self.painting)
        self.changed()

    def ask_to_clear(self):
        """Ask whether to clear the plan, or the marks once there is no plan."""
        if not self.plan() and not self.disabled | self.forced:
            self.flash = ("info", "There is nothing to clear.")
            return
        self.asking = "plan" if self.plan() else "marks"

    def question(self):
        """Return the (title, lines, button label) of the question before clearing."""
        marks = len(self.disabled | self.forced)
        if self.asking == "plan":
            workdays = sum(1 for hours in self.plan().values() if hours > 0)
            lines = [f"This removes the {plural(workdays, 'workday')} of the plan."]
            if marks:
                lines.append(f"Your {plural(marks, 'disabled or forced day')} will stay.")
            return "Clear the plan?", lines, "Clear plan"
        first, last = self.period()
        lines = ["This removes " + " and ".join(
            plural(len(days), f"{name} day") for name, days in
            (("disabled", self.disabled), ("forced", self.forced)) if days) + "."]
        hidden = sum(1 for d in self.disabled | self.forced if not first <= d <= last)
        if hidden:
            lines.append(f"{hidden} of them {'is' if hidden == 1 else 'are'} outside the months shown.")
        return "Clear all marks?", lines, "Clear marks"

    def clear(self):
        """Clear what was asked about. Without marks the calendar is empty, so that also drops the last result."""
        marks = len(self.disabled | self.forced)
        self.remember(result=self.result)
        self.result = None
        self.job += 1  # a plan that is still being made would fill the calendar again
        self.job_started = None
        self.changed()
        if self.asking == "plan":
            text = "Cleared the plan. Press Undo to get it back"
            text += f", or Clear again to remove your {plural(marks, 'mark')}." if marks else "."
        else:
            self.disabled, self.forced = set(), set()
            text = f"Cleared {plural(marks, 'mark')}. Press Undo to get {'it' if marks == 1 else 'them'} back."
        self.flash = ("info", text)
        self.asking = None

    def cancel_clear(self):
        self.asking = None

    def paste_days(self):
        """Mark the days of a copied list like '2026-8-4,10-5,6,13' with the chosen tool."""
        text = (pygame.scrap.get_text() if pygame.scrap.has_text() else "").strip()
        example = "Copy a list like 2027-1-14,28,2-25 first."
        if not text:
            self.flash = ("info", f"There is no text to paste. {example}")
            return
        notes = []
        try:
            days = planner.parse_short_date_input(",".join(text.split()), *self.period())
        except ValueError as e:
            reason = "it has text that is not a date" if "invalid literal" in str(e) else e
            self.flash = ("error", f"Could not read the copied list: {reason}. {example}")
            return
        days = planner._only_planned_days(self.tool, days, *self.period(), notes.append)
        if days:
            self.remember()
            for day in days:
                self.mark(day, self.tool, True)
        self.changed()
        marked = len(days & (self.disabled if self.tool == "disabled" else self.forced))
        text = [f"Marked {plural(marked, 'day')} as {self.tool}."]
        if marked < len(days):
            text.append(f"{plural(len(days) - marked, 'weekend or holiday date')} skipped, already off.")
        text += [n.removeprefix("[!] ") for n in notes]
        self.flash = ("warning" if notes else "ok", " ".join(text))

    def copy_plan(self):
        """Copy the workdays as rows that can be pasted into a spreadsheet."""
        if not self.plan():
            self.flash = ("info", "There is no plan to copy yet. Press Make plan first.")
            return
        worked = [(d, h) for d, h in sorted(self.plan().items()) if h > 0]
        rows = ["Date\tWeekday\tHours\tRemark"] + [
            f"{d}\t{calendar.day_abbr[d.weekday()]}\t{h:.2f}\t{self.holiday_names(d.year).get(d, '')}" for d, h in worked]
        pygame.scrap.put_text("\n".join(rows))
        self.flash = ("ok", f"Copied {plural(len(worked), 'workday')}. You can paste them into a spreadsheet.")

    def choose_file(self, action):
        """Open a file dialog to 'save' or 'load' a plan. finish_choosing does the rest."""
        if self.choosing:
            return
        if action == "save" and not self.plan():
            self.flash = ("info", "There is no plan to save yet. Press Make plan first.")
            return
        first, last = self.period()
        if action == "save":
            first, last = min(self.plan()), max(self.plan())
        name = f"ra-plan-{first:%Y-%m}" + (f"-to-{last:%Y-%m}" if f"{first:%Y-%m}" != f"{last:%Y-%m}" else "")
        self.choosing = True
        # The dialog must not block the window
        threading.Thread(target=self._choose_in_background, args=(action, name + ".csv", self.result),
                         daemon=True).start()

    @staticmethod
    def _choose_in_background(action, name, result):
        path, error = "", ""
        try:
            path = ask_path(action, name)
        except (OSError, UnicodeError) as e:
            error = str(e)
        try:
            pygame.event.post(pygame.event.Event(CHOSEN, action=action, path=path, error=error, result=result))
        except pygame.error:
            pass  # the window was closed in the meantime

    def finish_choosing(self, event):
        self.choosing = False
        if event.error:
            hint = " You can also drop a CSV file on this window to load it." if event.action == "load" else ""
            self.flash = ("error", f"Could not choose a file: {event.error}{hint}")
        elif event.path and event.action == "save":
            self.save_plan(event.path, event.result)
        elif event.path:
            self.load_plan(event.path)

    def save_plan(self, path, result):
        """Save the plan as it was made, with the settings it was made with."""
        try:
            write_csv(path, result["settings"], result["plan"])
        except OSError as e:
            self.flash = ("error", f"Could not save the plan: {e.strerror or e}.")
            return
        later = " Your changes since it was made are not in it." if result["settings"] != self.settings() else ""
        self.flash = ("warning" if later else "ok", f"Saved the plan as {pathlib.Path(path).name}.{later}")

    def load_plan(self, path):
        name = pathlib.Path(path).name
        try:
            settings, plan = read_csv(path)
        except (OSError, ValueError, csv.Error) as e:
            reason = "it is not a text file" if isinstance(e, UnicodeError) else getattr(e, "strerror", None) or e
            self.flash = ("error", f"Could not load {name}: {reason}.")
            return
        self.remember()
        self.asking = None
        self.job += 1  # ignore a plan that is still being made
        self.job_started = None
        self.focus = None
        self.scroll = 0.0
        for setting, value in settings.items():
            setattr(self, setting, value)
        # It may have been changed by hand, so check that it still follows the rules
        messages = self.broken_rules(plan)
        self.result = {"settings": self.settings(), "plan": plan, "conflict": None, "messages": messages}
        self.changed()
        if not messages:
            self.flash = ("ok", f"Loaded {name}. {self.summary()}.")

    def make_plan(self):
        self.focus = None
        self.flash = None
        try:
            prior_hours = self.prior_hours()
        except ValueError as e:
            self.advanced = True
            self.flash = ("error", f"Check the hours before the start: {e}.")
            return
        self.job += 1
        self.job_started = time.monotonic()
        self.job_settings = self.settings()
        first, last = self.period()
        arguments = dict(
            disabled_days={d for d in self.disabled if first <= d <= last},
            forced_days={d for d in self.forced if first <= d <= last},
            want_overtime=self.overtime, workdays=self.workdays,
            prior_hours=prior_hours, favored_days=list(self.favored), aist_rule=self.aist_rule)
        # Planning can take a minute, so it must not block the window
        threading.Thread(
            target=self._plan_in_background, daemon=True,
            args=(self.job, (first.year, first.month, last.year, last.month), arguments)).start()

    @staticmethod
    def _plan_in_background(job, months, arguments):
        messages = []
        conflict = None
        try:
            planner._check_prior_hours(arguments["prior_hours"], messages.append)
            plan = planner.plan_workdays_multiple_months(*months, **arguments, notify=messages.append)
            if not plan:
                conflict = planner.find_conflict(*months, **{
                    name: arguments[name]
                    for name in ("disabled_days", "forced_days", "workdays", "prior_hours", "aist_rule")})
        except Exception as e:  # show any failure in the window instead of losing it
            plan = {}
            messages.append(f"[!] The planner stopped with an error: {e}")
        if conflict:
            messages = [m for m in messages if "No feasible solution" not in m] + [conflict["message"]]
            conflict = {"days": [str(d) for d in conflict["disabled"] + conflict["forced"]],
                        "months": [list(ym) for ym in conflict["months"]], "day": str(conflict["day"]),
                        "prior": conflict["prior"]}
        messages = [m.removeprefix("[!] ") for m in messages if m.startswith("[!] ")]
        try:
            pygame.event.post(pygame.event.Event(DONE, job=job, plan=plan, messages=messages, conflict=conflict))
        except pygame.error:
            pass  # the window was closed in the meantime

    def cancel_plan(self):
        """Stop waiting for the plan. Its result is ignored when it arrives."""
        self.job += 1
        self.job_started = None
        self.flash = ("info", "Planning cancelled.")

    def finish_plan(self, event):
        if event.job == self.job:
            self.job_started = None
            self.result = {"settings": self.job_settings, "plan": event.plan, "messages": event.messages,
                           "conflict": event.conflict}
            self.unsaved = True
            if event.conflict:
                self.advanced = self.advanced or event.conflict["prior"]
                self.show_day(datetime.date.fromisoformat(event.conflict["day"]))

    def show_day(self, day):
        """Scroll to the month of a day."""
        self.showing = day

    # ---- What to show ----

    def plan(self):
        return self.result["plan"] if self.result else {}

    def outdated(self):
        return self.result is not None and self.result["settings"] != self.settings()

    def banner(self):
        """Return the (kind, text) of the message bar."""
        if self.job_started is not None:
            seconds = int(time.monotonic() - self.job_started)
            limit = " This can take about a minute." if self.job_settings["overtime"] else ""
            return "info", f"Planning... {seconds} s.{limit}"
        if self.flash:
            return self.flash
        if self.result is None:
            return "info", "Click the days you can't work or must work, then press Make plan."
        if self.outdated():
            if not self.plan():
                return "warning", "Something changed since the last try. Press Make plan to try again."
            return "warning", "Something changed since this plan was made. Press Make plan to update it."
        messages = " ".join(self.result["messages"])
        if not self.plan():
            return "error", f"No plan is possible. {messages}"
        return ("warning" if messages else "ok"), f"{self.summary()}. {messages}".strip()

    def summary(self):
        worked = [d for d, h in self.plan().items() if h > 0]
        text = f"{sum(self.plan().values()):g} hours on {plural(len(worked), 'workday')}"
        counts = [plural(sum(1 for d in worked if d.weekday() == i), calendar.day_name[i]) for i in self.favored]
        if counts:
            text += ", with " + (", ".join(counts[:-1]) + " and " if counts[1:] else "") + counts[-1]
        off = [d for d in worked if self.off_kind(d)]
        if off:
            kinds = "weekend day or holiday" if len(off) == 1 else "weekend days or holidays"
            text += f". Includes work on {len(off)} {kinds}: {planner._short_dates(off)}"
        return text

    def remarks(self, year, month):
        """Return a note for every workday and forced day of a month on a weekend or holiday."""
        days = {d for d, hours in self.plan().items() if hours > 0} | self.forced
        notes = []
        for d in sorted(d for d in days if (d.year, d.month) == (year, month) and self.off_kind(d)):
            names = [calendar.day_name[d.weekday()]] if d.weekday() >= 5 else []
            if d in self.holiday_names(d.year):
                names.append(self.holiday_names(d.year)[d])
            notes.append(f"{calendar.month_abbr[month]} {d.day}: {', '.join(names)}")
        return notes

    def clashes(self, day):
        """Return whether a mark is one of those that make the plan impossible."""
        conflict = self.result and self.result.get("conflict")
        return bool(conflict) and str(day) in conflict["days"] and day in self.disabled | self.forced

    def day_kind(self, day):
        if day in self.forced:
            return "forced"
        if self.off_kind(day):
            return self.off_kind(day)
        if day in self.disabled:
            return "disabled"
        if self.plan().get(day, 0) > 0:
            return "outdated" if self.outdated() else "working"
        return "free"

    # ---- Drawing. Positions are in window units, 'scale' turns them into pixels. ----

    def px(self, value):
        return round(value * self.scale)

    def box(self, x, y, w, h, fill, border=None, radius=6):
        size = (self.px(w), self.px(h))
        pos = (self.px(x), self.px(y))
        thickness = max(1, self.px(1))
        if size[0] <= 0 or size[1] <= 0:
            return
        if size[0] * size[1] > 60000:  # too large to be worth keeping as an image
            pygame.draw.rect(self.surface, fill, (pos, size), border_radius=self.px(radius))
            if border:
                pygame.draw.rect(self.surface, border, (pos, size), thickness, border_radius=self.px(radius))
        else:
            self.surface.blit(_rounded_image(*size, self.px(radius), fill, border, thickness), pos)

    def text(self, text, x, y, size=13, bold=False, color=TEXT, anchor="midleft"):
        image = _text_image(text, self.px(size), bold, color)
        rect = image.get_rect(**{anchor: (self.px(x), self.px(y))})
        self.surface.blit(image, rect)

    def text_width(self, text, size=13, bold=False):
        return _font(self.px(size), bold).size(text)[0] / self.scale

    def wrap(self, text, width, size=13):
        lines = [""]
        for word in text.split():
            longer = f"{lines[-1]} {word}".strip()
            if self.text_width(longer, size) <= width or not lines[-1]:
                lines[-1] = longer
            else:
                lines.append(word)
        return lines

    def button(self, x, y, w, h, label, action, selected=False, enabled=True, size=13, bold=False):
        rect = pygame.Rect(x, y, w, h)
        hover = enabled and rect.collidepoint(self.mouse)
        if selected:
            fill, border, color = (NAVY_HOVER if hover else NAVY), None, WHITE
        else:
            fill, border, color = (HOVER if hover else PANEL), LINE, (TEXT if enabled else (165, 173, 182))
        self.box(x, y, w, h, fill, border)
        self.text(label, x + w / 2, y + h / 2, size, bold or selected, color, "center")
        if enabled:
            self.hits.append((rect, action))

    def link(self, label, x, y, w, action):
        rect = pygame.Rect(x, y - 9, w, 18)
        color = NAVY if rect.collidepoint(self.mouse) else LINK
        self.text(label, x, y, 12, color=color)
        self.surface.fill(color, (self.px(x), self.px(y + 7), self.px(w), max(1, self.px(1))))
        self.hits.append((rect, action))

    def stepper(self, x, y, w, label, step, lower=True, higher=True, signs=("\u2212", "+")):
        self.button(x, y, 32, 32, signs[0], lambda: step(-1), size=17, enabled=lower)
        self.text(label, x + w / 2, y + 16, 14, True, anchor="center")
        self.button(x + w - 32, y, 32, 32, signs[1], lambda: step(1), size=17, enabled=higher)

    def draw(self):
        self.surface = self.window.get_surface()
        self.scale = self.surface.get_width() / self.window.size[0]
        self.hits = []
        self.day_hits = []
        self.notes = []
        self.surface.fill(BACKGROUND)
        mouse = self.mouse
        if self.asking:  # nothing behind the question reacts to the mouse
            self.mouse = (-1, -1)
        self.draw_calendar()
        self.draw_toolbar()
        self.draw_sidebar()
        self.mouse = mouse
        if self.asking:
            self.draw_question()
        else:
            self.draw_tooltip()
        self.window.flip()

    def draw_sidebar(self):
        width, height = self.window.size
        inner = SIDEBAR - 2 * PAD
        self.surface.fill(PANEL, (0, 0, self.px(SIDEBAR), self.px(height)))
        self.surface.fill(LINE, (self.px(SIDEBAR), 0, max(1, self.px(1)), self.px(height)))
        self.text(TITLE, PAD, 30, 20, True)

        def heading(label, y):
            self.text(label, PAD, y, 13, True)

        y = 60
        heading("Start month", y)
        first, last = self.period()
        self.stepper(PAD, y + 12, inner, f"{calendar.month_name[first.month]} {first.year}",
                     self.move_start, signs=("\u2039", "\u203a"))
        y += 62
        heading("Length", y)
        self.stepper(PAD, y + 12, inner, plural(self.months, "month"), self.change_months,
                     lower=self.months > 1, higher=self.months < MAX_MONTHS)
        y += 62
        heading("Workdays per month", y)
        self.stepper(PAD, y + 12, 112, str(self.workdays), lambda step: self.set_workdays(self.workdays + step),
                     lower=self.workdays > 1, higher=self.workdays < planner.MAX_WORKDAYS)
        self.button(PAD + 120, y + 12, 78, 32, "Master's", lambda: self.set_workdays(10), self.workdays == 10)
        self.button(PAD + 204, y + 12, 68, 32, "PhD", lambda: self.set_workdays(12), self.workdays == 12)
        y += 62
        heading("Total hours", y)
        half = (inner - 6) / 2
        self.button(PAD, y + 12, half, 32, "As few as possible", lambda: self.set_overtime(False), not self.overtime)
        self.button(PAD + half + 6, y + 12, half, 32, "Overtime", lambda: self.set_overtime(True), self.overtime)
        y += 62
        heading("Weekdays to favor", y)
        chip = (inner - 4 * 6) / 5
        for i in range(5):
            x = PAD + i * (chip + 6)
            self.button(x, y + 12, chip, 32, calendar.day_abbr[i],
                        functools.partial(self.toggle_favored, i), i in self.favored)
            if i in self.favored:
                self.box(x + chip - 12, y + 9, 16, 16, PANEL, NAVY, 8)
                self.text(str(self.favored.index(i) + 1), x + chip - 4, y + 17, 10, True, NAVY, "center")
        self.text("Picked as often as possible, number 1 first.", PAD, y + 56, 12, color=MUTED)
        y += 78
        self.draw_advanced(y, inner)

        self.button(PAD, height - 100, half, 32, "Load CSV", lambda: self.choose_file("load"),
                    enabled=not self.choosing)
        self.button(PAD + half + 6, height - 100, half, 32, "Save CSV", lambda: self.choose_file("save"),
                    enabled=not self.choosing)
        busy = self.job_started is not None
        self.button(PAD, height - 60, inner, 42, "Cancel" if busy else "Make plan",
                    self.cancel_plan if busy else self.make_plan, selected=not busy, size=15, bold=True)

    def draw_advanced(self, y, inner):
        """Draw the settings that are rarely needed, under a heading that opens and closes them."""
        rect = pygame.Rect(PAD - 6, y - 14, inner + 12, 28)
        if rect.collidepoint(self.mouse):
            self.box(*rect, HOVER)
        self.hits.append((rect, self.toggle_advanced))
        x = PAD + 4
        corners = [(x - 4, y - 2), (x + 4, y - 2), (x, y + 3)] if self.advanced else \
            [(x - 2, y - 4), (x - 2, y + 4), (x + 3, y)]
        pygame.draw.polygon(self.surface, TEXT, [(self.px(a), self.px(b)) for a, b in corners])
        self.text("Advanced", PAD + 14, y, 13, True)
        typed = [d for d in self.prior_days() if self.prior_text.get(d)]
        if not self.advanced:  # these change the plan, so do not hide that they are there
            notes = ["hours set"] * bool(typed) + ["AIST rule off"] * (not self.aist_rule)
            self.text(", ".join(notes), PAD + inner, y, 12, color=MUTED, anchor="midright")
            return

        row = y + 26
        self.box(PAD, row - 8, 16, 16, NAVY if self.aist_rule else PANEL, NAVY if self.aist_rule else MUTED, 4)
        if self.aist_rule:
            tick = [(self.px(PAD + a), self.px(row + b)) for a, b in ((4, 0), (7, 3), (12, -3))]
            pygame.draw.lines(self.surface, WHITE, False, tick, max(2, self.px(2)))
        self.text("Include AIST contract rule", PAD + 24, row)
        rect = pygame.Rect(PAD, row - 10, 24 + self.text_width("Include AIST contract rule"), 20)
        self.hits.append((rect, self.toggle_rule))
        self.notes.append((rect, ["AIST contract rule", "December 29 to January 3 are holidays."]))
        x = PAD + 24
        for word, action, note in (
            ("Check ", None, None),
            ("original", self.show_original, ["Original", "Opens the rule on AIST's website, in Japanese."]),
            (" or ", None, None),
            ("summary", self.show_summary, ["Summary", "Opens a one-page PDF in English.",
                                            "Always check the website for the current rule."]),
        ):
            w = self.text_width(word, 12)
            if action:
                self.link(word, x, row + 19, w, action)
                self.notes.append((self.hits[-1][0], note))
            else:
                self.text(word, x, row + 19, 12, color=MUTED)
            x += w

        self.text("Hours worked in the 6 days before the start", PAD, y + 69, 12, color=MUTED)
        conflict = self.result and self.result.get("conflict")
        clashes = bool(conflict) and conflict["prior"] and not self.outdated()
        cell = (inner - 2 * 8) / 3
        for i, day in enumerate(self.prior_days()):
            x, row = PAD + (i % 3) * (cell + 8), y + 87 + (i // 3) * 46
            rect = pygame.Rect(x, row + 8, cell, 28)
            text, active = self.prior_text.get(day, ""), self.focus == day
            self.text(f"{calendar.day_abbr[day.weekday()]} {calendar.month_abbr[day.month]} {day.day}",
                      x, row, 11, color=MUTED)
            wrong = not self.prior_is_valid(day) or clashes and day in typed
            self.box(*rect, PANEL, RED if wrong else NAVY if active else LINE)
            cursor = "|" if active and time.monotonic() % 1 < 0.5 else ""
            self.text((text or ("" if active else "0")) + cursor, x + 9, row + 22, 13,
                      color=TEXT if text or active else MUTED)
            self.hits.append((rect, functools.partial(setattr, self, "focus", day)))

    def draw_toolbar(self):
        width, height = self.window.size
        x, right = SIDEBAR + PAD, width - PAD
        self.surface.fill(BACKGROUND, (self.px(SIDEBAR), 0, self.px(width - SIDEBAR), self.px(self.view.top)))
        self.surface.fill(BACKGROUND, (self.px(SIDEBAR), self.px(self.view.bottom),
                                       self.px(width - SIDEBAR), self.px(height - self.view.bottom)))
        self.text("Mark days as", x, 32, 13, True)
        x += self.text_width("Mark days as", 13, True) + 10
        for tool, label, w in (("disabled", "Disabled (can't work)", 152), ("forced", "Forced (must work)", 138)):
            self.button(x, 16, w, 32, label, functools.partial(self.set_tool, tool), self.tool == tool)
            x += w + 6
        for label, w, action, enabled in (("Copy plan", 78, self.copy_plan, True),
                                          ("Clear", 52, self.ask_to_clear, True),
                                          ("Undo", 52, self.undo, bool(self.history)),
                                          ("Paste list", 74, self.paste_days, True)):
            right -= w
            self.button(right, 16, w, 32, label, action, enabled=enabled)
            right -= 6

        kind, lines = self.banner_lines
        fill, color = BANNER_COLORS[kind]
        self.box(SIDEBAR + PAD, 60, width - SIDEBAR - 2 * PAD, 18 * len(lines) + 14, fill)
        for i, line in enumerate(lines):
            self.text(line, SIDEBAR + PAD + 12, 76 + 18 * i, 13, color=color)

        x = SIDEBAR + PAD
        for kind, label in LEGEND:
            fill, border, _ = DAY_COLORS[kind]
            self.box(x, height - 25, 14, 14, fill, LINE if kind == "weekend" else border, 4)
            self.text(label, x + 20, height - 18, 12, color=MUTED)
            x += 20 + self.text_width(label, 12) + 18

    def draw_calendar(self):
        width, height = self.window.size
        area = width - SIDEBAR - 2 * PAD
        kind, message = self.banner()
        lines = self.wrap(message, area - 24)
        if len(lines) > 5:
            lines = lines[:4] + [lines[4] + " ..."]
        self.banner_lines = (kind, lines)
        top = 60 + 18 * len(lines) + 14 + 12
        self.view = pygame.Rect(SIDEBAR + 1, top, width - SIDEBAR - 1, height - 36 - top)

        columns = min(max(1, int((area + 16) // (310 + 16))), max(self.months, 2))
        card_w = min((area - 16 * (columns - 1)) / columns, 460)
        months = [planner._add_months(*self.start, i) for i in range(self.months)]
        # A month is as high as six weeks, or more if its notes need it
        heights = [70 + max(6 * CELL_H, self.weeks(*month) * CELL_H + 6 + NOTE_H * len(self.remarks(*month)))
                   for month in months]
        rows = [max(heights[i:i + columns]) for i in range(0, len(months), columns)]
        tops = [sum(rows[:i]) + 16 * i for i in range(len(rows))]
        self.content_height = tops[-1] + rows[-1]
        if self.showing:
            index = (self.showing.year - self.start[0]) * 12 + self.showing.month - self.start[1]
            self.scroll = tops[min(max(index, 0) // columns, len(tops) - 1)]
            self.showing = None
        self.scroll = min(max(self.scroll, 0), max(0, self.content_height - self.view.height))

        self.surface.set_clip([self.px(v) for v in self.view])
        for i, month in enumerate(months):
            x = SIDEBAR + PAD + (i % columns) * (card_w + 16)
            y = top + tops[i // columns] - self.scroll
            if y < self.view.bottom and y + rows[i // columns] > self.view.top:
                self.draw_month(*month, x, y, card_w, rows[i // columns])
        self.surface.set_clip(None)

        if self.content_height > self.view.height:
            bar = self.scrollbar()
            self.box(*bar, (150, 160, 172) if self.scrolling or bar.collidepoint(self.mouse) else (194, 201, 209),
                     radius=4)

    def scrollbar(self):
        length = max(40, self.view.height * self.view.height / self.content_height)
        position = self.scroll / (self.content_height - self.view.height)
        return pygame.Rect(self.view.right - 12, self.view.top + position * (self.view.height - length), 8, length)

    @staticmethod
    def weeks(year, month):
        """Return how many rows of days a month has."""
        return len(calendar.Calendar(firstweekday=6).monthdayscalendar(year, month))

    def draw_month(self, year, month, x, y, w, h):
        conflict = self.result and self.result.get("conflict")
        clashes = bool(conflict) and [year, month] in conflict["months"] and not self.outdated()
        self.box(x, y, w, h, PANEL, RED if clashes else LINE, 8)
        self.text(f"{calendar.month_name[month]} {year}", x + 14, y + 22, 15, True)
        if clashes:
            self.text(f"no room for {plural(self.workdays, 'workday')}", x + w - 14, y + 22, 12,
                      color=RED, anchor="midright")
        plan = self.plan()
        worked = [hours for d, hours in plan.items() if (d.year, d.month) == (year, month) and hours > 0]
        if worked:
            self.text(f"{plural(len(worked), 'day')}, {sum(worked):g} h", x + w - 14, y + 22, 12,
                      color=MUTED, anchor="midright")
        for i, note in enumerate(self.remarks(year, month)):
            self.text(note, x + 14, y + 74 + self.weeks(year, month) * CELL_H + NOTE_H * i, 12,
                      color=DAY_COLORS["holiday"][2])
        cell = (w - 20) / 7
        for i, name in enumerate(("Su", "Mo", "Tu", "We", "Th", "Fr", "Sa")):
            self.text(name, x + 10 + cell * (i + 0.5), y + 48, 11, color=MUTED, anchor="center")
        outdated = self.outdated()
        for i, day in enumerate(calendar.Calendar(firstweekday=6).itermonthdates(year, month)):
            if day.month != month:
                continue
            rect = pygame.Rect(round(x + 10 + cell * (i % 7)) + 1, round(y + 60 + CELL_H * (i // 7)) + 1,
                               round(cell) - 2, CELL_H - 2)
            self.draw_day(day, rect, plan.get(day, 0), outdated)
            visible = rect.clip(self.view)
            if visible.height > 0:
                self.day_hits.append((visible, day))

    def draw_day(self, day, rect, hours, outdated):
        kind = self.day_kind(day)
        fill, border, color = DAY_COLORS[kind]
        if rect.collidepoint(self.mouse) and self.view.collidepoint(self.mouse):
            border = NAVY
        self.box(*rect, fill, border, 5)
        if self.clashes(day):
            self.box(*rect, DARK, radius=5)
            self.box(*rect.inflate(-5, -5), WHITE, radius=3)
            self.box(*rect.inflate(-8, -8), fill, radius=2)
        note = {"disabled": "off", "forced": "must"}.get(kind, "")
        if hours > 0 and kind != "disabled" and not (outdated and kind == "forced"):
            note = f"{hours:g}"
        self.text(str(day.day), rect.centerx, rect.centery - (7 if note else 0), 13, True, color, "center")
        off = self.off_kind(day)
        if off and kind != off:  # forced on a weekend or holiday
            self.box(rect.right - 13, rect.top + 4, 9, 9, DAY_COLORS[off][0], RED, 5)
        if note:
            self.text(note, rect.centerx, rect.centery + 9, 11, False, color, "center")

    def day_at(self, pos):
        return next((day for rect, day in self.day_hits if rect.collidepoint(pos)), None)

    def draw_question(self):
        """Draw the question before clearing. Only its buttons can be clicked."""
        shade = pygame.Surface(self.surface.get_size(), pygame.SRCALPHA)
        shade.fill((20, 28, 38, 110))
        self.surface.blit(shade, (0, 0))
        self.hits = []
        title, lines, label = self.question()
        w, h = 390, 132 + 20 * len(lines)
        x, y = (self.window.size[0] - w) / 2, (self.window.size[1] - h) / 2
        self.box(x, y, w, h, PANEL, LINE, 10)
        self.text(title, x + 24, y + 30, 16, True)
        for i, line in enumerate(lines):
            self.text(line, x + 24, y + 58 + 20 * i, 13)
        y += 58 + 20 * len(lines)
        self.text("The Undo button brings this back, until you close the window.", x + 24, y, 12, color=MUTED)
        self.button(x + w - 24 - 104, y + 22, 104, 34, label, self.clear, selected=True)
        self.button(x + w - 24 - 104 - 8 - 84, y + 22, 84, 34, "Cancel", self.cancel_clear)

    def draw_tooltip(self):
        if self.painting or self.scrolling:
            return
        for rect, lines in self.notes:
            if rect.collidepoint(self.mouse):
                self.draw_note(lines)
                return
        day = self.day_at(self.mouse)
        if day is None:
            return
        plan = self.plan()
        lines = [f"{calendar.day_name[day.weekday()]}, {calendar.month_name[day.month]} {day.day}"]
        working = day in self.forced or plan.get(day, 0) > 0
        if working and day.weekday() >= 5:
            lines.append("Work on a weekend")
        if day in self.holiday_names(day.year):
            lines.append(("Work on a holiday: " if working else "") + self.holiday_names(day.year)[day])
        if day in self.forced or day in self.disabled:
            lines.append("Forced: must work" if day in self.forced else "Disabled: can't work")
        if self.clashes(day):
            lines.append("Part of the clash that makes a plan impossible")
        if plan and not self.outdated():
            week = sum(plan.get(day + datetime.timedelta(days=i), 0) for i in range(7))
            lines.append(f"{plan.get(day, 0):g} h, and {week:g} h in the 7 days from here")
        self.draw_note(lines)

    def draw_note(self, lines):
        """Draw a note at the mouse. The first line is its title."""
        w = max(self.text_width(line, 12, i == 0) for i, line in enumerate(lines)) + 20
        h = 17 * len(lines) + 12
        x = min(self.mouse[0] + 14, self.window.size[0] - w - 6)
        y = self.mouse[1] + 18
        if y + h > self.window.size[1] - 6:
            y = self.mouse[1] - h - 8
        self.box(x, y, w, h, (31, 41, 51), radius=6)
        for i, line in enumerate(lines):
            self.text(line, x + 10, y + 15 + 17 * i, 12, i == 0, WHITE)

    # ---- Input ----

    def handle(self, event):
        if event.type in (pygame.QUIT, pygame.WINDOWCLOSE):
            self.running = False
        elif event.type == DONE:
            self.finish_plan(event)
        elif event.type == CHOSEN:
            self.finish_choosing(event)
        elif event.type == pygame.DROPFILE:
            self.load_plan(event.file)
        elif event.type == pygame.MOUSEMOTION:
            self.mouse = event.pos
            if self.painting:
                day = self.day_at(event.pos)
                if day:
                    self.mark(day, *self.painting)
                    self.changed()
            elif self.scrolling:
                self.scroll_to(event.pos[1])
        elif event.type == pygame.WINDOWLEAVE:
            self.mouse = (-1, -1)
        elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
            self.mouse = event.pos
            self.press(event.pos)
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            self.painting = None
            self.scrolling = False
        elif event.type == pygame.MOUSEWHEEL and not self.asking:
            self.scroll -= event.precise_y * 40
        elif event.type == pygame.KEYDOWN:
            self.press_key(event)

    def scroll_to(self, y):
        bar = self.scrollbar()
        position = (y - self.view.top - bar.height / 2) / max(1, self.view.height - bar.height)
        self.scroll = position * (self.content_height - self.view.height)

    def press(self, pos):
        self.focus = None
        for rect, action in reversed(self.hits):
            if rect.collidepoint(pos):
                action()
                return
        if self.asking:
            return
        if self.view.collidepoint(pos) and pos[0] >= self.view.right - 14 \
                and self.content_height > self.view.height:
            self.scrolling = True
            self.scroll_to(pos[1])
            return
        day = self.day_at(pos)
        if day:
            self.press_day(day)

    def press_key(self, event):
        if self.asking:
            if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.clear()
            elif event.key == pygame.K_ESCAPE:
                self.cancel_clear()
            return
        if event.mod & (pygame.KMOD_META | pygame.KMOD_CTRL):
            action = {
                pygame.K_z: self.undo, pygame.K_v: self.paste_days, pygame.K_c: self.copy_plan,
                pygame.K_s: functools.partial(self.choose_file, "save"),
                pygame.K_o: functools.partial(self.choose_file, "load"),
            }.get(event.key)
            if action and not self.focus:
                action()
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.job_started is None:
            self.make_plan()
        elif event.key == pygame.K_ESCAPE:
            self.focus = None
        elif event.key in (pygame.K_PAGEDOWN, pygame.K_PAGEUP):
            self.scroll += self.view.height * (0.8 if event.key == pygame.K_PAGEDOWN else -0.8)
        elif self.focus:
            typed = self.prior_text.get(self.focus, "")
            if event.key == pygame.K_TAB:
                days = self.prior_days()
                step = -1 if event.mod & pygame.KMOD_SHIFT else 1
                self.focus = days[(days.index(self.focus) + step) % len(days)]
            elif event.key == pygame.K_BACKSPACE:
                self.prior_text[self.focus] = typed[:-1]
                self.changed()
            elif event.unicode and event.unicode in "0123456789." and len(typed) < 6:
                self.prior_text[self.focus] = typed + event.unicode
                self.changed()

    def run(self):
        self.draw()
        while self.running:
            waiting = self.job_started is not None or self.focus is not None
            event = pygame.event.wait(200 if waiting else 1000)
            if event.type == pygame.NOEVENT:
                if self.unsaved:
                    self.save()
            else:
                for e in [event] + pygame.event.get():
                    self.handle(e)
            self.draw()
            over = any(rect.collidepoint(self.mouse) for rect, _ in self.hits) or self.day_at(self.mouse)
            pygame.mouse.set_cursor(pygame.SYSTEM_CURSOR_HAND if over else pygame.SYSTEM_CURSOR_ARROW)
        self.save()


def main():
    pygame.init()
    screen_w, screen_h = pygame.display.get_desktop_sizes()[0]
    window = pygame.Window(TITLE, (min(1180, screen_w - 40), min(800, screen_h - 120)),
                           resizable=True, allow_high_dpi=True)
    window.minimum_size = (1040, 664)
    folder = pygame.system.get_pref_path("ra-master-scheduler", "gui")
    App(window, pathlib.Path(folder) / "settings.json").run()
    pygame.quit()


if __name__ == "__main__":
    main()
