from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import foundry_dashboard as dashboard


LOGGER = logging.getLogger("foundry_monitor")
METRIC_NAME = dashboard.METRICS["Estimated Cost (USD)"]
RETRY_SECONDS = 30


def _monitor_key(config: dict[str, Any]) -> str:
    return json.dumps(
        {
            "resource_id": config["resource_id"],
            "subscription_id": config["subscription_id"],
            "days": config["days"],
            "threshold": config["threshold"],
            "channels": config["channels"],
        },
        sort_keys=True,
    )


def _read_alert_state(path: Path, monitor_key: str) -> datetime | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as state_file:
            state = json.load(state_file)
        if state.get("monitor_key") != monitor_key:
            return None
        value = state.get("last_sent_at")
        sent_at = datetime.fromisoformat(value) if value else None
        if sent_at is not None and sent_at.tzinfo is None:
            raise ValueError("告警时间缺少时区信息")
        return sent_at
    except (OSError, ValueError, AttributeError) as exc:
        raise RuntimeError(f"读取告警状态失败：{path}: {exc}") from exc


def _write_alert_state(
    path: Path, last_sent_at: datetime | None, monitor_key: str
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as state_file:
            json.dump(
                {
                    "monitor_key": monitor_key,
                    "last_sent_at": last_sent_at.isoformat() if last_sent_at else None,
                },
                state_file,
            )
            state_file.write("\n")
            temp_path = state_file.name
        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def collect_cost(config: dict[str, Any]) -> tuple[float, str]:
    resource_id = config["resource_id"]
    if resource_id:
        resource_ids = [resource_id]
        scope_name = resource_id
    else:
        resources = dashboard.list_resources(config["subscription_id"])
        resource_ids = [resource["id"] for resource in resources]
        scope_name = "订阅全部资源"
        if not resource_ids:
            raise RuntimeError("订阅中没有找到 Cognitive Services 资源")

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=config["days"])
    total = 0.0
    queried_resources = 0
    for current_resource in resource_ids:
        try:
            rows = dashboard.query_metric(current_resource, METRIC_NAME, start, end)
        except RuntimeError as exc:
            if not resource_id and "Failed to find metric configuration" in str(exc):
                LOGGER.info("资源 %s 不提供成本指标，已跳过", current_resource)
                continue
            raise
        queried_resources += 1
        total += sum(row["value"] for row in rows)
    if queried_resources == 0:
        raise RuntimeError("所选资源均未提供 FoundryModelEstimatedCost 成本指标")
    return total, scope_name


def maybe_send_alert(
    config: dict[str, Any],
    state_path: Path,
    monitor_key: str,
    cost: float,
    scope_name: str,
    last_sent_at: datetime | None,
) -> datetime | None:
    if not config["channels"]:
        return None

    threshold = config["threshold"]
    now = datetime.now(timezone.utc)
    if cost < threshold:
        if last_sent_at is not None:
            _write_alert_state(state_path, None, monitor_key)
            LOGGER.info("成本已低于阈值，告警冷却状态已重置")
        return None

    interval = timedelta(minutes=config["alert_interval_minutes"])
    if last_sent_at is not None and now - last_sent_at < interval:
        return last_sent_at

    result = dashboard.send_notifications(scope_name, cost, threshold, config)
    _write_alert_state(state_path, now, monitor_key)
    LOGGER.info("%s", result)
    return now


def run_forever() -> None:
    state_path = dashboard.MONITOR_CONFIG_PATH.with_name("alert_state.json")
    current_monitor_key: str | None = None
    last_sent_at: datetime | None = None
    cached_cost: float | None = None
    cached_scope = ""
    last_refresh_at = 0.0
    LOGGER.info("后台监控已启动；配置文件：%s", dashboard.MONITOR_CONFIG_PATH)
    while True:
        try:
            config = dashboard.load_monitor_config()
            if config is None:
                raise RuntimeError(
                    "尚无已保存的配置。请先运行 foundry_dashboard.py，"
                    "在页面设置并点击“保存配置到本机”。"
                )
            config = dashboard.normalize_monitor_config(config)
            monitor_key = _monitor_key(config)
            if monitor_key != current_monitor_key:
                current_monitor_key = monitor_key
                last_sent_at = _read_alert_state(state_path, monitor_key)
                cached_cost = None
                last_refresh_at = 0.0
                if config["channels"]:
                    LOGGER.info("已配置通知渠道：%s", ", ".join(config["channels"]))
                else:
                    LOGGER.info("尚未配置通知渠道；当前仅采集成本，不推送告警")

            now_monotonic = time.monotonic()
            refresh_seconds = config["refresh_minutes"] * 60
            if cached_cost is None or now_monotonic - last_refresh_at >= refresh_seconds:
                cached_cost, cached_scope = collect_cost(config)
                last_refresh_at = time.monotonic()
                LOGGER.info(
                    "成本查询完成：范围=%s，%d 天成本=$%.6f，阈值=$%.6f",
                    cached_scope,
                    config["days"],
                    cached_cost,
                    config["threshold"],
                )

            last_sent_at = maybe_send_alert(
                config,
                state_path,
                monitor_key,
                cached_cost,
                cached_scope,
                last_sent_at,
            )

            next_due = last_refresh_at + refresh_seconds
            if cached_cost >= config["threshold"] and last_sent_at is not None:
                alert_remaining = max(
                    0.0,
                    config["alert_interval_minutes"] * 60
                    - (datetime.now(timezone.utc) - last_sent_at).total_seconds(),
                )
                next_due = min(next_due, time.monotonic() + alert_remaining)
            wait_seconds = min(30.0, max(1.0, next_due - time.monotonic()))
        except Exception:
            LOGGER.exception("本轮监控失败；将在 %d 秒后重试", RETRY_SECONDS)
            wait_seconds = RETRY_SECONDS
        time.sleep(wait_seconds)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        run_forever()
    except KeyboardInterrupt:
        LOGGER.info("后台监控已停止")
