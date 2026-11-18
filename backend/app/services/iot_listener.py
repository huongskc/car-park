import logging
import math
import secrets
from datetime import datetime, timedelta
from typing import Any, Callable, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.enums import DeviceStatus, SlotStatus, AlertType, AlertSeverity, AlertStatus, SessionStatus
from app.models.device import Device, DeviceComponent, DeviceConfig
from app.models.slot import Slot
from app.models.card import Card
from app.models.session import ParkingSession
from app.models.telemetry import TelemetryLog
from app.models.alert import Alert
from app.services.mqtt_service import mqtt_service, MQTTService
from app.services.websocket_manager import websocket_manager

logger = logging.getLogger("smart_parking.iot_listener")


def parse_topic_info(topic: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Bóc tách thông tin định danh từ topic MQTT.
    Hỗ trợ cả 2 định dạng:
    1. Chuẩn phân vùng 3 cấp: parking/{site_id}/{device_id}/{msg_type...}
       Ví dụ: parking/PTIT_ZONE_1/ESP32_GATE_01/telemetry -> ("PTIT_ZONE_1", "ESP32_GATE_01", "telemetry")
       Ví dụ: parking/PTIT_ZONE_1/ESP32_GATE_01/events/rfid -> ("PTIT_ZONE_1", "ESP32_GATE_01", "events/rfid")
    2. Rút gọn 2 cấp: parking/{device_id}/{msg_type...} hoặc parking/devices/{device_id}/{msg_type...}
       Ví dụ: parking/ESP32_GATE_01/status -> (None, "ESP32_GATE_01", "status")
       Ví dụ: parking/ESP32_GATE_01/events/rfid -> (None, "ESP32_GATE_01", "events/rfid")
       Ví dụ: parking/devices/ESP32_GATE_01/status -> (None, "ESP32_GATE_01", "status")
    """
    parts = topic.strip("/").split("/")
    if len(parts) < 3:
        return None, None, None

    # parking/devices/{device_id}/...
    if parts[1] == "devices" and len(parts) >= 4:
        device_id = parts[2]
        msg_type = "/".join(parts[3:])
        return None, device_id, msg_type

    # parking/{device_id}/events/{event_type} (Chuẩn 2 cấp có namespace 'events')
    if len(parts) == 4 and parts[0] == settings.MQTT_BASE_TOPIC and parts[2] == "events":
        device_id = parts[1]
        msg_type = f"events/{parts[3]}"
        return None, device_id, msg_type

    # parking/{site_id}/{device_id}/events/{event_type} (Chuẩn 3 cấp có namespace 'events')
    if len(parts) == 5 and parts[0] == settings.MQTT_BASE_TOPIC and parts[3] == "events":
        site_id = parts[1]
        device_id = parts[2]
        msg_type = f"events/{parts[4]}"
        return site_id, device_id, msg_type

    # parking/{site_id}/{device_id}/{msg_type} (Chuẩn 3 cấp thông thường)
    if len(parts) >= 4 and parts[0] == settings.MQTT_BASE_TOPIC:
        site_id = parts[1]
        device_id = parts[2]
        msg_type = "/".join(parts[3:])
        return site_id, device_id, msg_type

    # parking/{device_id}/{msg_type} (Chuẩn 2 cấp thông thường: status, telemetry, ack...)
    if len(parts) == 3 and parts[0] == settings.MQTT_BASE_TOPIC:
        device_id = parts[1]
        msg_type = parts[2]
        return None, device_id, msg_type

    return None, None, None


class IoTListener:
    """
    Engine lắng nghe và đồng bộ dữ liệu IoT thời gian thực từ Mosquitto Broker vào MySQL.
    Xử lý:
    - Nhịp tim / Trạng thái thiết bị (Heartbeat / Status)
    - Đo đạc cảm biến siêu âm & trạng thái ô đỗ (Telemetry & Slots)
    - Sự kiện quẹt thẻ RFID tại Barrier (RFID Events)
    - Tự động phát hiện vi phạm và sinh Cảnh báo (Alerts)
    """

    def __init__(self) -> None:
        self._rfid_hooks: list[Callable[[str, dict, Session], None]] = []

    def register_rfid_hook(self, hook: Callable[[str, dict, Session], None]) -> None:
        """Đăng ký hook mở rộng xử lý sự kiện quẹt thẻ (kết nối Core Engine ở Milestone 5)."""
        if hook not in self._rfid_hooks:
            self._rfid_hooks.append(hook)

    def _verify_device_token(self, db: Session, device: Device, payload: dict, topic: str) -> bool:
        """
        Xác thực mật mã Token của thiết bị trong payload bản tin MQTT.
        Bảo đảm chống giả mạo danh tính thiết bị và tấn công Timing Attack.
        """
        provided_token = payload.get("token") or payload.get("authToken") or payload.get("auth_token")
        if not provided_token or not secrets.compare_digest(str(provided_token), str(device.auth_token)):
            alert_msg = (
                f"Cảnh báo an ninh: Phát hiện bản tin giả mạo hoặc Token không hợp lệ từ thiết bị '{device.id}' "
                f"trên topic '{topic}'."
            )
            # Chống Alert Flooding / DoS: chỉ tạo mới nếu chưa có cảnh báo SYSTEM_ERROR chưa xử lý
            existing_alert = (
                db.query(Alert)
                .filter(
                    Alert.device_id == device.id,
                    Alert.alert_type == AlertType.SYSTEM_ERROR,
                    Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
                )
                .first()
            )
            if not existing_alert:
                alert = Alert(
                    alert_type=AlertType.SYSTEM_ERROR,
                    severity=AlertSeverity.CRITICAL,
                    message=alert_msg,
                    device_id=device.id,
                    status=AlertStatus.NEW,
                )
                db.add(alert)
                db.commit()
            logger.error(f"[IoT Listener] {alert_msg}")
            return False
        return True

    def _verify_device_message(self, db: Session, device: Device, payload: dict, topic: str) -> bool:
        """Check the topic partition and device token for every inbound message."""
        topic_site_id, topic_device_id, _ = parse_topic_info(topic)
        if topic_device_id != device.id:
            logger.warning("[IoT Listener] Topic device does not match: %s", topic)
            return False
        if topic_site_id and topic_site_id != device.site_id:
            alert_msg = (
                f"Cảnh báo sai phân vùng: Bản tin trên topic '{topic}' mang site '{topic_site_id}', "
                f"khác với phân vùng đăng ký của thiết bị '{device.site_id}'."
            )
            existing_alert = (
                db.query(Alert)
                .filter(
                    Alert.device_id == device.id,
                    Alert.alert_type == AlertType.SYSTEM_ERROR,
                    Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
                )
                .first()
            )
            if not existing_alert:
                db.add(Alert(
                    alert_type=AlertType.SYSTEM_ERROR,
                    severity=AlertSeverity.WARNING,
                    message=alert_msg,
                    device_id=device.id,
                    status=AlertStatus.NEW,
                ))
                db.commit()
            logger.warning("[IoT Listener] %s", alert_msg)
            return False
        return self._verify_device_token(db, device, payload, topic)

    def _resolve_device_offline_alerts(self, db: Session, device_id: str) -> None:
        """Tự động chuyển các cảnh báo DEVICE_OFFLINE của thiết bị sang RESOLVED khi thiết bị online trở lại."""
        stale_offline_alerts = (
            db.query(Alert)
            .filter(
                Alert.device_id == device_id,
                Alert.alert_type == AlertType.DEVICE_OFFLINE,
                Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
            )
            .all()
        )
        for al in stale_offline_alerts:
            al.status = AlertStatus.RESOLVED
            al.resolved_at = func.now()

    # ----------------------------------------------------
    # 1. XỬ LÝ BẢN TIN TRẠNG THÁI & NHỊP TIM (HEARTBEAT)
    # ----------------------------------------------------
    def handle_status(self, topic: str, payload: Any) -> None:
        """
        Tiếp nhận bản tin nhịp tim (Heartbeat) và thông tin phần mềm vi điều khiển.
        Cập nhật: last_heartbeat_at, is_online, fw_version, ip_address.
        """
        _, device_id, _ = parse_topic_info(topic)
        if not device_id:
            logger.warning(f"[IoT Listener] Không thể xác định device_id từ topic: {topic}")
            return

        if not isinstance(payload, dict):
            logger.warning("[IoT Listener] Payload status không phải JSON dict")
            return

        db: Session = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == device_id).first()
            if not device:
                logger.warning(f"[IoT Listener] Nhận status từ thiết bị chưa đăng ký: '{device_id}'")
                return

            # Toàn bộ bản tin status (bao gồm Heartbeat online và LWT offline) BẮT BUỘC phải có Token hợp lệ
            # nhằm ngăn chặn kẻ tấn công publish bản tin giả mạo đánh dấu thiết bị offline.
            if not self._verify_device_message(db, device, payload, topic):
                return

            if device.status != DeviceStatus.ACTIVATED:
                logger.warning("[IoT Listener] Bỏ qua status từ thiết bị '%s' ở trạng thái %s",
                               device.id, device.status.value)
                return

            raw_status = payload.get("status")
            is_offline = isinstance(raw_status, str) and raw_status.lower() == "offline"

            if is_offline:
                device.is_online = False
                db.commit()
                logger.info(f"[IoT Listener] Đã tiếp nhận LWT/Status Offline hợp lệ cho thiết bị '{device_id}' (online=False)")
                return

            device.last_heartbeat_at = func.now()
            if device.status == DeviceStatus.ACTIVATED:
                device.is_online = True
                self._resolve_device_offline_alerts(db, device.id)
            elif device.status in [DeviceStatus.MAINTENANCE, DeviceStatus.SUSPENDED, DeviceStatus.DECOMMISSIONED]:
                device.is_online = False
                logger.info(
                    f"[IoT Listener] Thiết bị '{device_id}' đang ở trạng thái {device.status.value}, "
                    f"ghi nhận nhịp tim nhưng giữ trạng thái offline (is_online=False)."
                )
            else:
                device.is_online = False

            if "fwVersion" in payload:
                device.fw_version = payload["fwVersion"]
            elif "fw_version" in payload:
                device.fw_version = payload["fw_version"]

            if "ipAddress" in payload:
                device.ip_address = payload["ipAddress"]
            elif "ip_address" in payload:
                device.ip_address = payload["ip_address"]

            db.commit()
            logger.info(f"[IoT Listener] Đã cập nhật Heartbeat cho thiết bị '{device_id}' (online={device.is_online})")
        except Exception as e:
            db.rollback()
            logger.error(f"[IoT Listener] Lỗi cập nhật status cho '{device_id}': {e}", exc_info=True)
        finally:
            db.close()

    # ----------------------------------------------------
    # 2. XỬ LÝ BẢN TIN TELEMETRY CẢM BIẾN & ĐỒNG BỘ Ô ĐỖ
    # ----------------------------------------------------
    def handle_telemetry(self, topic: str, payload: Any) -> None:
        """
        Tiếp nhận bản tin đo khoảng cách từ cảm biến siêu âm.
        Quy trình:
        1. Kiểm tra trạng thái vòng đời thiết bị: Bắt buộc ACTIVATED.
        2. So khớp khoảng cách với ngưỡng cấu hình (distance_threshold_cm).
        3. Lưu bản ghi vào bảng telemetry_logs.
        4. Đồng bộ trạng thái ô đỗ (EMPTY <-> OCCUPIED).
        5. Bảo lưu trạng thái nếu ô đang bảo trì (MAINTENANCE) và sinh cảnh báo nếu có xe đỗ trái phép.
        """
        topic_site_id, device_id, _ = parse_topic_info(topic)
        if not device_id:
            logger.warning(f"[IoT Listener] Không thể xác định device_id từ topic: {topic}")
            return

        if not isinstance(payload, dict):
            logger.warning("[IoT Listener] Payload telemetry không phải JSON dict")
            return

        slot_id = payload.get("slotId", payload.get("slot_id"))
        raw_distance = payload.get("distanceCm", payload.get("distance_cm"))
        if slot_id is None or raw_distance is None:
            logger.warning("[IoT Listener] Bản tin telemetry thiếu slotId hoặc distanceCm")
            return

        try:
            distance_cm = round(float(raw_distance), 2)
        except (ValueError, TypeError):
            logger.warning("[IoT Listener] Giá trị khoảng cách không hợp lệ")
            return

        # Kiểm tra tính hợp lệ của số đo cảm biến (phạm vi vật lý thực tế của cảm biến siêu âm)
        if not math.isfinite(distance_cm) or distance_cm < 0.0 or distance_cm > 1000.0:
            logger.warning(f"[IoT Listener] Khoảng cách cảm biến nằm ngoài phạm vi vật lý hợp lệ (0-1000cm): {distance_cm} cm.")
            return
        if distance_cm <= 2.0:
            logger.warning("[IoT Listener] Bỏ qua số đo cảm biến không đáng tin cậy: %s cm", distance_cm)
            return

        db: Session = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == device_id).first()
            if not device:
                logger.warning(f"[IoT Listener] Bỏ qua telemetry từ thiết bị chưa đăng ký: '{device_id}'")
                return

            if not self._verify_device_message(db, device, payload, topic):
                return

            # Kiểm soát vòng đời thiết bị nghiêm ngặt (Grill-Me đã chốt)
            from app.services.component_service import component_enabled
            if not component_enabled(db, "SRF05"):
                logger.info("[IoT Listener] Bỏ mẫu khoảng cách vì HY-SRF05 đang tắt")
                return

            if device.status != DeviceStatus.ACTIVATED:
                alert_msg = (
                    f"Thiết bị '{device.id}' gửi bản tin Telemetry khi chưa kích hoạt vận hành "
                    f"(Trạng thái hiện tại: {device.status.value})."
                )
                alert = Alert(
                    alert_type=AlertType.SYSTEM_ERROR,
                    severity=AlertSeverity.WARNING,
                    message=alert_msg,
                    device_id=device.id,
                    status=AlertStatus.NEW,
                )
                db.add(alert)
                db.commit()
                logger.warning(f"[IoT Listener] {alert_msg}")
                return

            # Lấy ngưỡng khoảng cách từ cấu hình thiết bị (hoặc fallback mặc định)
            config = db.query(DeviceConfig).filter(DeviceConfig.device_id == device_id).first()
            threshold = float(config.distance_threshold_cm) if config else settings.DISTANCE_THRESHOLD_CM

            # Xe hiện diện nếu khoảng cách nằm trong khoảng hợp lệ (> 2.0 cm và <= threshold)
            # Khử nhiễu cảm biến siêu âm (HC-SR04 trả về 0.0 cm khi dội âm hoặc đứt tín hiệu)
            SENSOR_MIN_DISTANCE_CM = 2.0
            is_occupied = (SENSOR_MIN_DISTANCE_CM < distance_cm <= threshold)

            # Phân tích mốc thời gian lấy mẫu
            sampled_at_str = payload.get("sampledAt", payload.get("sampled_at"))
            sampled_at = datetime.now()
            if sampled_at_str:
                try:
                    sampled_at = datetime.fromisoformat(str(sampled_at_str).replace("Z", "+00:00"))
                    if sampled_at.tzinfo is not None:
                        sampled_at = sampled_at.astimezone().replace(tzinfo=None)
                except Exception:
                    pass

            # Kiểm tra ô đỗ và quyền sở hữu thiết bị (Slot Ownership Check)
            slot = db.query(Slot).filter(Slot.id == slot_id).with_for_update().first()
            if not slot:
                logger.warning(f"[IoT Listener] Không tìm thấy ô đỗ '{slot_id}' trong CSDL.")
                return

            if not slot.device_id or slot.device_id != device.id:
                alert_msg = (
                    f"Thiết bị '{device.id}' gửi telemetry cho ô đỗ '{slot.id}' "
                    f"nhưng ô này do thiết bị '{slot.device_id or 'Chưa gán'}' quản lý."
                )
                alert = Alert(
                    alert_type=AlertType.SYSTEM_ERROR,
                    severity=AlertSeverity.WARNING,
                    message=alert_msg,
                    device_id=device.id,
                    status=AlertStatus.NEW,
                )
                db.add(alert)
                db.commit()
                logger.warning(f"[IoT Listener] {alert_msg}")
                return

            latest = (db.query(TelemetryLog).filter(TelemetryLog.slot_id == slot.id)
                      .order_by(TelemetryLog.id.desc()).first())
            if sampled_at_str and latest and sampled_at < latest.sampled_at:
                logger.info("[IoT Listener] Bỏ qua telemetry cũ cho ô '%s'", slot.id)
                return
            previous_status = slot.status
            stable = bool(latest and latest.is_occupied == is_occupied
                          and float(latest.distance_cm) > 2.0
                          and latest.sampled_at >= sampled_at - timedelta(seconds=30))

            # 1. Ghi log Telemetry vào bảng telemetry_logs
            telemetry_entry = TelemetryLog(
                device_id=device.id,
                slot_id=str(slot_id),
                distance_cm=distance_cm,
                is_occupied=is_occupied,
                boot_id=payload.get("bootId", payload.get("boot_id")),
                seq=payload.get("seq"),
                sampled_at=sampled_at,
            )
            db.add(telemetry_entry)

            # 2. Cập nhật trạng thái ô đỗ trong bảng slots
            if slot:
                slot.last_distance_cm = distance_cm
                slot.last_valid_sample_at = datetime.now()
                slot.last_updated_at = func.now()

                active_session = db.query(ParkingSession).filter(
                    ParkingSession.slot_id == slot.id,
                    ParkingSession.status.in_([
                        SessionStatus.ENTRY_PENDING, SessionStatus.ENTRY_ACKED_WAITING_PASS,
                        SessionStatus.ACTIVE,
                        SessionStatus.EXIT_READY, SessionStatus.PENDING_REVIEW,
                        SessionStatus.PAID_WAITING_EXIT, SessionStatus.EXIT_ACKED_WAITING_PASS,
                    ]),
                ).with_for_update().first()

                # Kiểm tra trạng thái bảo trì quản trị (Grill-Me đã chốt)
                if active_session:
                    if stable and is_occupied:
                        slot.status = SlotStatus.OCCUPIED
                    elif stable and not is_occupied:
                        slot.status = SlotStatus.RESERVED
                    elif slot.status == SlotStatus.EMPTY:
                        slot.status = SlotStatus.RESERVED
                    if (not is_occupied and active_session.status == SessionStatus.ACTIVE
                            and slot.status == SlotStatus.RESERVED):
                        # Grace period: cho phép xe di chuyển từ cổng vào ô đỗ (mặc định 180s)
                        session_start = active_session.entry_time
                        is_within_grace = False
                        if session_start:
                            elapsed = (datetime.now() - session_start).total_seconds()
                            if elapsed <= settings.ENTRY_GRACE_PERIOD_SEC:
                                is_within_grace = True

                        if session_start and not is_within_grace:
                            existing_alert = (
                                db.query(Alert)
                                .filter(
                                    Alert.session_id == active_session.id,
                                    Alert.alert_type == AlertType.SYSTEM_ERROR,
                                    Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
                                )
                                .first()
                            )
                            if not existing_alert:
                                db.add(Alert(
                                    alert_type=AlertType.SYSTEM_ERROR,
                                    severity=AlertSeverity.WARNING,
                                    message=(
                                        f"Cảm biến đo rỗng ({distance_cm} cm) nhưng ô '{slot.id}' đang có phiên gửi xe "
                                        f"{active_session.status.value} (Mã phiên: {active_session.session_code}) "
                                        f"quá thời gian cho phép đỗ ({settings.ENTRY_GRACE_PERIOD_SEC}s)."
                                    ),
                                    device_id=device.id,
                                    session_id=active_session.id,
                                    status=AlertStatus.NEW,
                                ))
                elif slot.status == SlotStatus.MAINTENANCE:
                    if is_occupied:
                        existing_maint_alert = (
                            db.query(Alert)
                            .filter(
                                Alert.device_id == device.id,
                                Alert.alert_type == AlertType.SYSTEM_ERROR,
                                Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
                            )
                            .all()
                        )
                        has_slot_maint_alert = any(f"'{slot.id}'" in (a.message or "") for a in existing_maint_alert)
                        if not has_slot_maint_alert:
                            maint_alert = Alert(
                                alert_type=AlertType.SYSTEM_ERROR,
                                severity=AlertSeverity.WARNING,
                                message=f"Phát hiện phương tiện đỗ trái phép tại ô đang bảo trì '{slot.id}' (Khoảng cách: {distance_cm} cm).",
                                device_id=device.id,
                                status=AlertStatus.NEW,
                            )
                            db.add(maint_alert)
                            logger.warning(f"[IoT Listener] Vi phạm đỗ xe tại ô bảo trì '{slot.id}'!")
                    # Giữ nguyên trạng thái MAINTENANCE
                else:
                    new_status = SlotStatus.OCCUPIED if is_occupied else SlotStatus.EMPTY
                    if stable and slot.status != new_status:
                        logger.info(f"[IoT Listener] Ô đỗ '{slot.id}' đổi trạng thái: {slot.status.value} -> {new_status.value}")
                        slot.status = new_status

            # Cập nhật mốc nhận tín hiệu của thiết bị
            device.last_heartbeat_at = func.now()
            if device.status == DeviceStatus.ACTIVATED:
                device.is_online = True
                self._resolve_device_offline_alerts(db, device.id)
            elif device.status in [DeviceStatus.MAINTENANCE, DeviceStatus.SUSPENDED, DeviceStatus.DECOMMISSIONED]:
                device.is_online = False
                logger.info(
                    f"[IoT Listener] Thiết bị '{device_id}' đang ở trạng thái {device.status.value}, "
                    f"ghi nhận nhịp tim nhưng giữ trạng thái offline (is_online=False)."
                )
            else:
                device.is_online = False

            db.commit()
            if slot.status != previous_status:
                websocket_manager.broadcast_sync("SLOT_STATUS_CHANGED", {
                    "slot_id": slot.id, "status": slot.status.value,
                    "last_distance_cm": distance_cm,
                })
            logger.debug(f"[IoT Listener] Đã lưu telemetry cho ô '{slot_id}': {distance_cm}cm (occupied={is_occupied})")
        except Exception as e:
            db.rollback()
            logger.error(f"[IoT Listener] Lỗi xử lý telemetry cho '{device_id}': {e}", exc_info=True)
        finally:
            db.close()

    def expire_stale_slots(self, timeout_seconds: int = 30) -> int:
        db = SessionLocal()
        try:
            from app.services.component_service import component_enabled
            sensor_off = not component_enabled(db, "SRF05")
            parent = db.query(DeviceComponent).filter_by(code="SRF05").first() if sensor_off else None
            stale = (db.query(Slot).filter(Slot.status != SlotStatus.MAINTENANCE,
                                            Slot.status != SlotStatus.UNKNOWN,
                                            (Slot.last_valid_sample_at.is_(None) |
                                             (Slot.last_valid_sample_at < datetime.now() - timedelta(seconds=timeout_seconds))))
                     .with_for_update().all())
            if parent and parent.device_id:
                stale = [slot for slot in stale if slot.device_id != parent.device_id]
            for slot in stale:
                slot.status = SlotStatus.UNKNOWN
            db.commit()
            for slot in stale:
                websocket_manager.broadcast_sync("SLOT_STATUS_CHANGED", {
                    "slot_id": slot.id, "status": SlotStatus.UNKNOWN.value,
                })
            return len(stale)
        except Exception:
            db.rollback()
            logger.exception("Không thể đánh dấu ô thiếu telemetry")
            return 0
        finally:
            db.close()

    # ----------------------------------------------------
    # 3. XỬ LÝ SỰ KIỆN QUẸT THẺ RFID TẠI BARRIER
    # ----------------------------------------------------
    def handle_rfid(self, topic: str, payload: Any) -> None:
        """
        Tiếp nhận sự kiện quẹt thẻ RFID từ đầu đọc RC522 gửi qua ESP32.
        Quy trình:
        1. Kiểm tra trạng thái vòng đời thiết bị: Bắt buộc ACTIVATED.
        2. Đối soát thẻ trong CSDL (bảng cards):
           - Không tồn tại hoặc is_active = False -> Sinh cảnh báo UNAUTHORIZED_CARD.
        3. Kích hoạt hook callback xử lý phiên gửi xe (Milestone 5).
        """
        _, device_id, _ = parse_topic_info(topic)
        if not device_id:
            logger.warning(f"[IoT Listener] Không thể xác định device_id từ topic: {topic}")
            return

        if not isinstance(payload, dict):
            logger.warning("[IoT Listener] Payload rfid không phải JSON dict")
            return

        card_uid = payload.get("cardUid", payload.get("card_uid"))
        if not card_uid:
            logger.warning("[IoT Listener] Bản tin RFID thiếu cardUid")
            return

        gate_id = payload.get("gate", payload.get("gate_id", "ENTRY"))

        db: Session = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == device_id).first()
            if not device:
                logger.warning(f"[IoT Listener] Bỏ qua RFID từ thiết bị chưa đăng ký: '{device_id}'")
                return

            # Xác thực token thiết bị chống giả mạo
            if not self._verify_device_message(db, device, payload, topic):
                return

            if device.status != DeviceStatus.ACTIVATED:
                alert_msg = (
                    f"Thiết bị '{device.id}' gửi sự kiện RFID khi chưa kích hoạt vận hành "
                    f"(Trạng thái: {device.status.value})."
                )
                alert = Alert(
                    alert_type=AlertType.SYSTEM_ERROR,
                    severity=AlertSeverity.WARNING,
                    message=alert_msg,
                    device_id=device.id,
                    status=AlertStatus.NEW,
                )
                db.add(alert)
                db.commit()
                logger.warning(f"[IoT Listener] {alert_msg}")
                return

            gate_name = str(gate_id).upper()
            reader = {"GATE_IN": "RFID_IN", "ENTRY": "RFID_IN", "GATE_OUT": "RFID_OUT", "EXIT": "RFID_OUT"}.get(gate_name)
            from app.services.component_service import component_enabled
            if reader and not component_enabled(db, reader):
                logger.info("[IoT Listener] Bỏ thẻ %s vì %s đang tắt", card_uid, reader)
                return

            # Kiểm tra thẻ trong cơ sở dữ liệu
            card = db.query(Card).filter(Card.uid == card_uid).first()
            if not card:
                # Chống Alert Flooding khi giữ thẻ không hợp lệ trước đầu đọc RC522
                existing_alert = (
                    db.query(Alert)
                    .filter(
                        Alert.device_id == device.id,
                        Alert.alert_type == AlertType.UNAUTHORIZED_CARD,
                        Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
                        Alert.message.like(f"%'{card_uid}'%"),
                    )
                    .first()
                )
                if not existing_alert:
                    alert = Alert(
                        alert_type=AlertType.UNAUTHORIZED_CARD,
                        severity=AlertSeverity.WARNING,
                        message=f"Phát hiện quẹt thẻ không hợp lệ (không tồn tại trong CSDL): UID '{card_uid}' tại cổng {gate_id}.",
                        device_id=device.id,
                        status=AlertStatus.NEW,
                    )
                    db.add(alert)
                    db.commit()
                    websocket_manager.broadcast_sync("NEW_ALERT", {
                        "alert_id": alert.id, "message": alert.message,
                        "severity": alert.severity.value,
                    })
                logger.warning(f"[IoT Listener] Cảnh báo: Thẻ '{card_uid}' không tồn tại trong hệ thống!")
                from app.services.feedback_service import send_feedback
                send_feedback(device, str(gate_id), "INVALID_CARD", payload.get("eventId"))
                return

            if not card.is_active:
                # Chống Alert Flooding khi giữ thẻ bị khóa trước đầu đọc RC522
                existing_alert = (
                    db.query(Alert)
                    .filter(
                        Alert.device_id == device.id,
                        Alert.alert_type == AlertType.UNAUTHORIZED_CARD,
                        Alert.status.in_([AlertStatus.NEW, AlertStatus.ACKNOWLEDGED]),
                        Alert.message.like(f"%'{card_uid}'%"),
                    )
                    .first()
                )
                if not existing_alert:
                    alert = Alert(
                        alert_type=AlertType.UNAUTHORIZED_CARD,
                        severity=AlertSeverity.WARNING,
                        message=f"Phát hiện quẹt thẻ đã bị khóa: UID '{card_uid}' (Chủ thẻ: {card.owner_name or 'N/A'}) tại cổng {gate_id}.",
                        device_id=device.id,
                        status=AlertStatus.NEW,
                    )
                    db.add(alert)
                    db.commit()
                    websocket_manager.broadcast_sync("NEW_ALERT", {
                        "alert_id": alert.id, "message": alert.message,
                        "severity": alert.severity.value,
                    })
                logger.warning(f"[IoT Listener] Cảnh báo: Thẻ '{card_uid}' đã bị khóa nhưng vẫn quẹt qua cổng!")
                from app.services.feedback_service import send_feedback
                send_feedback(device, str(gate_id), "INVALID_CARD", payload.get("eventId"))
                return

            logger.info(f"[IoT Listener] Thẻ hợp lệ: UID '{card_uid}' ({card.card_type.value}) tại cổng {gate_id}")

            # Kích hoạt các hook mở rộng cho Milestone 5 (Parking Session & Barrier Engine)
            for hook in self._rfid_hooks:
                try:
                    hook(device.id, payload, db)
                except Exception as hook_err:
                    logger.error(f"[IoT Listener] Lỗi thực thi RFID hook: {hook_err}", exc_info=True)

            device.last_heartbeat_at = func.now()
            if device.status == DeviceStatus.ACTIVATED:
                device.is_online = True
                self._resolve_device_offline_alerts(db, device.id)
            elif device.status in [DeviceStatus.MAINTENANCE, DeviceStatus.SUSPENDED, DeviceStatus.DECOMMISSIONED]:
                device.is_online = False
                logger.info(
                    f"[IoT Listener] Thiết bị '{device_id}' đang ở trạng thái {device.status.value}, "
                    f"ghi nhận nhịp tim nhưng giữ trạng thái offline (is_online=False)."
                )
            else:
                device.is_online = False
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"[IoT Listener] Lỗi xử lý sự kiện RFID cho '{device_id}': {e}", exc_info=True)
        finally:
            db.close()

    # ----------------------------------------------------
    # 4. XỬ LÝ BẢN TIN PHẢN HỒI ACK TỪ VI ĐIỀU KHIỂN ESP32
    # ----------------------------------------------------
    def handle_ack(self, topic: str, payload: Any) -> None:
        """
        Tiếp nhận bản tin ACK phản hồi kết quả thực thi lệnh phần cứng từ ESP32.
        Cập nhật trạng thái lệnh (ACKED / FAILED) và thời điểm acked_at.
        """
        if not isinstance(payload, dict):
            logger.warning("[IoT Listener] Payload ACK không phải JSON dict")
            return

        _, device_id, _ = parse_topic_info(topic)
        if not device_id:
            logger.warning(f"[IoT Listener] Không thể xác định device_id từ topic: {topic}")
            return

        from app.services.command_service import command_service

        db: Session = SessionLocal()
        try:
            device = db.query(Device).filter(Device.id == device_id).first()
            if not device:
                logger.warning(f"[IoT Listener] Bỏ qua ACK từ thiết bị chưa đăng ký: '{device_id}'")
                return

            # Xác thực token thiết bị chống giả mạo
            if not self._verify_device_message(db, device, payload, topic):
                return

            if device.status != DeviceStatus.ACTIVATED:
                logger.warning("[IoT Listener] Bỏ qua ACK từ thiết bị '%s' ở trạng thái %s",
                               device.id, device.status.value)
                return

            command_service.process_ack(payload, db, topic_device_id=device_id)
        except Exception as e:
            db.rollback()
            logger.error(f"[IoT Listener] Lỗi xử lý bản tin ACK: {e}", exc_info=True)
        finally:
            db.close()


# Khởi tạo singleton listener instance
iot_listener = IoTListener()


def setup_iot_listeners(client: MQTTService = mqtt_service) -> None:
    """
    Đăng ký toàn bộ các topic bản tin IoT vào MQTT Service.
    Hỗ trợ cả chuẩn phân vùng 3 cấp và chuẩn rút gọn 2 cấp.
    """
    logger.info("[IoT Listener] Đang đăng ký các router lắng nghe bản tin IoT...")

    # 1. Đăng ký nhận Status / Heartbeat
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/+/status", iot_listener.handle_status)
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/status", iot_listener.handle_status)

    # 2. Đăng ký nhận Telemetry cảm biến khoảng cách
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/+/telemetry", iot_listener.handle_telemetry)
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/telemetry", iot_listener.handle_telemetry)

    # 3. Đăng ký nhận Sự kiện quẹt thẻ RFID
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/+/events/rfid", iot_listener.handle_rfid)
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/events/rfid", iot_listener.handle_rfid)

    # 4. Đăng ký nhận Bản tin phản hồi ACK từ Barrier/ESP32
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/+/ack", iot_listener.handle_ack)
    client.subscribe(f"{settings.MQTT_BASE_TOPIC}/+/ack", iot_listener.handle_ack)

    logger.info("[IoT Listener] Đã đăng ký thành công toàn bộ IoT Listeners vào MQTTService.")
