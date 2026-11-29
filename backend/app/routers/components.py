from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.dependencies import require_role
from app.database import get_db
from app.models.enums import UserRole
from app.models.device import DeviceComponent
from app.models.user import User
from app.services.component_service import set_enabled

router = APIRouter(prefix="/components", tags=["System devices"])


class ComponentOut(BaseModel):
    code: str
    device_id: str | None
    name: str
    kind: str
    role: str
    place: str
    connection: str
    enabled: bool

    model_config = ConfigDict(from_attributes=True)


class ComponentToggle(BaseModel):
    enabled: bool


@router.get("", response_model=list[ComponentOut], dependencies=[Depends(require_role(UserRole.OPERATOR))])
def list_components(db: Session = Depends(get_db)):
    return db.query(DeviceComponent).order_by(DeviceComponent.code).all()


@router.patch("/{code}", response_model=ComponentOut)
def toggle_component(
    code: str,
    payload: ComponentToggle,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
):
    return set_enabled(db, code, payload.enabled, current_user.id)
