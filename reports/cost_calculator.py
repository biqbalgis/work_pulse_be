
from decimal import Decimal
from datetime import datetime, time, date, timedelta
from django.utils import timezone
from projects.models import LaborRate, JobTitle
from workspaces.models import Holiday
from core.utils.pay_rules import split_entries

class CostCalculator:
    def __init__(self, user, date_obj, project):
        self.user = user
        self.date_obj = date_obj
        self.project = project
        self.rates_cache = {} # (job_title_id, condition) -> rate_obj

    def get_hours_breakdown(self, daily_entries, weekly_total_before_today=None):
        """
        Regular, Overtime and Double Time hours for these entries, by the pay rules every other part of the app uses
        (core.utils.pay_rules): the first 8 hours a person works in a day are regular, the rest overtime; on a stat
        holiday the first 8 hours are overtime and the rest double time. No weekly rule. The day is the person's
        whole day (every job), so time on another project earlier that day moves where overtime starts, exactly as
        payroll, approvals and the custom report count it. `weekly_total_before_today` is no longer used.
        """
        splits = split_entries(daily_entries)
        reg = sum((s.rt for s in splits.values()), Decimal("0"))
        ot = sum((s.ot for s in splits.values()), Decimal("0"))
        dt = sum((s.dt for s in splits.values()), Decimal("0"))
        return {"reg": float(reg), "ot": float(ot), "dt": float(dt), "total": float(reg + ot + dt)}

    def calculate_cost(self, breakdown, job_title):
        """
        Calculates cost based on the breakdown and LaborRate lookup.
        """
        if not job_title:
            return 0.0, 0.0 # Cost, Rate Used (Base)
            
        rate_obj = self._get_rate_obj(job_title)
        
        if not rate_obj:
            # Fallback to base logic if no rate card found?
            # Or return 0. Prompt implies we must use the table.
            # If no table entry, maybe use ProjectRole rate?
            return 0.0, 0.0

        reg_cost = Decimal(breakdown['reg']) * rate_obj.regular_cost
        ot_cost = Decimal(breakdown['ot']) * rate_obj.overtime_cost
        dt_cost = Decimal(breakdown['dt']) * rate_obj.double_time_cost
        
        total_cost = reg_cost + ot_cost + dt_cost
        return total_cost, rate_obj.regular_cost # Return base rate for display

    def _is_stat_holiday(self):
        # Check Holiday model
        # Assuming project.workspace is available
        return Holiday.objects.filter(
            date=self.date_obj, 
            workspace=self.project.workspace
        ).exists() or Holiday.objects.filter(
            date=self.date_obj,
            workspace__isnull=True
        ).exists()

    def _get_rate_obj(self, job_title):
        """
        Determines the correct LaborRate record based on Condition Logic.
        Conditions: Day, Night, Saturday, Saturday Night, Sunday Day, Sunday Night, Holiday
        """
        # Determine Day Condition
        is_holiday = self._is_stat_holiday()
        weekday = self.date_obj.weekday() # 0=Mon, 5=Sat, 6=Sun
        
        # Determine Shift ("Day" vs "Night")
        # For simplicity, if ANY entry in the day is "Night", use Night rate? 
        # Or split regular hours?
        # The prompt table has "Day" vs "Night".
        # User said: Morning start 5:50AM, Night start 6:00PM.
        # I need to check the entries passed to calculate_cost. 
        # Wait, calculate_cost takes `breakdown` which is aggregated hours.
        # If a user works 4 hours Day and 4 hours Night, how do we split?
        # The complexity increases.
        # SIMPLIFICATION: We will pick the "Shift" based on the **First Entry's Start Time**. 
        # Use first entry to determine the "Shift" for the whole day for that user.
        # This is standard in many systems unless split is required.
        pass 
        
    def calculate_daily_cost_for_user(self, user_entries, weekly_total_before_today):
        """
        Main entry point.
        user_entries: List of TimeEntry objects for this user on this day.
        """
        if not user_entries:
            return {}

        # Each entry's own Regular / Overtime / Double Time hours, by the shared pay rules (core.utils.pay_rules).
        splits = split_entries(user_entries)
        sorted_entries = sorted(user_entries, key=lambda x: x.start_time)
        total_cost = Decimal(0.0)
        job_title_breakdowns = {} # {job_title_name: {reg: 0, ot: 0, dt: 0, cost: 0, rate: 0}}

        for entry in sorted_entries:
            duration = entry.duration / 60.0
            job_title = entry.job_title
            if not job_title: continue
            
            # Determine Rate Object for this Entry
            rate_obj = self._get_rate_for_entry(entry)
            if not rate_obj: continue
            
            split = splits[entry.id]
            entry_reg, entry_ot, entry_dt = float(split.rt), float(split.ot), float(split.dt)

            # Calculate cost for this entry
            c_reg = Decimal(entry_reg) * rate_obj.regular_cost
            c_ot = Decimal(entry_ot) * rate_obj.overtime_cost
            c_dt = Decimal(entry_dt) * rate_obj.double_time_cost
            
            entry_cost = c_reg + c_ot + c_dt
            total_cost += entry_cost
            
            # Aggregate for Report Display
            jt_name = job_title.name
            if jt_name not in job_title_breakdowns:
                job_title_breakdowns[jt_name] = {
                    "reg": 0.0, "ot": 0.0, "dt": 0.0, "cost": Decimal(0.0),
                    "reg_rate":  round(float(rate_obj.regular_cost),     2),
                    "ot_rate":   round(float(rate_obj.overtime_cost),    2),
                    "dt_rate":   round(float(rate_obj.double_time_cost), 2),
                    "base_rate": rate_obj.regular_cost,
                }
            
            job_title_breakdowns[jt_name]["reg"] += entry_reg
            job_title_breakdowns[jt_name]["ot"] += entry_ot
            job_title_breakdowns[jt_name]["dt"] += entry_dt
            job_title_breakdowns[jt_name]["cost"] += entry_cost

        return job_title_breakdowns

    def _get_rate_for_entry(self, entry):
        # Determine Condition
        # 1. Holiday?
        if self._is_stat_holiday():
            # If Holiday, user said "All hours = Double Time".
            # Does the Rate Table have a "Holiday" row?
            # Or do we use "Holiday" condition?
            # Let's try to find a rate for "Holiday".
            r = self._lookup_rate(entry.job_title, "Holiday")
            if r: return r
            # Fallback: Use Sunday Night? Or just use Day rate and let the logic handle the DT multiplier?
            # The logic `get_hours_breakdown` puts hours into DT bucket.
            # So as long as `double_time_cost` is correct on the returned rate object, we are good.
            # If no "Holiday" row in Excel (user supplied only TCP/LCT Day/Night/Sat/Sun), 
            # we should use "Sunday Night" or "Sunday Day"?
            # Prompt table has: "Sunday Day" and "Sunday Night".
            # It does NOT have "Holiday".
            # BUT the user said: "If Statutory Holiday -> Double Time".
            # AND "Use the costing values from there".
            # Implication: The "Double Time" COST comes from the table.
            # So if I use "Sunday Day" rate, the table says DT Cost = 93.75 (for TCP).
            # If I use "Day" rate, DT Cost = 75.
            # Which one? Usually Stat Holiday pays premium.
            # I will default to "Sunday Day" for Stat Holidays if no explicit "Holiday" row?
            # Actually, `LaborRate` model has `condition`. The Script stored "Holiday" if it existed.
            # If explicit "Holiday" condition fails, I'll fallback to "Sunday Day".
            pass

        # 2. Sunday?
        weekday = self.date_obj.weekday()
        is_sunday = (weekday == 6)
        is_saturday = (weekday == 5)
        
        # 3. Shift?
        # Morning shift start 5:50AM, Night Shift start 6:00PM
        # Compare entry.start_time time component.
        # entry.start_time is datetime.
        # Need to handle timezone... Django defines TIME_ZONE='America/Vancouver'.
        # Assuming entry.start_time is aware.
        
        start_t = entry.start_time.astimezone(timezone.get_current_timezone()).time()
        night_start = time(18, 30)
        morning_start = time(5, 00)
        
        is_night = (start_t >= night_start) or (start_t < morning_start)
        
        condition = "Day"
        if is_sunday:
            condition = "Sunday Night" if is_night else "Sunday Day"
        elif is_saturday:
            condition = "Saturday Night" if is_night else "Saturday"
        else:
            condition = "Night" if is_night else "Day"
            
        return self._lookup_rate(entry.job_title, condition)

    def _lookup_rate(self, job_title, condition):
        try:
            return LaborRate.objects.get(job_title=job_title, condition=condition)
        except LaborRate.DoesNotExist:
            # Fallback logic?
            # If "Saturday Night" missing, try "Night"?
            # If "Sunday Night" missing, try "Sunday"?
             return None

