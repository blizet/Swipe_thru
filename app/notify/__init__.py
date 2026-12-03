"""Telegram notifications for position lifecycle activity.

Four producers (wake callback, manual close, reconcile sweeps, settle sweep)
write ``position_activity`` rows and push concise messages to the owner's
linked chat; the bot webhook answers queries (positions / activity / agents /
PnL) from the same stores the web UI reads. See ``dispatch`` for the
insert-first de-dupe and ``updates`` for the command surface.
"""
