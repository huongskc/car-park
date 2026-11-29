import re
from datetime import datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.core.dependencies import require_role
from app.models.device import Device, DeviceComponent
from app.models.slot import Slot
from app.models.session import ParkingSession
from app.models.telemetry import TelemetryLog
from app.models.audit import AuditLog
from app.models.enums import SlotStatus, SessionStatus, UserRole
from app.models.user import User
from app.schemas.slot_schema import SlotCreate, SlotRemoveResult, SlotSensorAssign, SlotStatusUpdate, SlotOut
from app.schemas.telemetry_schema import TelemetryLogOut

SLOT_CODE = re.compile(r"^[A-Z0-9_-]{3,20}$")
OPEN_SESSION_STATES = (
    SessionStatus.ENTRY_PENDING, SessionStatus.ENTRY_ACKED_WAITING_PASS,
    SessionStatus.ACTIVE, SessionStatus.EXIT_READY, SessionStatus.PENDING_REVIEW,
    SessionStatus.PAID_WAITING_EXIT, SessionStatus.EXIT_ACKED_WAITING_PASS,
)

router = APIRouter(
    prefix="/slots",
    tags=["Slots Management"],
)


@router.get(
    "",
    response_model=list[SlotOut],
    summary="Xem danh sách ô đỗ xe và trạng thái realtime (VIEWER, OPERATOR, ADMIN)",
)
def list_slots(
    skip: int = Query(default=0, ge=0, description="Số lượng bản ghi bỏ qua"),
    limit: int = Query(default=50, ge=1, le=100, description="Số lượng bản ghi tối đa"),
    site_id: Optional[str] = Query(default=None, description="Lọc theo mã khu vực bãi đỗ"),
    slot_status: Optional[SlotStatus] = Query(default=None, alias="status", description="Lọc theo trạng thái ô đỗ"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.VIEWER)),
) -> list[SlotOut]:
    """
    Endpoint tra cứu danh sách ô đỗ xe:
    - Quyền truy cập: Toàn bộ người dùng đã đăng nhập (VIEWER, OPERATOR, ADMIN).
    - Hỗ trợ phân trang qua `skip` và `limit`.
    - Hỗ trợ lọc theo `site_id` hoặc trạng thái `status` (EMPTY, OCCUPIED, RESERVED, MAINTENANCE).
    - Trả về thông tin trạng thái và khoảng cách đo được gần nhất từ cảm biến siêu âm.
    """
    query = db.query(Slot).filter(Slot.is_active.is_(True))

    if site_id:
        query = query.filter(Slot.site_id == site_id)

    if slot_status is not None:
        query = query.filter(Slot.status == slot_status)

    return query.order_by(Slot.id.asc()).offset(skip).limit(limit).all()


def _open_session(db: Session, slot_id: str) -> ParkingSession | None:
    return (
        db.query(ParkingSession)
        .filter(
            ParkingSession.slot_id == slot_id,
            ParkingSession.status.in_(OPEN_SESSION_STATES),
        )
        .with_for_update()
        .first()
    )


def _broadcast_slot(slot: Slot) -> None:
    from app.services.websocket_manager import websocket_manager
    websocket_manager.broadcast_sync("SLOT_STATUS_CHANGED", {
        "slot_id": slot.id,
        "status": slot.status.value,
        "last_distance_cm": float(slot.last_distance_cm) if slot.last_distance_cm is not None else None,
    })


@router.post(
    "",
    response_model=SlotOut,
    status_code=status.HTTP_201_CREATED,
    summary="Thêm ô đỗ chưa gắn cảm biến (ADMIN)",
)
def create_slot(
    payload: SlotCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
) -> SlotOut:
    slot_id = payload.id.strip().upper()
    if not SLOT_CODE.match(slot_id):
        raise HTTPException(status_code=400, detail="Mã ô chỉ gồm chữ, số, gạch dưới hoặc gạch ngang, từ 3 đến 20 ký tự.")
    if db.query(Slot.id).filter(Slot.id == slot_id).first():
        raise HTTPException(status_code=409, detail=f"Mã ô '{slot_id}' đã tồn tại.")
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Cần nhập tên ô.")
    slot = Slot(
        id=slot_id,
        name=name,
        site_id=payload.site_id.strip() or "PTIT_ZONE_1",
        device_id=None,
        is_active=True,
        status=SlotStatus.EMPTY,
    )
    db.add(slot)
    db.add(AuditLog(
        user_id=current_user.id,
        action="CREATE_SLOT",
        resource_type="slots",
        resource_id=slot.id,
        details=f"Thêm ô đỗ '{slot.id}' ({slot.name}) tại {slot.site_id}, chưa gắn cảm biến.",
    ))
    db.commit()
    db.refresh(slot)
    _broadcast_slot(slot)
    return slot


@router.delete(
    "/{slot_id}",
    response_model=SlotRemoveResult,
    summary="Xóa ô chưa dùng hoặc ngừng dùng ô đã có lịch sử (ADMIN)",
)
def remove_slot(
    slot_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
) -> SlotRemoveResult:
    slot = db.query(Slot).filter(Slot.id == slot_id, Slot.is_active.is_(True)).with_for_update().first()
    if not slot:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy ô đỗ '{slot_id}'.")
    open_session = _open_session(db, slot.id)
    if open_session:
        raise HTTPException(
            status_code=409,
            detail=f"Ô '{slot.id}' đang có lượt gửi {open_session.session_code}. Kết thúc lượt trước khi xóa.",
        )
    if slot.device_id:
        raise HTTPException(
            status_code=409,
            detail=f"Ô '{slot.id}' đang giữ cảm biến của {slot.device_id}. Thu hồi cảm biến trước khi xóa.",
        )
    used = db.query(ParkingSession.id).filter(ParkingSession.slot_id == slot.id).first()
    if used:
        slot.is_active = False
        db.add(AuditLog(
            user_id=current_user.id,
            action="RETIRE_SLOT",
            resource_type="slots",
            resource_id=slot.id,
            details=f"Ngừng dùng ô '{slot.id}'. Lịch sử lượt gửi được giữ.",
        ))
        db.commit()
        return SlotRemoveResult(id=slot.id, removed=False, retired=True)
    db.add(AuditLog(
        user_id=current_user.id,
        action="DELETE_SLOT",
        resource_type="slots",
        resource_id=slot.id,
        details=f"Xóa ô '{slot.id}' chưa có lượt gửi.",
    ))
    db.delete(slot)
    db.commit()
    return SlotRemoveResult(id=slot_id, removed=True, retired=False)


@router.post(
    "/{slot_id}/sensor",
    response_model=SlotOut,
    summary="Cấp cảm biến đang chưa gắn cho ô này (ADMIN)",
)
def assign_slot_sensor(
    slot_id: str,
    payload: SlotSensorAssign,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
) -> SlotOut:
    slot = db.query(Slot).filter(Slot.id == slot_id, Slot.is_active.is_(True)).with_for_update().first()
    if not slot:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy ô đỗ '{slot_id}'.")
    code = (payload.component_code or "").strip()
    sensor = None
    if code:
        sensor = db.query(DeviceComponent).filter_by(code=code).first()
        if not sensor or sensor.kind != "Cảm biến":
            raise HTTPException(status_code=404, detail=f"Không có cảm biến '{code}'.")
        if not sensor.device_id:
            raise HTTPException(status_code=400, detail=f"Cảm biến '{sensor.name}' chưa gắn với node ESP32.")
        device = db.query(Device).filter(Device.id == sensor.device_id).first()
    else:
        device_id = (payload.device_id or "").strip()
        if not device_id:
            raise HTTPException(status_code=400, detail="Cần chọn cảm biến.")
        device = db.query(Device).filter(Device.id == device_id).first()
        if device:
            sensor = (
                db.query(DeviceComponent)
                .filter(DeviceComponent.device_id == device.id, DeviceComponent.kind == "Cảm biến")
                .order_by(DeviceComponent.code)
                .first()
            )
    if not device:
        raise HTTPException(status_code=404, detail="Không tìm thấy node ESP32 của cảm biến.")
    if device.site_id != slot.site_id:
        raise HTTPException(status_code=400, detail="Cảm biến và ô đỗ không cùng khu vực.")
    if slot.device_id and slot.device_id != device.id:
        raise HTTPException(status_code=409, detail=f"Ô '{slot.id}' đang gắn thiết bị '{slot.device_id}'.")
    open_on_target = _open_session(db, slot.id)
    if open_on_target:
        raise HTTPException(
            status_code=409,
            detail=f"Ô '{slot.id}' đang có lượt gửi {open_on_target.session_code}.",
        )
    holder = (
        db.query(Slot)
        .filter(Slot.device_id == device.id, Slot.id != slot.id)
        .with_for_update()
        .first()
    )
    if holder:
        raise HTTPException(
            status_code=409,
            detail=f"Cảm biến đang gắn ở ô '{holder.id}'. Thu hồi trước khi cấp sang ô khác.",
        )
    if slot.device_id == device.id:
        return slot
    slot.device_id = device.id
    slot.last_distance_cm = None
    slot.last_valid_sample_at = None
    if slot.status != SlotStatus.MAINTENANCE:
        slot.status = SlotStatus.UNKNOWN
    if sensor:
        sensor.role = f"Đo khoảng cách ô {slot.id}"[:150]
    db.add(AuditLog(
        user_id=current_user.id,
        action="ASSIGN_SLOT_SENSOR",
        resource_type="slots",
        resource_id=slot.id,
        details=f"Cấp cảm biến {sensor.name if sensor else device.id} ({device.id}) cho ô '{slot.id}'.",
    ))
    db.commit()
    db.refresh(slot)
    _broadcast_slot(slot)
    return slot


@router.delete(
    "/{slot_id}/sensor",
    response_model=SlotOut,
    summary="Thu hồi cảm biến khỏi ô này (ADMIN)",
)
def release_slot_sensor(
    slot_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
) -> SlotOut:
    slot = db.query(Slot).filter(Slot.id == slot_id, Slot.is_active.is_(True)).with_for_update().first()
    if not slot:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy ô đỗ '{slot_id}'.")
    if not slot.device_id:
        raise HTTPException(status_code=409, detail=f"Ô '{slot.id}' không giữ cảm biến.")
    open_session = _open_session(db, slot.id)
    if open_session:
        raise HTTPException(
            status_code=409,
            detail=f"Ô '{slot.id}' đang có lượt gửi {open_session.session_code}. Kết thúc lượt trước khi thu hồi cảm biến.",
        )
    device_id = slot.device_id
    slot.device_id = None
    slot.last_distance_cm = None
    slot.last_valid_sample_at = None
    if slot.status != SlotStatus.MAINTENANCE:
        slot.status = SlotStatus.EMPTY
    sensors = (
        db.query(DeviceComponent)
        .filter(DeviceComponent.device_id == device_id, DeviceComponent.kind == "Cảm biến")
        .all()
    )
    for sensor in sensors:
        sensor.role = "Chưa cấp cho ô đỗ nào"
    db.add(AuditLog(
        user_id=current_user.id,
        action="RELEASE_SLOT_SENSOR",
        resource_type="slots",
        resource_id=slot.id,
        details=f"Thu hồi cảm biến {device_id} khỏi ô '{slot.id}'.",
    ))
    db.commit()
    db.refresh(slot)
    _broadcast_slot(slot)
    return slot


@router.patch(
    "/{slot_id}/status",
    response_model=SlotOut,
    summary="Cập nhật trạng thái ô đỗ (OPERATOR & ADMIN)",
)
def update_slot_status(
    slot_id: str,
    payload: SlotStatusUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.OPERATOR)),
) -> SlotOut:
    """
    Endpoint cập nhật thủ công trạng thái ô đỗ:
    - Quyền truy cập: Chỉ OPERATOR và ADMIN.
    - Cho phép chuyển đổi trạng thái (ví dụ: chuyển sang MAINTENANCE khi cảm biến hỏng hoặc RESERVED khi bảo lưu).
    """
    if len(payload.reason.strip()) < 3:
        raise HTTPException(status_code=400, detail="Cần nhập lý do kiểm tra thực tế.")
    slot = db.query(Slot).filter(Slot.id == slot_id).with_for_update().first()
    if not slot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Không tìm thấy ô đỗ có mã ID '{slot_id}'.",
        )

    active_session = (
        db.query(ParkingSession)
        .filter(
            ParkingSession.slot_id == slot_id,
            ParkingSession.status.in_([
                SessionStatus.ENTRY_PENDING, SessionStatus.ENTRY_ACKED_WAITING_PASS,
                SessionStatus.ACTIVE,
                SessionStatus.EXIT_READY, SessionStatus.PENDING_REVIEW,
                SessionStatus.PAID_WAITING_EXIT, SessionStatus.EXIT_ACKED_WAITING_PASS,
            ]),
        )
        .with_for_update()
        .first()
    )
    if active_session and payload.status != SlotStatus.OCCUPIED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Không thể cập nhật ô đỗ '{slot_id}' sang {payload.status.value} vì đang có phiên gửi xe chưa kết thúc "
                f"(Phiên #{active_session.session_code}, trạng thái: {active_session.status.value}). "
                "Cần xác nhận xe qua cổng ra hoặc hủy phiên trước khi đổi trạng thái ô."
            ),
        )

    old_status = slot.status
    slot.status = payload.status

    # Ghi nhận vết kiểm toán
    audit = AuditLog(
        user_id=current_user.id,
        action="UPDATE_SLOT_STATUS",
        resource_type="slots",
        resource_id=slot.id,
        details=f"Cập nhật trạng thái ô đỗ '{slot.id}' từ {old_status.value} sang {payload.status.value}. Lý do: {payload.reason.strip()}",
    )
    db.add(audit)

    db.commit()
    db.refresh(slot)

    if old_status != slot.status:
        from app.services.websocket_manager import websocket_manager
        websocket_manager.broadcast_sync("SLOT_STATUS_CHANGED", {
            "slot_id": slot.id, "status": slot.status.value,
            "last_distance_cm": float(slot.last_distance_cm) if slot.last_distance_cm is not None else None,
        })

    return slot


@router.get(
    "/{slot_id}/telemetry",
    response_model=list[TelemetryLogOut],
    summary="Xem lịch sử đo lường cảm biến siêu âm theo ô đỗ (VIEWER, OPERATOR, ADMIN)",
)
def get_slot_telemetry(
    slot_id: str,
    limit: int = Query(default=40, ge=1, le=500, description="Số lượng bản ghi tối đa"),
    minutes: Optional[int] = Query(default=None, ge=1, le=1440, description="Lọc dữ liệu trong N phút gần nhất"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.VIEWER)),
) -> list[TelemetryLogOut]:
    """
    Endpoint tra cứu lịch sử đo khoảng cách cảm biến siêu âm của một ô đỗ:
    - Quyền truy cập: VIEWER, OPERATOR, ADMIN.
    - Kiểm tra ô đỗ tồn tại trong hệ thống (trả về 404 nếu không tìm thấy).
    - Lấy N bản ghi mới nhất và trả về theo thứ tự thời gian tăng dần (sampled_at.asc())
      giúp Frontend dễ dàng vẽ đồ thị Sparkline trực tiếp.
    """
    slot = db.query(Slot).filter(Slot.id == slot_id).first()
    if not slot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Không tìm thấy ô đỗ có mã ID '{slot_id}'.",
        )

    query = db.query(TelemetryLog).filter(TelemetryLog.slot_id == slot_id)
    if minutes is not None:
        cutoff = datetime.now() - timedelta(minutes=minutes)
        query = query.filter(TelemetryLog.sampled_at >= cutoff)

    records = (
        query.order_by(TelemetryLog.sampled_at.desc(), TelemetryLog.id.desc())
        .limit(limit)
        .all()
    )
    records.reverse()
    return records
