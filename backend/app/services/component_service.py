"""Bật tắt từng thiết bị phần cứng mà không đổi vòng đời của node ESP32."""
import logging
import os
from datetime import datetime

from sqlalchemy.orm import Session

from app.config import settings
from app.models.audit import AuditLog
from app.models.device import Device, DeviceComponent, DeviceConfig
from app.services.mqtt_service import mqtt_service

logger = logging.getLogger("smart_parking.components")

_cache: dict[str, bool] | None = None


def _flags(db: Session) -> dict[str, bool]:
    global _cache
    if os.getenv("TESTING") == "true" or _cache is None:
        _cache = {row.code: bool(row.enabled) for row in db.query(DeviceComponent).all()}
    return _cache


def invalidate() -> None:
    global _cache
    _cache = None


def component_enabled(db: Session, code: str) -> bool:
    """Thiếu dòng cấu hình thì coi là đang bật, để luồng cũ không bị chặn."""
    return _flags(db).get(code, True)


def config_payload(config: DeviceConfig) -> dict:
    return {
        "version": config.version,
        "distanceThresholdCm": float(config.distance_threshold_cm),
        "servoOpenTimeSec": config.servo_open_time_sec,
        "heartbeatIntervalSec": config.heartbeat_interval_sec,
        "buzzerEnabled": config.buzzer_enabled,
        "lcdEnabled": config.lcd_enabled,
        "updatedAt": datetime.now().isoformat(),
    }


def _publish(device: Device, config: DeviceConfig) -> str | None:
    topic = f"{settings.MQTT_BASE_TOPIC}/{device.site_id}/{device.id}/config"
    try:
        info = mqtt_service.publish(topic, config_payload(config), qos=1, retain=True)
        if getattr(info, "rc", 0) != 0:
            return f"MQTT Publish RC={info.rc}"
    except Exception as exc:
        return str(exc)
    return None


def set_enabled(db: Session, code: str, enabled: bool, user_id: int | None) -> DeviceComponent:
    row = db.query(DeviceComponent).filter_by(code=code).first()
    if not row:
        from fastapi import HTTPException
        raise HTTPException(404, f"Không có thiết bị '{code}'.")
    row.enabled = enabled
    publish_error = None
    if code in ("BUZZER", "LCD") and row.device_id:
        device = db.query(Device).filter_by(id=row.device_id).first()
        config = db.query(DeviceConfig).filter_by(device_id=row.device_id).first()
        if device and config:
            if code == "BUZZER":
                config.buzzer_enabled = enabled
            else:
                config.lcd_enabled = enabled
            config.version += 1
            db.flush()
            publish_error = _publish(device, config)
    db.add(AuditLog(
        user_id=user_id,
        action="SET_COMPONENT_ENABLED",
        resource_type="device_components",
        resource_id=code,
        details=f"{row.name}: {'bật' if enabled else 'tắt'}"
        + (f". Chưa gửi được cấu hình tới ESP32: {publish_error}" if publish_error else ""),
    ))
    db.commit()
    db.refresh(row)
    invalidate()
    if publish_error:
        logger.error("Không gửi được cấu hình %s: %s", code, publish_error)
    return row
