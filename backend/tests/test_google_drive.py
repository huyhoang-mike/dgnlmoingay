import json
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, call, patch

import httplib2
from fastapi import HTTPException
from googleapiclient.errors import HttpError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.config import settings
from app.models.drive_permission import DrivePermission
from app.routers import payments
from app.services import drive_access, google_drive
from app.services.google_drive import DriveIntegrationError, PermissionResult


class FakeRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeFiles:
    def __init__(self, folder: Any):
        self.folder: Any = folder
        self.get_args: dict[str, Any] | None = None

    def get(self, **kwargs):
        self.get_args = kwargs
        return FakeRequest(self.folder)


class FakePermissions:
    def __init__(self, permissions=None, created=None, delete_response=None):
        self.permissions = permissions or []
        self.created = created or {}
        self.delete_response = delete_response
        self.list_args = []
        self.create_args = None
        self.delete_args = None

    def list(self, **kwargs):
        self.list_args.append(kwargs)
        return FakeRequest({"permissions": self.permissions})

    def create(self, **kwargs):
        self.create_args = kwargs
        return FakeRequest(self.created)

    def delete(self, **kwargs):
        self.delete_args = kwargs
        return FakeRequest(self.delete_response)


class FakeDrive:
    def __init__(self, permissions=None, created=None):
        self.file_api = FakeFiles(
            {
                "id": "folder-id",
                "mimeType": "application/vnd.google-apps.folder",
                "capabilities": {"canShare": True},
            }
        )
        self.permission_api = FakePermissions(permissions, created)

    def files(self):
        return self.file_api

    def permissions(self):
        return self.permission_api


class FakeResult:
    def __init__(self, scalar=None, rows=None):
        self.scalar = scalar
        self.rows = rows or []

    def scalar_one_or_none(self):
        return self.scalar

    def scalars(self):
        return self

    def all(self):
        return self.rows


class FakeDB:
    def __init__(self, results):
        self.results = list(results)
        self.added = []
        self.executed = []

    async def execute(self, statement):
        self.executed.append(statement)
        return self.results.pop(0)

    def add(self, entity):
        self.added.append(entity)

    async def flush(self):
        return None

    async def refresh(self, entity):
        return None


def as_async_session(db: FakeDB) -> AsyncSession:
    return cast(AsyncSession, db)


def _http_error(status_code):
    return HttpError(httplib2.Response({"status": str(status_code)}), b"mock failure")


def _drive_order(**overrides):
    values = {
        "id": 7,
        "order_code": "DGNL260101000000AB",
        "user_id": 3,
        "course_id": "main",
        "status": "paid",
        "drive_entitlement_active": True,
        "drive_sync_status": "not_started",
        "drive_sync_error_code": None,
        "expected_amount": 599000,
        "paid_at": None,
        "access_granted_at": None,
        "google_email": "student@example.test",
        "full_name": "Test Student",
        "provider_transaction_id": "tx-1",
        "provider_payload": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class GoogleDriveApiTests(unittest.TestCase):
    def test_creates_viewer_permission_for_configured_email_and_folder(self):
        client = FakeDrive(
            created={
                "id": "permission-1",
                "type": "user",
                "role": "reader",
                "emailAddress": "student@example.test",
            }
        )
        with patch.object(google_drive, "_build_drive_client", return_value=client):
            result = google_drive.grant_folder_permission(
                "folder-123", "student@example.test"
            )

        self.assertEqual(result, PermissionResult("permission-1", True))
        file_get_args = client.file_api.get_args
        create_args = client.permission_api.create_args
        assert file_get_args is not None
        assert create_args is not None
        self.assertEqual(file_get_args["fileId"], "folder-123")
        self.assertEqual(file_get_args["supportsAllDrives"], True)
        self.assertEqual(create_args["fileId"], "folder-123")
        self.assertEqual(
            create_args["body"],
            {
                "type": "user",
                "role": "reader",
                "emailAddress": "student@example.test",
            },
        )
        self.assertEqual(
            create_args["sendNotificationEmail"],
            settings.GOOGLE_DRIVE_SEND_NOTIFICATION_EMAIL,
        )

    def test_existing_direct_permission_is_not_recreated_or_claimed(self):
        client = FakeDrive(
            permissions=[
                {
                    "id": "manual-permission",
                    "type": "user",
                    "role": "writer",
                    "emailAddress": "STUDENT@example.test",
                }
            ]
        )
        with patch.object(google_drive, "_build_drive_client", return_value=client):
            result = google_drive.grant_folder_permission(
                "folder-id", "student@example.test"
            )

        self.assertEqual(result, PermissionResult("manual-permission", False))
        self.assertIsNone(client.permission_api.create_args)

    def test_permission_id_is_deleted_with_shared_drive_support(self):
        client = FakeDrive()
        with patch.object(google_drive, "_build_drive_client", return_value=client):
            google_drive.delete_folder_permission("folder-123", "owned-permission")

        self.assertEqual(
            client.permission_api.delete_args,
            {
                "fileId": "folder-123",
                "permissionId": "owned-permission",
                "supportsAllDrives": True,
            },
        )

    def test_server_error_is_classified_as_retryable(self):
        client = FakeDrive()
        client.file_api.folder = _http_error(503)
        with patch.object(google_drive, "_build_drive_client", return_value=client):
            with self.assertRaises(DriveIntegrationError) as error:
                google_drive.grant_folder_permission(
                    "folder-123", "student@example.test"
                )

        self.assertTrue(error.exception.transient)
        self.assertEqual(error.exception.code, "drive_api_503")


class DriveAccessPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_sync_persists_ids_for_each_folder_and_is_idempotent(self):
        course_folders = {"main": ["folder-a", "folder-b"]}
        order = _drive_order()
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[order]),
                FakeResult(),
                FakeResult(),
            ]
        )
        created = [
            PermissionResult("permission-a", True),
            PermissionResult("permission-b", True),
        ]
        with (
            patch.object(
                settings,
                "GOOGLE_DRIVE_COURSE_FOLDERS",
                json.dumps(course_folders),
            ),
            patch.object(
                drive_access,
                "grant_folder_permission",
                side_effect=created,
            ) as grant,
        ):
            status = await drive_access.sync_course_drive_access(
                3, "student@example.test", "main", as_async_session(db)
            )

        self.assertEqual(status, "synced")
        self.assertEqual(
            [(row.folder_id, row.permission_id, row.app_created) for row in db.added],
            [
                ("folder-a", "permission-a", True),
                ("folder-b", "permission-b", True),
            ],
        )
        grant.assert_has_calls(
            [
                call("folder-a", "student@example.test", existing_permission_id=None),
                call("folder-b", "student@example.test", existing_permission_id=None),
            ]
        )
        self.assertEqual(order.drive_sync_status, "synced")

    async def test_already_synchronized_record_is_not_granted_again(self):
        record = DrivePermission(
            user_id=3,
            course_id="main",
            folder_id="folder-a",
            permission_id="permission-a",
            app_created=True,
            sync_status="synced",
        )
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[_drive_order()]),
                FakeResult(scalar=record),
            ]
        )
        with (
            patch.object(
                settings,
                "GOOGLE_DRIVE_COURSE_FOLDERS",
                '{"main":["folder-a"]}',
            ),
            patch.object(drive_access, "grant_folder_permission") as grant,
        ):
            status = await drive_access.sync_course_drive_access(
                3, "student@example.test", "main", as_async_session(db)
            )

        self.assertEqual(status, "synced")
        grant.assert_not_called()

    async def test_transient_drive_error_keeps_paid_order_enrolled_and_pending(self):
        order = _drive_order()
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[order]),
                FakeResult(),
            ]
        )
        with (
            patch.object(
                settings,
                "GOOGLE_DRIVE_COURSE_FOLDERS",
                '{"main":["folder-a"]}',
            ),
            patch.object(
                drive_access,
                "grant_folder_permission",
                side_effect=DriveIntegrationError("drive_api_503", True),
            ),
        ):
            status = await drive_access.sync_course_drive_access(
                3, "student@example.test", "main", as_async_session(db)
            )

        self.assertEqual(status, "pending")
        self.assertEqual(order.status, "paid")
        self.assertTrue(order.drive_entitlement_active)
        self.assertEqual(order.drive_sync_status, "pending")
        self.assertEqual(db.added[0].last_error_code, "drive_api_503")

    async def test_successful_revocation_deletes_only_stored_app_permission(self):
        permission = DrivePermission(
            user_id=3,
            course_id="main",
            folder_id="folder-a",
            permission_id="permission-owned",
            app_created=True,
            sync_status="synced",
        )
        order = _drive_order(drive_entitlement_active=False)
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[]),
                FakeResult(rows=[permission]),
                FakeResult(rows=[order]),
            ]
        )
        with patch.object(drive_access, "delete_folder_permission") as delete:
            result = await drive_access.revoke_course_drive_access(
                3, "main", as_async_session(db)
            )

        delete.assert_called_once_with("folder-a", "permission-owned")
        self.assertEqual(permission.sync_status, "revoked")
        self.assertEqual(order.drive_sync_status, "revoked")
        self.assertTrue(result["revoked"])

    async def test_active_entitlement_prevents_revocation(self):
        active_order = _drive_order()
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[active_order]),
            ]
        )
        with patch.object(drive_access, "delete_folder_permission") as delete:
            result = await drive_access.revoke_course_drive_access(
                3, "main", as_async_session(db)
            )

        delete.assert_not_called()
        self.assertEqual(result["reason"], "active_entitlement")
        self.assertEqual(len(db.executed), 2)

    async def test_other_active_course_sharing_folder_prevents_revocation(self):
        permission = DrivePermission(
            user_id=3,
            course_id="main",
            folder_id="shared-folder",
            permission_id="permission-owned",
            app_created=True,
            sync_status="synced",
        )
        active_order = _drive_order(course_id="advanced")
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[active_order]),
                FakeResult(rows=[permission]),
                FakeResult(rows=[_drive_order(drive_entitlement_active=False)]),
            ]
        )
        with (
            patch.object(
                settings,
                "GOOGLE_DRIVE_COURSE_FOLDERS",
                '{"advanced":["shared-folder"]}',
            ),
            patch.object(drive_access, "delete_folder_permission") as delete,
        ):
            result = await drive_access.revoke_course_drive_access(
                3, "main", as_async_session(db)
            )

        delete.assert_not_called()
        self.assertEqual(result["reason"], "shared_active_entitlement")
        self.assertFalse(result["revoked"])

    async def test_manually_created_permission_is_never_deleted(self):
        permission = DrivePermission(
            user_id=3,
            course_id="main",
            folder_id="folder-a",
            permission_id="manual-permission",
            app_created=False,
            sync_status="preexisting",
        )
        db = FakeDB(
            [
                FakeResult(scalar=SimpleNamespace(id=3)),
                FakeResult(rows=[]),
                FakeResult(rows=[permission]),
                FakeResult(rows=[_drive_order(drive_entitlement_active=False)]),
            ]
        )
        with patch.object(drive_access, "delete_folder_permission") as delete:
            result = await drive_access.revoke_course_drive_access(
                3, "main", as_async_session(db)
            )

        delete.assert_not_called()
        self.assertEqual(permission.sync_status, "preexisting")
        self.assertFalse(result["revoked"])


class PaymentWebhookDriveTests(unittest.IsolatedAsyncioTestCase):
    def _request(self, payload):
        body = json.dumps(payload).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        return Request({"type": "http", "headers": []}, receive)

    async def test_duplicate_success_webhooks_reuse_existing_drive_sync(self):
        order = _drive_order(
            paid_at=payments._utcnow(),
            drive_sync_status="synced",
        )
        payload = {
            "content": f"DK {order.order_code}",
            "amount": order.expected_amount,
            "id": order.provider_transaction_id,
        }
        sync = AsyncMock(return_value="synced")

        with (
            patch.object(payments, "_verify_webhook_secret"),
            patch.object(payments, "sync_course_drive_access", sync),
        ):
            for _ in range(2):
                db = FakeDB(
                    [
                        FakeResult(scalar=order),
                        FakeResult(scalar=order.order_code),
                    ]
                )
                response = await payments.sepay_webhook(
                    self._request(payload), as_async_session(db)
                )
                self.assertEqual(response.status, "paid")

        self.assertEqual(sync.await_count, 2)
        self.assertTrue(order.drive_entitlement_active)

    async def test_successful_payment_keeps_website_enrollment_when_drive_is_pending(self):
        order = _drive_order(status="pending", paid_at=None)
        student = SimpleNamespace(id=3, is_enrolled=False)
        db = FakeDB([FakeResult(scalar=order)])
        payload = {
            "content": f"DK {order.order_code}",
            "amount": order.expected_amount,
        }
        with (
            patch.object(payments, "_verify_webhook_secret"),
            patch.object(
                payments, "_get_or_create_user", new=AsyncMock(return_value=student)
            ),
            patch.object(
                payments,
                "sync_course_drive_access",
                new=AsyncMock(return_value="pending"),
            ),
        ):
            response = await payments.sepay_webhook(
                self._request(payload), as_async_session(db)
            )

        self.assertEqual(response.status, "paid")
        self.assertTrue(student.is_enrolled)
        self.assertTrue(order.drive_entitlement_active)
        self.assertEqual(order.drive_sync_status, "pending")

    async def test_unverified_webhook_never_grants_access(self):
        db = FakeDB([])
        with (
            patch.object(
                payments,
                "_verify_webhook_secret",
                side_effect=HTTPException(status_code=401),
            ),
            patch.object(payments, "_grant_access") as grant,
        ):
            with self.assertRaises(HTTPException):
                await payments.sepay_webhook(
                    self._request({"content": "DK DGNL260101000000AB", "amount": 599000}),
                    as_async_session(db),
                )

        grant.assert_not_called()
        self.assertEqual(db.executed, [])

    async def test_insufficient_payment_never_grants_access(self):
        order = _drive_order(status="pending", paid_at=None)
        db = FakeDB([FakeResult(scalar=order)])
        payload = {
            "content": f"DK {order.order_code}",
            "amount": order.expected_amount - 1,
        }
        with (
            patch.object(payments, "_verify_webhook_secret"),
            patch.object(payments, "_grant_access") as grant,
        ):
            response = await payments.sepay_webhook(
                self._request(payload), as_async_session(db)
            )

        grant.assert_not_called()
        self.assertIsNone(order.paid_at)
        self.assertEqual(response.reason, "amount_less_than_expected")


if __name__ == "__main__":
    unittest.main()
