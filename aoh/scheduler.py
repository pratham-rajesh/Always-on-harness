"""Timers: turns due timers into inbox rows. It never calls the model.
Supports once, cron and interval timers, fires a missed cron once (not once per missed slot),
and dedups through the inbox dedup_key so a restart cannot double-fire.
"""
