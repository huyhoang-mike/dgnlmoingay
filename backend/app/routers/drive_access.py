"""Admin operations for checking, retrying, and revoking Drive access."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import get_db
from app.models.drive_permission import DrivePermission
from app.models.payment_order import PaymentOrder
from app.models.user import User
from app.services.drive_access import (
    revoke_course_drive_access,
    sync_course_drive_access,
)

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/users/{student_id}/courses/{course_id}")
async def get_drive_access_status(
    student_id: int,
    course_id: str,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Inspect per-folder sync ownership and paid course entitlements."""
    user_result = await db.execute(select(User.id).where(User.id == student_id))
    if user_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Student not found")

    permission_result = await db.execute(
        select(DrivePermission)
        .where(
            DrivePermission.user_id == student_id,
            DrivePermission.course_id == course_id,
        )
        .order_by(DrivePermission.folder_id.asc())
    )
    order_result = await db.execute(
        select(PaymentOrder)
        .where(
            PaymentOrder.user_id == student_id,
            PaymentOrder.course_id == course_id,
        )
        .order_by(PaymentOrder.created_at.asc())
    )
    return {
        "student_id": student_id,
        "course_id": course_id,
        "permissions": [
            {
                "folder_id": permission.folder_id,
                "permission_id": permission.permission_id,
                "app_created": permission.app_created,
                "status": permission.sync_status,
                "error_code": permission.last_error_code,
                "revoked_at": permission.revoked_at,
            }
            for permission in permission_result.scalars().all()
        ],
        "entitlements": [
            {
                "order_id": order.id,
                "order_code": order.order_code,
                "active": order.drive_entitlement_active,
                "status": order.status,
            }
            for order in order_result.scalars().all()
        ],
    }


@router.get("/sync-failures")
async def list_drive_sync_failures(
    limit: int = Query(default=50, ge=1, le=100),
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """List orders whose Drive access needs operator attention."""
    result = await db.execute(
        select(PaymentOrder)
        .where(
            PaymentOrder.drive_sync_status.in_(
                ["pending", "failed", "revoke_pending"]
            )
        )
        .order_by(PaymentOrder.updated_at.asc())
        .limit(limit)
    )
    return [
        {
            "order_code": order.order_code,
            "user_id": order.user_id,
            "course_id": order.course_id,
            "status": order.drive_sync_status,
            "error_code": order.drive_sync_error_code,
        }
        for order in result.scalars().all()
    ]


@router.post("/users/{student_id}/courses/{course_id}/retry")
async def retry_drive_sync(
    student_id: int,
    course_id: str,
    force: bool = Query(default=False),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Retry transient failures; force is an explicit retry after fixing permanent errors."""
    user_result = await db.execute(select(User).where(User.id == student_id))
    student = user_result.scalar_one_or_none()
    if student is None:
        raise HTTPException(status_code=404, detail="Student not found")

    orders_result = await db.execute(
        select(PaymentOrder).where(
            PaymentOrder.user_id == student_id,
            PaymentOrder.course_id == course_id,
            PaymentOrder.status == "paid",
            PaymentOrder.drive_entitlement_active.is_(True),
        )
    )
    active_orders = list(orders_result.scalars().all())
    if active_orders:
        status = await sync_course_drive_access(
            student_id,
            student.email,
            course_id,
            db,
            force=force,
        )
        logger.info(
            "drive_sync_retry actor_id=%s target_id=%s course_id=%s force=%s",
            admin.id,
            student_id,
            course_id,
            force,
        )
        return {"course_id": course_id, "status": status}

    result = await revoke_course_drive_access(
        student_id,
        course_id,
        db,
        force=force,
    )
    logger.info(
        "drive_revoke_retry actor_id=%s target_id=%s course_id=%s",
        admin.id,
        student_id,
        course_id,
    )
    return {"course_id": course_id, **result}


@router.delete("/users/{student_id}/courses/{course_id}/entitlements/{order_id}")
async def revoke_drive_entitlement(
    student_id: int,
    course_id: str,
    order_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Deactivate one paid entitlement and revoke only when no others remain."""
    result = await db.execute(
        select(PaymentOrder)
        .where(
            PaymentOrder.id == order_id,
            PaymentOrder.user_id == student_id,
            PaymentOrder.course_id == course_id,
            PaymentOrder.status == "paid",
        )
        .with_for_update()
    )
    order = result.scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="Paid course entitlement not found")

    order.drive_entitlement_active = False
    await db.flush()
    outcome = await revoke_course_drive_access(student_id, course_id, db)
    logger.info(
        "drive_entitlement_revoked actor_id=%s target_id=%s course_id=%s order_id=%s",
        admin.id,
        student_id,
        course_id,
        order_id,
    )
    return {"course_id": course_id, "order_id": order_id, **outcome}
