from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field
from app.models.enums import SlotStatus


class SlotCreate(BaseModel):
    """Schema tạo ô đỗ mới. Ô mới chưa gắn cảm biến."""
    id: str = Field(..., min_length=3, max_length=20, description="Mã ô, ví dụ SLOT_A2")
    name: str = Field(..., min_length=1, max_length=50, description="Tên hiển thị của ô")
    site_id: str = Field(default="PTIT_ZONE_1", min_length=1, max_length=50)


class SlotSensorAssign(BaseModel):
    """Cấp một cảm biến khoảng cách đang có trong hệ thống cho ô này."""
    device_id: Optional[str] = Field(default=None, min_length=1, max_length=50)
    component_code: Optional[str] = Field(default=None, min_length=1, max_length=32)


class SlotRemoveResult(BaseModel):
    id: str
    removed: bool
    retired: bool


class SlotStatusUpdate(BaseModel):
    """Schema cập nhật trạng thái ô đỗ (bảo trì, đặt trước, v.v.)."""
    status: SlotStatus = Field(..., description="Trạng thái mới của ô đỗ (EMPTY, OCCUPIED, RESERVED, MAINTENANCE)")
    reason: str = Field(..., min_length=3, max_length=255, description="Lý do sau khi kiểm tra ô thực tế")


class SlotOut(BaseModel):
    """Schema trả về thông tin chi tiết ô đỗ xe."""
    id: str
    name: str
    site_id: str
    device_id: Optional[str] = None
    is_active: bool = True
    status: SlotStatus
    last_distance_cm: Optional[float] = None
    last_updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


__all__ = [
    "SlotCreate",
    "SlotSensorAssign",
    "SlotRemoveResult",
    "SlotStatusUpdate",
    "SlotOut",
]
