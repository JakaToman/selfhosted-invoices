from .db import connection, now_iso


PREFERENCE_KEYS = {
    "notify_other",
    "notify_invoice",
    "notify_payment_unmatched",
    "notify_payment_matched",
}


def read_preferences() -> dict:
    with connection() as db:
        values = {row["key"]: row["value"] for row in db.execute("SELECT key, value FROM app_settings")}
        subscription_count = db.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
    return {
        "sync_interval_minutes": max(1, int(values.get("sync_interval_minutes", "15"))),
        **{key: values.get(key, "1") == "1" for key in PREFERENCE_KEYS},
        "push_subscription_count": subscription_count,
    }


def save_preferences(data: dict) -> dict:
    interval = int(data.get("sync_interval_minutes", 15))
    if interval < 1 or interval > 1440:
        raise ValueError("Interval mora biti med 1 in 1440 minutami.")
    values = {"sync_interval_minutes": str(interval)}
    for key in PREFERENCE_KEYS:
        value = data.get(key)
        if not isinstance(value, bool):
            raise ValueError(f"Nastavitev {key} mora biti true ali false.")
        values[key] = "1" if value else "0"
    stamp = now_iso()
    with connection() as db:
        db.executemany(
            """INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            [(key, value, stamp) for key, value in values.items()],
        )
    return read_preferences()
