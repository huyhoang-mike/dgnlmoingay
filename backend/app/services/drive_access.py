"""Enrollment-aware persistence and synchronization for Google Drive access."""

import json
from datetime import datetime, timezone
from json import JSONDecodeError

from fastapi.concurrency import run_in_threadpool
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.drive_permission import DrivePermission
from app.models.payment_order import PaymentOrder
from app.models.user import User
from app.services.google_drive import (
    DriveIntegrationError,
    PermissionResult,
    delete_folder_permission,
    grant_folder_permission,
)


_email_adapter = TypeAdapter(EmailStr)
_ACTIVE_ORDER_STATUSES = ("paid",)
_COMPLETE_PERMISSION_STATUSES = {"synced", "preexisting"}


def _course_folder_ids(course_id: str) -> list[str]:
    mapping_value = settings.GOOGLE_DRIVE_COURSE_FOLDERS.strip()
    if mapping_value:
        try:
            mapping = json.loads(mapping_value)
        except JSONDecodeError:
            raise DriveIntegrationError("drive_course_mapping_invalid", False) from None
        if not isinstance(mapping, dict):
            raise DriveIntegrationError("drive_course_mapping_invalid", False)
        folder_ids = mapping.get(course_id)
    elif settings.GOOGLE_DRIVE_COURSE_FOLDER_ID.strip():
        if course_id != settings.GOOGLE_DRIVE_DEFAULT_COURSE_ID:
            raise DriveIntegrationError("drive_course_not_configured", False)
        folder_ids = [settings.GOOGLE_DRIVE_COURSE_FOLDER_ID.strip()]
    else:
        raise DriveIntegrationError("drive_course_not_configured", False)

    if (
        not isinstance(folder_ids, list)
        or not folder_ids
        or any(not isinstance(folder_id, str) or not folder_id.strip() for folder_id in folder_ids)
    ):
        raise DriveIntegrationError("drive_course_not_configured", False)
    normalized = list(dict.fromkeys(folder_id.strip() for folder_id in folder_ids))
    return normalized


async def _lock_user(user_id: int, db: AsyncSession) -> User | None:
    result = await db.execute(
        select(User).where(User.id == user_id).with_for_update()
    )
    return result.scalar_one_or_none()


async def _active_orders(
    user_id: int,
    course_id: str,
    db: AsyncSession,
) -> list[PaymentOrder]:
    result = await db.execute(
        select(PaymentOrder).where(
            PaymentOrder.user_id == user_id,
            PaymentOrder.course_id == course_id,
            PaymentOrder.status.in_(_ACTIVE_ORDER_STATUSES),
            PaymentOrder.drive_entitlement_active.is_(True),
        )
    )
    return list(result.scalars().all())


def _summarize_status(statuses: list[str]) -> str:
    if not statuses:
        return "failed"
    if "revoke_pending" in statuses:
        return "revoke_pending"
    if "pending" in statuses:
        return "pending"
    if "failed_permanent" in statuses:
        return "failed"
    if all(value == "preexisting" for value in statuses):
        return "preexisting"
    if "revoked" in statuses and all(
        value in {"revoked", "preexisting"} for value in statuses
    ):
        return "revoked"
    return "synced"


async def _update_order_sync_state(
    orders: list[PaymentOrder],
    status: str,
    error_code: str | None,
    db: AsyncSession,
) -> None:
    for order in orders:
        order.drive_sync_status = status
        order.drive_sync_error_code = error_code
    await db.flush()


async def sync_course_drive_access(
    user_id: int,
    student_email: str,
    course_id: str,
    db: AsyncSession,
    *,
    force: bool = False,
) -> str:
    """Ensure every configured course folder has the student's effective access."""
    user = await _lock_user(user_id, db)
    if user is None:
        return "failed"

    orders = await _active_orders(user_id, course_id, db)
    if not orders:
        return "not_entitled"

    try:
        folder_ids = _course_folder_ids(course_id)
        normalized_email = str(_email_adapter.validate_python(student_email)).lower()
    except DriveIntegrationError as error:
        await _update_order_sync_state(orders, "failed", error.code, db)
        return "failed"
    except ValidationError:
        await _update_order_sync_state(orders, "failed", "invalid_student_email", db)
        return "failed"

    permission_rows: list[DrivePermission] = []
    error_codes: list[str] = []
    for folder_id in folder_ids:
        result = await db.execute(
            select(DrivePermission).where(
                DrivePermission.user_id == user_id,
                DrivePermission.course_id == course_id,
                DrivePermission.folder_id == folder_id,
            )
        )
        record = result.scalar_one_or_none()
        if record is None:
            record = DrivePermission(
                user_id=user_id,
                course_id=course_id,
                folder_id=folder_id,
                sync_status="pending",
            )
            db.add(record)
            await db.flush()

        if record.sync_status == "failed_permanent" and not force:
            permission_rows.append(record)
            if record.last_error_code:
                error_codes.append(record.last_error_code)
            continue
        if record.sync_status in _COMPLETE_PERMISSION_STATUSES:
            permission_rows.append(record)
            continue

        record.sync_status = "pending"
        record.last_error_code = None
        try:
            grant_result: PermissionResult = await run_in_threadpool(
                grant_folder_permission,
                folder_id,
                normalized_email,
                existing_permission_id=(
                    record.permission_id if record.app_created else None
                ),
            )
        except DriveIntegrationError as error:
            record.sync_status = "pending" if error.transient else "failed_permanent"
            record.last_error_code = error.code
            permission_rows.append(record)
            error_codes.append(error.code)
            continue

        record.permission_id = grant_result.permission_id
        record.app_created = grant_result.app_created
        record.sync_status = "synced" if grant_result.app_created else "preexisting"
        record.last_error_code = None
        record.revoked_at = None
        permission_rows.append(record)

    status = _summarize_status([record.sync_status for record in permission_rows])
    await _update_order_sync_state(
        orders,
        status,
        error_codes[0] if error_codes else None,
        db,
    )
    return status


async def revoke_course_drive_access(
    user_id: int,
    course_id: str,
    db: AsyncSession,
    *,
    force: bool = False,
) -> dict[str, object]:
    """Revoke only app-created permissions after all paid entitlements are inactive."""
    user = await _lock_user(user_id, db)
    if user is None:
        return {"revoked": False, "reason": "student_not_found"}

    active_result = await db.execute(
        select(PaymentOrder).where(
            PaymentOrder.user_id == user_id,
            PaymentOrder.status.in_(_ACTIVE_ORDER_STATUSES),
            PaymentOrder.drive_entitlement_active.is_(True),
        )
    )
    active_orders = list(active_result.scalars().all())
    if any(order.course_id == course_id for order in active_orders):
        return {"revoked": False, "reason": "active_entitlement"}

    protected_folders: set[str] = set()
    try:
        for order in active_orders:
            protected_folders.update(_course_folder_ids(order.course_id))
    except DriveIntegrationError:
        inactive_result = await db.execute(
            select(PaymentOrder).where(
                PaymentOrder.user_id == user_id,
                PaymentOrder.course_id == course_id,
                PaymentOrder.drive_entitlement_active.is_(False),
            )
        )
        await _update_order_sync_state(
            list(inactive_result.scalars().all()),
            "failed",
            "active_entitlement_mapping_unknown",
            db,
        )
        return {
            "revoked": False,
            "reason": "active_entitlement_mapping_unknown",
        }

    result = await db.execute(
        select(DrivePermission).where(
            DrivePermission.user_id == user_id,
            DrivePermission.course_id == course_id,
        )
    )
    permission_rows = list(result.scalars().all())
    errors: list[str] = []
    protected_access = False
    for record in permission_rows:
        if record.folder_id in protected_folders:
            protected_access = True
            continue
        if (
            not record.app_created
            or not record.permission_id
            or record.sync_status == "revoked"
            or (record.sync_status == "failed_permanent" and not force)
        ):
            continue
        try:
            await run_in_threadpool(
                delete_folder_permission,
                record.folder_id,
                record.permission_id,
            )
        except DriveIntegrationError as error:
            record.sync_status = (
                "revoke_pending" if error.transient else "failed_permanent"
            )
            record.last_error_code = error.code
            errors.append(error.code)
        else:
            record.sync_status = "revoked"
            record.last_error_code = None
            record.revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)

    status = (
        _summarize_status([record.sync_status for record in permission_rows])
        if permission_rows
        else "revoked"
    )
    order_result = await db.execute(
        select(PaymentOrder).where(
            PaymentOrder.user_id == user_id,
            PaymentOrder.course_id == course_id,
            PaymentOrder.drive_entitlement_active.is_(False),
        )
    )
    await _update_order_sync_state(
        list(order_result.scalars().all()),
        status,
        errors[0] if errors else None,
        db,
    )
    reason = errors[0] if errors else None
    if protected_access and reason is None:
        reason = "shared_active_entitlement"
    return {
        "revoked": status == "revoked",
        "status": status,
        "reason": reason,
    }
