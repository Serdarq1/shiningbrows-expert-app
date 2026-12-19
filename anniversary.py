"""Third anniversary offer. Campaign eligibility is independent of ordering permissions."""
from datetime import datetime, timezone
from flask import abort, current_app

# Midnight on January 1 in Istanbul (UTC+03:00). A quote is not a reservation.
END = datetime(2026, 12, 31, 21, tzinfo=timezone.utc)
BANNER = "/static/img/3-yil-2026.webp"


def active(now=None):
    return (now or datetime.now(timezone.utc)) < END


def rate(db, user):
    if not active() or not user.get("id") or user.get("role") == "guest":
        return 0
    try:
        matches = db.table("anniversary_2026").select("student_id").eq(
            "student_id", user["id"]).limit(1).execute().data
        if matches == []:
            return 10
        if matches == [{"student_id": user["id"]}]:
            return 50
    except Exception:
        current_app.logger.warning("Anniversary eligibility unavailable")
    # Never silently charge the higher amount when a lookup fails.
    abort(503)


def savings(subtotal, percent):
    return (subtotal * percent + 50) // 100
