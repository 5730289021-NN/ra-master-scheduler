import calendar
import datetime
import functools
import sys
import time

# Handle holidays package
try:
    import holidays
except ImportError:
    print("This script requires 'holidays' for handling public holidays.")
    print("Install it using: pip install holidays")
    sys.exit(1)

# Handle PuLP package
try:
    import pulp
except ImportError:
    print("This script requires 'pulp' (PuLP) for optimization.")
    print("Install it using: pip install pulp")
    sys.exit(1)

MIN_DAILY_HOURS = 7.75
MAX_DAILY_HOURS = 14
MAX_WEEKLY_HOURS = 28  # in any rolling 7-day window
MAX_WORKDAYS = 15      # most workdays that fit in any month within that limit
SOLVE_SECONDS = 30     # time limit for each of the two solver steps
DEFAULT_FAVORED_DAYS = (0,)  # Monday

# Years for which the 'holidays' package knows the Japanese holidays
MIN_YEAR = 1949
MAX_YEAR = 2099

def _last_day_of_month(year, month):
    """Return a date object representing the last day of the given year and month."""
    if month == 12:
        return datetime.date(year, 12, 31)
    return datetime.date(year, month + 1, 1) - datetime.timedelta(days=1)

# AIST work rules for contract staff (in Japanese). The holidays of Article 17 are on page 8.
AIST_RULE_URL = (
    "https://www.aist.go.jp/Portals/0/resource_images/aist_j/outline/comp-legal/pdf/syugyo-k.pdf#page=8"
)

@functools.lru_cache(maxsize=None)
def get_holiday_names(year, aist_rule=True):
    """
    Return {date: name} of the AIST holidays in a year, apart from weekends.

    These are the national holidays and December 29 to January 3, from Article 17
    of the work rules for contract staff, which include research assistants (see
    AIST_RULE_URL, as amended on September 29, 2026). It also allows other days set by the president. Those are not known here, so
    they have to be entered as disabled days.

    With aist_rule=False, only the national holidays are returned.
    """
    names = dict(holidays.Japan(years=[year], language="en_US").items())
    if not aist_rule:
        return names
    for month, day in ((1, 1), (1, 2), (1, 3), (12, 29), (12, 30), (12, 31)):
        d = datetime.date(year, month, day)
        if d.weekday() < 5:
            names.setdefault(d, "AIST New Year holiday")
    return names

def get_holidays_in_range(start_year, start_month, end_year, end_month, aist_rule=True):
    """
    Return the set of dates of get_holiday_names within the specified month range.
    """
    first = datetime.date(start_year, start_month, 1)
    last = _last_day_of_month(end_year, end_month)
    return {d for y in range(start_year, end_year + 1) for d in get_holiday_names(y, aist_rule) if first <= d <= last}

def generate_date_list(start_year, start_month, end_year, end_month):
    """
    Generate all dates from the start of (start_year, start_month)
    through the end of (end_year, end_month).
    """
    start_date = datetime.date(start_year, start_month, 1)
    end_date = _last_day_of_month(end_year, end_month)
    all_dates = []
    current = start_date
    while current <= end_date:
        all_dates.append(current)
        current += datetime.timedelta(days=1)

    return all_dates

def _add_months(year, month, count):
    """Return the (year, month) that is `count` months after the given one."""
    index = year * 12 + (month - 1) + count
    return index // 12, index % 12 + 1

def _only_planned_days(label, days, start, end, notify=print):
    """Return the days within start..end, and warn about any others."""
    outside = sorted(d for d in days if not start <= d <= end)
    if outside:
        notify(f"[!] Ignoring {label} days outside the planned months: "
               + ", ".join(str(d) for d in outside))
    return set(days) - set(outside)

def _days_that_fit(days):
    """
    Return as many of the given days as can all be workdays without going over
    28 hours in 7 days. Taking each day as early as possible fits the most.
    """
    max_days_per_window = int(MAX_WEEKLY_HOURS // MIN_DAILY_HOURS)
    fitting = []
    for d in sorted(days):
        if len(fitting) < max_days_per_window or (d - fitting[-max_days_per_window]).days >= 7:
            fitting.append(d)
    return fitting

def _find_problems(allowed_days, forced_days, workdays):
    """
    Return messages for rules that clearly cannot be met, before solving.
    'allowed_days' is {(year, month): days that may be worked}.
    """
    problems = []
    for (y, m), days in sorted(allowed_days.items()):
        most = len(_days_that_fit(days))
        forced = sum(1 for d in forced_days if (d.year, d.month) == (y, m))
        if workdays > most:
            problems.append(f"[!] {y}-{m:02d} has room for at most {most} workdays, not {workdays}.")
        if forced > workdays:
            problems.append(f"[!] {y}-{m:02d} has {forced} forced days, but only {workdays} workdays.")
    crowded = sorted(set(forced_days) - set(_days_that_fit(forced_days)))
    if crowded:
        problems.append(f"[!] Too many forced days in the 7 days up to {crowded[0]}: "
                        f"at most {int(MAX_WEEKLY_HOURS // MIN_DAILY_HOURS)} fit in {MAX_WEEKLY_HOURS} hours.")
    return problems

def plan_workdays_multiple_months(
    start_year, start_month, end_year, end_month,
    disabled_days=None, forced_days=None, want_overtime=False, workdays=10,
    prior_hours=None, favored_days=DEFAULT_FAVORED_DAYS, notify=print, aist_rule=True
):
    """
    Solves the scheduling problem across multiple consecutive months:

    - Exactly `workdays` workdays per calendar month, in each month from start to
      end (10 for Master's students, 12 for PhD students).
    - A 'workday' has between 7.75 and 14 hours.
    - No more than 28 hours in any rolling 7-day window (across month boundaries).
    - If want_overtime=True, maximize total hours; otherwise, minimize.
    - 'forced_days': set of specific dates that MUST be workdays, even on a
      weekend or holiday. A day cannot be both forced and disabled.
    - 'prior_hours': {date: hours} already worked in the 6 days before the first
      month, so the 28-hour limit also holds across the start of the plan.
    - 'favored_days': weekdays (Monday=0) to pick as often as possible, most
      wanted first. They only decide between plans with the same total hours.
    - Forced/disabled days outside the planned months are ignored with a warning.
    - 'notify' is called with each message for the user.
    - 'aist_rule': whether December 29 to January 3 are holidays, see get_holiday_names.

    Returns a dict {date: assigned_hours, ...} for each date in the range,
    or an empty dict if no feasible solution is found.
    """
    if disabled_days is None:
        disabled_days = set()
    else:
        disabled_days = set(disabled_days)

    if forced_days is None:
        forced_days = set()
    else:
        forced_days = set(forced_days)

    # Generate the overall date range
    date_list = generate_date_list(start_year, start_month, end_year, end_month)
    holiday_set = get_holidays_in_range(start_year, start_month, end_year, end_month, aist_rule)

    disabled_days = _only_planned_days("disabled", disabled_days, date_list[0], date_list[-1], notify)
    forced_days = _only_planned_days("forced", forced_days, date_list[0], date_list[-1], notify)

    conflicts = sorted(forced_days & disabled_days)
    if conflicts:
        notify("[!] These days are both forced and disabled: "
               + ", ".join(str(d) for d in conflicts))
        return {}

    # Forcing a day overrides weekends and holidays
    all_ym = sorted({(d.year, d.month) for d in date_list})
    allowed_days = {ym: [] for ym in all_ym}
    for d in date_list:
        if d in forced_days or not (
            d.weekday() >= 5 or  # Sat=5, Sun=6
            d in holiday_set or
            d in disabled_days
        ):
            allowed_days[(d.year, d.month)].append(d)

    problems = _find_problems(allowed_days, forced_days, workdays)
    if problems:
        for problem in problems:
            notify(problem)
        return {}

    # Prepare the LP problem
    problem_sense = pulp.LpMaximize if want_overtime else pulp.LpMinimize
    prob = pulp.LpProblem("MultiMonthWorkdayPlanner", problem_sense)

    # Decision variables:
    # - yes_no[d] in {0,1} indicates if day d is a chosen workday
    # - hours[d] >= 0 indicates how many hours we work on day d
    yes_no = {}
    hours = {}

    for d in date_list:
        var_name = d.isoformat()
        yes_no[d] = pulp.LpVariable(f"yes_no_{var_name}", cat=pulp.LpBinary)
        if d not in allowed_days[(d.year, d.month)]:
            prob += (yes_no[d] == 0, f"ForceZero_{d}")

        hours[d] = pulp.LpVariable(
            f"hours_{var_name}",
            lowBound=0,
            upBound=MAX_DAILY_HOURS
        )

    # Constraint 1: Exactly `workdays` workdays per month
    for (y, m) in all_ym:
        dates_in_month = [d for d in date_list if (d.year, d.month) == (y, m)]
        prob += (
            pulp.lpSum([yes_no[d] for d in dates_in_month]) == workdays,
            f"Exactly{workdays}days_{y}_{m}"
        )

    # Constraint 2: If yes_no[d] = 1, then 7.75 <= hours[d] <= 14.
    # If yes_no[d] = 0, then hours[d] = 0.
    for d in date_list:
        prob += (hours[d] >= MIN_DAILY_HOURS * yes_no[d], f"MinHours_ifWorked_{d}")
        prob += (hours[d] <= MAX_DAILY_HOURS * yes_no[d], f"MaxHours_ifWorked_{d}")

    # Constraint 2b: forced_days must be chosen (yes_no=1).
    for fd in forced_days:
        prob += (yes_no[fd] == 1, f"ForcedDay_{fd}")

    # Constraint 3: No more than 28 hours in any rolling 7-day window.
    # The first windows start before the plan, to count hours already worked.
    prior_hours = prior_hours or {}
    max_days_per_window = int(MAX_WEEKLY_HOURS // MIN_DAILY_HOURS)
    for offset in range(-6, len(date_list)):
        d = date_list[0] + datetime.timedelta(days=offset)
        window = [d + datetime.timedelta(days=i) for i in range(7)]
        window_days = [x for x in window if x in hours]
        already_worked = sum(prior_hours.get(x, 0) for x in window if x < date_list[0])
        prob += (
            pulp.lpSum([hours[x] for x in window_days]) <= max(0, MAX_WEEKLY_HOURS - already_worked),
            f"Max28h_7days_start_{d}"
        )
        # Follows from the limit above, but stating it makes solving much faster
        prob += (
            pulp.lpSum([yes_no[x] for x in window_days]) <= max_days_per_window,
            f"MaxDays_7days_start_{d}"
        )

    total_hours = pulp.lpSum([hours[d] for d in date_list])

    def solve(objective, seconds=SOLVE_SECONDS, warm_start=False):
        """Return ({date: hours} or None if no plan was found, whether it is proven best)."""
        prob.setObjective(objective)
        prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=seconds, warmStart=warm_start))
        if prob.sol_status not in (pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible):
            return None, False
        # Adding 0.0 turns a rounded -0.0 into 0.0
        found = {d: round(pulp.value(hours[d]) or 0.0, 2) + 0.0 for d in date_list}
        return found, prob.sol_status == pulp.LpSolutionOptimal

    if want_overtime:
        notify(f"Looking for the best plan (can take up to {2 * SOLVE_SECONDS} seconds)...")

    # Step 1: the total hours decide first
    schedule, best_hours = solve(total_hours)
    if schedule is None:
        if prob.status == pulp.LpStatusInfeasible:
            notify("[!] No feasible solution found: these rules cannot all be met.")
        else:
            notify("[!] No plan found within the time limit. Try fewer months.")
        return {}

    # Step 2: keep that total, and pick as many favored days as possible.
    # Each favored day is settled before the next, less wanted one.
    # The hours in schedule are rounded, so their sum could be out of reach.
    total = pulp.value(total_hours)
    if want_overtime:
        prob += (total_hours >= total - 0.001, "KeepTotalHours")
    else:
        prob += (total_hours <= total + 0.001, "KeepTotalHours")

    best_days = True
    deadline = time.monotonic() + SOLVE_SECONDS
    for i, weekday in enumerate(favored_days):
        day_count = pulp.lpSum([yes_no[d] for d in date_list if d.weekday() == weekday])
        # Share the remaining time between the favored days still to do
        seconds = max(1, int((deadline - time.monotonic()) / (len(favored_days) - i)))
        preferred, proven = solve(day_count if want_overtime else -day_count, seconds, warm_start=True)
        if preferred is not None:
            schedule = preferred
        best_days = best_days and proven
        picked = sum(1 for d in date_list if d.weekday() == weekday and schedule[d] > 0)
        prob += (day_count >= picked, f"KeepFavored_{weekday}")

    if not best_hours:
        notify("[!] Time limit reached: this plan follows all rules, but a few "
               f"{'more' if want_overtime else 'fewer'} hours may be possible.")
    elif not best_days:
        notify("[!] Time limit reached: the total hours are the best possible, "
               "but more of your favored days may be possible.")

    return schedule

def _short_dates(days):
    """Write dates in the short form that can also be typed, like '2026-10-5,6,11-9'."""
    parts = []
    previous = None
    for d in sorted(days):
        if previous is None or d.year != previous.year:
            parts.append(f"{d.year}-{d.month}-{d.day}")
        elif d.month != previous.month:
            parts.append(f"{d.month}-{d.day}")
        else:
            parts.append(str(d.day))
        previous = d
    return ",".join(parts)

def _can_meet(rules, date_list, usable_days, workdays, prior_hours):
    """
    Return whether some plan meets all the given rules (see find_conflict).
    Only the days are chosen: if a plan exists, one with the shortest workdays does.
    """
    prob = pulp.LpProblem("Feasibility", pulp.LpMinimize)
    prob += 0
    yes_no = {d: pulp.LpVariable(f"yes_no_{d.isoformat()}", cat=pulp.LpBinary) for d in date_list}
    for d in date_list:
        if d not in usable_days:
            prob += yes_no[d] == 0

    counted_hours = {}
    for _, kind, value in rules:
        if kind == "prior":
            counted_hours = prior_hours
        elif kind == "month":
            prob += pulp.lpSum(yes_no[d] for d in date_list if (d.year, d.month) == value) == workdays
        else:
            prob += yes_no[value] == (1 if kind == "forced" else 0)

    for offset in range(-6, len(date_list)):
        first = date_list[0] + datetime.timedelta(days=offset)
        window = [first + datetime.timedelta(days=i) for i in range(7)]
        free_hours = MAX_WEEKLY_HOURS - sum(counted_hours.get(d, 0) for d in window if d < date_list[0])
        room = int(max(0, free_hours) / MIN_DAILY_HOURS + 1e-9)
        prob += pulp.lpSum(yes_no[d] for d in window if d in yes_no) <= room

    prob.solve(pulp.PULP_CBC_CMD(msg=0))
    return prob.status == pulp.LpStatusOptimal

def find_conflict(
    start_year, start_month, end_year, end_month,
    disabled_days=None, forced_days=None, workdays=10, prior_hours=None, aist_rule=True
):
    """
    Find the date from which no plan is possible, and the rules that clash there.

    The rules are put in order of time: the hours worked before the start, the
    workdays of each month (from its first day) and the forced and disabled days.
    Then the first half of them is checked. If a plan is possible with those, the
    first 75% is checked, otherwise the first 25%, and so on until one rule is
    left that makes the difference. Weekends, holidays and the limit of 28 hours
    in 7 days always apply.

    Returns None if a plan is possible, otherwise a dict:
    - 'day': the date from which no plan is possible
    - 'disabled', 'forced': the clashing days, and 'months': [(year, month), ...]
      whose workdays clash. Changing any one of the clashing rules resolves it.
    - 'prior': whether the hours worked before the start are part of the clash
    - 'message': the explanation for the user
    """
    date_list = generate_date_list(start_year, start_month, end_year, end_month)
    start, end = date_list[0], date_list[-1]
    holiday_set = get_holidays_in_range(start_year, start_month, end_year, end_month, aist_rule)
    disabled_days = {d for d in disabled_days or () if start <= d <= end}
    forced_days = {d for d in forced_days or () if start <= d <= end}
    prior_hours = prior_hours or {}
    # A forced weekend or holiday stays usable without its rule, so that leaving
    # rules out can only make planning easier. The halving relies on that.
    usable_days = {d for d in date_list if d in forced_days or not (d.weekday() >= 5 or d in holiday_set)}

    # (date it starts to matter, kind, value)
    rules = [(d, "month", (d.year, d.month)) for d in date_list if d.day == 1]
    rules += [(d, "disabled", d) for d in disabled_days] + [(d, "forced", d) for d in forced_days]
    if any(prior_hours.values()):
        rules.append((start - datetime.timedelta(days=1), "prior", None))
    rules.sort(key=lambda rule: (rule[0], rule[1] != "month"))

    def possible(some_rules):
        return _can_meet(some_rules, date_list, usable_days, workdays, prior_hours)

    if possible(rules):
        return None

    # From the start: the first `low` rules are possible, the first `high` are not
    low, high = 0, len(rules)
    while high - low > 1:
        middle = (low + high) // 2
        if possible(rules[:middle]):
            low = middle
        else:
            high = middle
    rules = rules[:high]
    day = max(start, rules[-1][0])

    # The same from the end, to leave out early rules that play no part
    low, high = 0, len(rules)
    while high - low > 1:
        middle = (low + high) // 2
        if possible(rules[middle:]):
            high = middle
        else:
            low = middle
    rules = rules[low:]

    # Leave out the others that play no part, one by one
    for rule in list(rules):
        others = [other for other in rules if other != rule]
        if not possible(others):
            rules = others

    conflict = {"day": day, "prior": any(kind == "prior" for _, kind, _ in rules)}
    for kind, name in (("month", "months"), ("disabled", "disabled"), ("forced", "forced")):
        conflict[name] = [value for _, rule_kind, value in rules if rule_kind == kind]
    clashing = []
    if conflict["prior"]:
        clashing.append(f"{sum(prior_hours.values()):g} hours before the start")
    clashing += [f"{workdays} workdays in {y}-{m:02d}" for y, m in conflict["months"]]
    clashing += [f"{name} {_short_dates(conflict[name])}" for name in ("disabled", "forced") if conflict[name]]
    if day == start:
        when = f"Impossible from the first day, {day}."
    else:
        when = f"Possible up to {day - datetime.timedelta(days=1)}, impossible from {day}."
    if len(rules) == 1:
        why = f"This cannot be met: {clashing[0]}."
    else:
        why = f"These clash: {'; '.join(clashing)}. Change at least one of them."
    conflict["message"] = f"[!] {when} {why}"
    return conflict

def check_plan(plan, workdays, disabled_days=(), forced_days=(), prior_hours=None, aist_rule=True):
    """Return messages for the rules that a plan {date: hours} does not follow."""
    problems = []
    days = sorted(plan)
    holiday_set = get_holidays_in_range(days[0].year, days[0].month, days[-1].year, days[-1].month, aist_rule)
    worked = {d for d in days if plan[d] > 0}
    for (y, m) in sorted({(d.year, d.month) for d in days}):
        count = sum(1 for d in worked if (d.year, d.month) == (y, m))
        if count != workdays:
            problems.append(f"[!] {y}-{m:02d} has {count} workdays, not {workdays}.")
    for wrong, text in (
        ({d for d in worked if not MIN_DAILY_HOURS <= plan[d] <= MAX_DAILY_HOURS},
         f"Not between {MIN_DAILY_HOURS} and {MAX_DAILY_HOURS} hours"),
        ({d for d in worked - set(forced_days) if d.weekday() >= 5 or d in holiday_set},
         "Work on a weekend or holiday that is not forced"),
        (worked & set(disabled_days), "Work on a disabled day"),
        (set(forced_days) - worked, "No work on a forced day"),
    ):
        if wrong:
            problems.append(f"[!] {text}: {_short_dates(wrong)}.")
    all_hours = {**(prior_hours or {}), **plan}
    for offset in range(-6, len(days)):
        first = days[0] + datetime.timedelta(days=offset)
        window = [first + datetime.timedelta(days=i) for i in range(7)]
        total = sum(all_hours.get(d, 0) for d in window)
        # The hours are rounded, so allow a small difference
        if total > MAX_WEEKLY_HOURS + 0.02 and any(d in worked for d in window):
            problems.append(f"[!] {total:g} hours in the 7 days from {first}, more than {MAX_WEEKLY_HOURS}.")
            break
    return problems

def _year_for(month, day, current_year, start, end):
    """
    Pick the year for a date typed without one: the year in use if that puts the
    date in the planned range start..end, otherwise the year that does.
    """
    try:
        _check_valid_date(2000, month, day)  # leap year, so Feb 29 is allowed here
    except ValueError:
        raise ValueError(f"There is no date '{month}-{day}'") from None
    planned_years = []
    if start is not None and end is not None:
        for year in range(start.year, end.year + 1):
            try:
                if start <= datetime.date(year, month, day) <= end:
                    planned_years.append(year)
            except ValueError:
                pass  # Feb 29 in a non-leap year
    if planned_years and current_year not in planned_years:
        return planned_years[0]
    if current_year is None:
        if start is not None and (month, day) == (2, 29) and not any(
                calendar.isleap(year) for year in range(start.year, end.year + 1)):
            raise ValueError("The planned months have no February 29")
        raise ValueError(f"'{month}-{day}' is not in the planned months; add the year (YYYY-{month}-{day})")
    return current_year

def parse_short_date_input(line: str, start=None, end=None) -> set:
    """
    Parse user input like '2025-2-1,2,5,3-25,20,2026-1-15' into date objects.
    'start' and 'end' are the first and last planned dates. They decide the year
    of dates typed without one, so '2026-12-3,1-14' can continue into 2027.
    Raises ValueError if any token is malformed or out of range.
    """
    tokens = [t.strip() for t in line.split(",") if t.strip()]
    result = set()

    current_year = None
    current_month = None

    for tok in tokens:
        parts = tok.split("-")
        if len(parts) == 3:
            # format: YYYY-mm-dd
            y, m, d = parts
            y_i = int(y)
            m_i = int(m)
            d_i = int(d)
            # Validate
            _check_year_month(y_i, m_i)
            _check_valid_date(y_i, m_i, d_i)
            current_year = y_i
            current_month = m_i
            result.add(datetime.date(y_i, m_i, d_i))

        elif len(parts) == 2:
            # Could be (year, month) or (month, day).
            p1, p2 = parts
            p1_i = int(p1)
            p2_i = int(p2)
            # Decide which is year vs month vs day
            if p1_i > 12:
                # We interpret p1 as year, p2 as month => year-month
                _check_year_month(p1_i, p2_i)
                current_year = p1_i
                current_month = p2_i
            else:
                # interpret p1 as month, p2 as day
                current_year = _year_for(p1_i, p2_i, current_year, start, end)
                current_month = p1_i
                _check_valid_date(current_year, current_month, p2_i)
                result.add(datetime.date(current_year, current_month, p2_i))
        elif len(parts) == 1:
            # Just a day number?
            d_i = int(parts[0])
            if current_year is not None and current_month is not None:
                _check_valid_date(current_year, current_month, d_i)
                result.add(datetime.date(current_year, current_month, d_i))
            else:
                # We have no prefix => error
                raise ValueError(f"Cannot parse single day '{tok}' without a known prefix.")
        else:
            raise ValueError(f"Could not parse token '{tok}'")

    return result

def _check_year_month(y: int, m: int):
    """Raise ValueError if invalid year-month."""
    if m < 1 or m > 12:
        raise ValueError(f"Invalid month={m} (should be 1..12)")
    if y < MIN_YEAR or y > MAX_YEAR:
        raise ValueError(f"Invalid year={y} (should be {MIN_YEAR}..{MAX_YEAR})")

def _check_valid_date(y: int, m: int, d: int):
    """Use datetime.date() to ensure validity or raise ValueError."""
    datetime.date(y, m, d)  # Will raise ValueError if out of range

def prompt_day_changes(label, example, current, start, end):
    """
    Let the user add to the current disabled/forced days. Prompts again until the
    line is valid. Enter adds nothing, 'clear' empties the list first.
    Returns (days kept from before, days added now).
    """
    kept = set(current)
    while True:
        if kept:
            print(f"Current {label} days: " + ", ".join(str(d) for d in sorted(kept)))
        line = input(f"Enter {label} days (eg '{example}'):\n> ").strip()
        if not line:
            return kept, set()
        if line.lower() == "clear":
            kept = set()
            print(f"Cleared all {label} days.")
            continue
        try:
            added = parse_short_date_input(line, start, end)
            return kept, _only_planned_days(label, added, start, end)
        except ValueError as e:
            print(f"Error parsing '{line}': {e}")
            print("Nothing from this line was added. Please correct it and enter it again.\n")

def parse_prior_hours(line: str, start: datetime.date) -> dict:
    """
    Parse hours already worked in the 6 days before 'start', like '30=7.75,31=8',
    into {date: hours}. Raises ValueError if any token is malformed or out of range.
    """
    first = start - datetime.timedelta(days=6)
    last = start - datetime.timedelta(days=1)
    result = {}
    for tok in [t.strip() for t in line.split(",") if t.strip()]:
        day_text, separator, hours_text = tok.partition("=")
        if not separator:
            raise ValueError(f"'{tok}' has no hours (write it as day=hours)")
        # These 6 days are always in one month, so the day number is enough
        day = datetime.date(last.year, last.month, int(day_text))
        if day < first:
            raise ValueError(f"day {day.day} is not between {first} and {last}")
        worked = float(hours_text)
        if not 0 <= worked <= 24:
            raise ValueError(f"Invalid hours '{hours_text}' (should be 0..24)")
        result[day] = worked
    return result

def _check_prior_hours(prior_hours, notify=print):
    """Warn if the hours already worked are over the limit for 7 days on their own."""
    worked = sum(prior_hours.values())
    if worked > MAX_WEEKLY_HOURS:
        notify(f"[!] {worked:g} hours before the start is already over the {MAX_WEEKLY_HOURS}-hour limit, "
               "so the first days of the plan stay free.")

def prompt_prior_hours(start: datetime.date) -> dict:
    """Prompt until the user gives valid hours worked just before 'start', or presses Enter."""
    first = start - datetime.timedelta(days=6)
    last = start - datetime.timedelta(days=1)
    while True:
        line = input(f"Hours already worked from {first} to {last} "
                     f"(eg '{last.day - 1}=7.75,{last.day}=7.75') [default: none]: ").strip()
        try:
            prior_hours = parse_prior_hours(line, start)
        except ValueError as e:
            print(f"Error parsing '{line}': {e}")
            continue
        _check_prior_hours(prior_hours)
        return prior_hours

def parse_favored_days(line: str) -> list:
    """
    Parse weekdays like 'Mon,Fri' (most wanted first) into weekday numbers (Monday=0).
    'none' means no preference. Raises ValueError if a token is not Monday to Friday.
    """
    if line.strip().lower() == "none":
        return []
    names = [calendar.day_name[i].lower() for i in range(5)]
    result = []
    for tok in line.replace(",", " ").split():
        matches = [i for i, name in enumerate(names) if len(tok) >= 3 and name.startswith(tok.lower())]
        if not matches:
            raise ValueError(f"'{tok}' is not a weekday (use Mon, Tue, Wed, Thu or Fri)")
        if matches[0] not in result:
            result.append(matches[0])
    return result

def prompt_favored_days() -> list:
    """Prompt until the user gives valid weekdays to favor, or presses Enter for the default."""
    default = ",".join(calendar.day_abbr[i] for i in DEFAULT_FAVORED_DAYS)
    while True:
        line = input("Weekdays to favor, most wanted first "
                     f"(eg 'Tue,Thu', or 'none') [default: {default}]: ").strip()
        try:
            favored_days = parse_favored_days(line) if line else list(DEFAULT_FAVORED_DAYS)
        except ValueError as e:
            print(f"Error parsing '{line}': {e}")
            continue
        if favored_days:
            print("Favoring " + ", then ".join(calendar.day_name[i] for i in favored_days) + ".")
        else:
            print("No weekday is favored.")
        return favored_days

# The combined display function:

def display_schedule(
    schedule,
    start_year, start_month,
    end_year, end_month,
    disabled_days=None,
    forced_days=None
):
    """
    Prints:
      1) A table of all dates with columns:
         - Date
         - WkDay
         - Type  (weekend, holiday, forbidden, forced, working, free)
         - Hours
         - Sum_of_next_7d
         - Remark (name of the holiday, also if it is a workday)

      2) A color-coded monthly calendar view.
    """
    if disabled_days is None:
        disabled_days = set()
    if forced_days is None:
        forced_days = set()

    holiday_set = get_holidays_in_range(start_year, start_month, end_year, end_month)

    # Colors
    COLOR_LIGHT_BLUISH_GREEN = "\033[38;5;86m"  # forced
    COLOR_LIGHT_RED          = "\033[91m"       # weekend & holiday
    COLOR_MAGENTA            = "\033[38;5;207m" # forbidden
    COLOR_GREEN              = "\033[92m"       # working
    COLOR_WHITE              = "\033[37m"       # free
    COLOR_RESET              = "\033[0m"

    def get_day_type(d, hrs):
        wday = d.weekday()
        if d in forced_days:
            return "forced"
        if wday >= 5:
            return "weekend"
        if d in holiday_set:
            return "holiday"
        if d in disabled_days:
            return "forbidden"
        if hrs > 0:
            return "working"
        return "free"

    def get_color(day_type):
        if day_type == "forced":
            return COLOR_LIGHT_BLUISH_GREEN
        if day_type == "working":
            return COLOR_GREEN
        if day_type in ("weekend", "holiday"):
            return COLOR_LIGHT_RED
        if day_type == "forbidden":
            return COLOR_MAGENTA
        return COLOR_WHITE

    # Table
    date_list = generate_date_list(start_year, start_month, end_year, end_month)
    date_list_sorted = sorted(date_list)
    weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    print("Date        WkDay    Type     Hours  Sum_of_next_7d  Remark")
    print("-------------------------------------------------------------")

    for d in date_list_sorted:
        end_d = d + datetime.timedelta(days=6)
        window_days = [x for x in date_list_sorted if d <= x <= end_d]
        sum_7d = sum(schedule.get(x, 0) for x in window_days)
        hrs = schedule.get(d, 0.0)
        dt = get_day_type(d, hrs)
        clr = get_color(dt)

        row = (
            f"{d}  {weekdays[d.weekday()]:>3}   "
            f"{clr}{dt:<10}{COLOR_RESET} "
            f"{hrs:5.2f}   "
            f"{sum_7d:5.2f}"
        )
        if d in holiday_set:
            row += f"{'':11}{get_holiday_names(d.year)[d]}"
        print(row)

    # Calendar
    print("\n========== Calendar View (Color-Coded) ==========")

    def month_range(y1,m1,y2,m2):
        y,m = y1,m1
        while (y<y2) or (y==y2 and m<=m2):
            yield y,m
            m+=1
            if m>12:
                m=1
                y+=1

    for (yr, mo) in month_range(start_year, start_month, end_year, end_month):
        title = f"{calendar.month_name[mo]} {yr}"
        print("\n"+title.center(29," "))
        print(" Su Mo Tu We Th Fr Sa")
        cal = calendar.Calendar(firstweekday=6)
        weeks = []
        cur = []
        for day in cal.itermonthdates(yr, mo):
            if day.month!=mo:
                cur.append("  ")
            else:
                day_hrs = schedule.get(day,0.0)
                dt = get_day_type(day, day_hrs)
                c = get_color(dt)
                ds = f"{day.day:2d}"
                ds_col = f"{c}{ds}{COLOR_RESET}"
                cur.append(ds_col)
            if len(cur)==7:
                weeks.append(cur)
                cur=[]
        if cur:
            weeks.append(cur)
        for w in weeks:
            print(" ".join(w))
     
    legend = {
        "working": ( get_color("working"), "Working (Scheduled normal workdays)"),
        "weekend": ( get_color("weekend"), "Weekend (Saturdays and Sundays)"),
        "holiday": (get_color( "holiday"), "Holiday (National holidays and AIST New Year holidays)"),
        "forbidden": ( get_color("forbidden"), "Forbidden (User-disabled days)"),
        "forced": (get_color("forced"), "Forced (User-mandated workdays)"),
        "free": ( get_color("free"), "Free (Non-working days)"),
    }

    print("\nColor Legend:")
    for key, (color, description) in legend.items():
        print(f"{color}■\033[0m {description}")

    print("\n=========================================\n")


def main():
    """
    1) Prompt for start date & duration
    2) Solve w/ no forced/disabled -> show initial display
    3) Repeatedly let user modify forced/disabled via short input
    4) Re-solve & display.
    """
    print("====== Multi-Month Workday Planner ======")

    today = datetime.date.today()
    next_month = today.replace(day=1) + datetime.timedelta(days=32)
    default_start_year = next_month.year
    default_start_month = next_month.month

    # Prompt start
    sy_str = input(f"Enter start year (e.g., {default_start_year}) [default: {default_start_year}]: ")
    sm_str = input(f"Enter start month (1-12) [default: {default_start_month}]: ")

    try:
        sy = int(sy_str) if sy_str.strip() else default_start_year
        sm = int(sm_str) if sm_str.strip() else default_start_month
        _check_year_month(sy, sm)
    except ValueError:
        print(f"Invalid input. Using default start date: {default_start_year}-{default_start_month:02d}.")
        sy, sm = default_start_year, default_start_month

    # duration
    duration_str = input("Enter duration in months (e.g., 2) [default: 2]: ")
    try:
        duration = int(duration_str) if duration_str.strip() else 2
        if duration<1 or _add_months(sy, sm, duration - 1)[0] > MAX_YEAR:
            raise ValueError
    except ValueError:
        # Only one month is left when starting in the last supported month
        duration = 2 if _add_months(sy, sm, 1)[0] <= MAX_YEAR else 1
        print(f"Invalid. Using {duration} month{'s' if duration > 1 else ''}.")

    # compute end
    ey, em = _add_months(sy, sm, duration - 1)
    start_date = datetime.date(sy, sm, 1)
    end_date = _last_day_of_month(ey, em)

    print(f"Planning schedule from {sy}-{sm:02d} to {ey}-{em:02d} ({duration} months).")

    # Overtime?
    ot_pref = input("Maximize overtime? (y/n) [n]: ")
    want_overtime = (ot_pref.strip().lower()=="y")
    
    # Number of workdays
    wd_pref = input("Number of workdays per month (Master's: 10, PhD: 12) [default: 10]: ")
    try:
        workdays = int(wd_pref) if wd_pref.strip() else 10
        if not 1 <= workdays <= MAX_WORKDAYS:
            raise ValueError
        if workdays == 10:
            print("10 workdays selected (Master's student).")
        elif workdays == 12:
            print("12 workdays selected (PhD student).")
        else:
            print(f"{workdays} workdays selected (neither Master's nor PhD default).")
    except ValueError:
        workdays = 10
        print(f"Invalid input (should be 1..{MAX_WORKDAYS}). Using default: 10 workdays (Master's student).")

    favored_days = prompt_favored_days()

    # Hours worked just before the plan count towards its first 7-day windows
    prior_hours = prompt_prior_hours(start_date)

    def explain_conflict(disabled_days, forced_days):
        """Tell from which date the plan is impossible, and why."""
        conflict = find_conflict(sy, sm, ey, em, disabled_days, forced_days, workdays, prior_hours)
        if conflict:
            print(conflict["message"])

    # 1) Solve w/ no forced or disabled => initial
    schedule_init = plan_workdays_multiple_months(
        sy, sm, ey, em,
        disabled_days=set(),
        forced_days=set(),
        want_overtime=want_overtime,
        workdays=workdays,
        prior_hours=prior_hours,
        favored_days=favored_days
    )
    if not schedule_init:
        print("No valid schedule found even with no forced/disabled.")
        explain_conflict(set(), set())
    else:
        print("\n=== Initial schedule (no forced/disabled) ===")
        display_schedule(schedule_init, sy, sm, ey, em,
                        disabled_days=set(), forced_days=set())

    ans = input("Do you want to add forced or disabled working day constraints (y/n) [n]: ").strip()
    if ans.lower() != "y":
       print("Done. Exiting.")
       return
    # loop editing constraints
    disabled_days = set()
    forced_days = set()
    while True:
        print("\nAdd/modify constraints (forced or disabled days).")
        print("Days you enter are added. Press Enter to add none, or type 'clear' to empty the list.")
        kept_disabled, new_disabled = prompt_day_changes(
            "disabled", "2025-2-1,2,5,3-25", disabled_days, start_date, end_date)
        kept_forced, new_forced = prompt_day_changes(
            "forced", "2025-3-1,2,4-25,2025-5-2", forced_days, start_date, end_date)

        # A day entered now replaces what an earlier round said about it
        disabled_days = (kept_disabled - new_forced) | new_disabled
        forced_days = (kept_forced - new_disabled) | new_forced

        # re-solve
        schedule = plan_workdays_multiple_months(
            sy, sm, ey, em,
            disabled_days=disabled_days,
            forced_days=forced_days,
            want_overtime=want_overtime,
            workdays=workdays,
            prior_hours=prior_hours,
            favored_days=favored_days
        )
        if not schedule:
            print("No valid schedule with these constraints.")
            explain_conflict(disabled_days, forced_days)
        else:
            display_schedule(schedule, sy, sm, ey, em,
                            disabled_days=disabled_days,
                            forced_days=forced_days)

        ans = input("Edit again? (y/n) [n]: ").strip()
        if ans.lower() != "y":
            print("Done. Exiting.")
            break

if __name__=="__main__":
    main()


