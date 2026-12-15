from __future__ import annotations

import sys

import foundry_dashboard as dashboard


DEFAULT_CONFIG = {
    "resource_id": "",
    "subscription_id": "b69f7adf-a70f-4436-bd2c-67c65598b227",
    "days": 7,
    "threshold": 1,
    "refresh_minutes": 5,
    "alert_interval_minutes": 30,
    "channels": [],
    "teams_webhook": "",
    "wecom_webhook": "",
    "email": {
        "host": "",
        "port": "587",
        "username": "",
        "password": "",
        "sender": "",
        "recipients": "",
    },
}


def main() -> int:
    if dashboard.load_monitor_config() is not None:
        print(
            "A monitor config already exists. It was not overwritten. "
            "Edit settings in the dashboard instead.",
            file=sys.stderr,
        )
        return 1

    config = dashboard.normalize_monitor_config(DEFAULT_CONFIG)
    dashboard.save_monitor_config(config)
    print(f"Background monitoring configured: {dashboard.MONITOR_CONFIG_PATH}")
    print("Scope: all Cognitive Services resources in the default subscription")
    print("Lookback: 7 days; refresh: 5 minutes; alert threshold: $1 USD")
    print("No notification channel selected yet; choose one in the dashboard.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
