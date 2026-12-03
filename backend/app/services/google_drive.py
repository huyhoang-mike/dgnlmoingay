"""Google Drive API v3 operations for course-folder permissions."""

from dataclasses import dataclass
from typing import Any

import httplib2
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError, TransportError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.config import settings

SCOPES = ["https://www.googleapis.com/auth/drive"]


class DriveIntegrationError(Exception):
    """A safe-to-persist Drive failure code and retry classification."""

    def __init__(self, code: str, transient: bool):
        super().__init__(code)
        self.code = code
        self.transient = transient


@dataclass(frozen=True)
class PermissionResult:
    permission_id: str | None
    app_created: bool


def _build_drive_client():
    credentials_path = settings.GOOGLE_APPLICATION_CREDENTIALS.strip()
    if not credentials_path:
        raise DriveIntegrationError("drive_credentials_not_configured", False)

    try:
        credentials = service_account.Credentials.from_service_account_file(
            credentials_path,
            scopes=SCOPES,
        )
        return build(
            "drive",
            "v3",
            credentials=credentials,
            cache_discovery=False,
        )
    except (DefaultCredentialsError, GoogleAuthError, OSError, ValueError, httplib2.HttpLib2Error):
        raise DriveIntegrationError("drive_credentials_invalid", False) from None


def _execute(request: Any, *, allow_not_found: bool = False) -> Any:
    try:
        return request.execute()
    except HttpError as error:
        status_code = getattr(error.resp, "status", None)
        if allow_not_found and status_code == 404:
            return None
        transient = status_code in (408, 429) or (
            isinstance(status_code, int) and status_code >= 500
        )
        code = f"drive_api_{status_code}" if status_code else "drive_api_error"
        raise DriveIntegrationError(code, transient) from None
    except (httplib2.HttpLib2Error, OSError, TimeoutError, TransportError):
        raise DriveIntegrationError("drive_api_unavailable", True) from None


def _existing_access(permissions: list[dict[str, Any]], student_email: str):
    email_domain = student_email.rsplit("@", 1)[-1].lower()
    for permission in permissions:
        if permission.get("deleted"):
            continue
        permission_type = permission.get("type")
        if permission_type == "user" and (
            permission.get("emailAddress", "").strip().lower() == student_email
        ):
            return permission
        if permission_type == "anyone":
            return permission
        if permission_type == "domain" and (
            permission.get("domain", "").strip().lower() == email_domain
        ):
            return permission
    return None


def grant_folder_permission(
    folder_id: str,
    student_email: str,
    *,
    existing_permission_id: str | None = None,
) -> PermissionResult:
    """Grant Viewer access unless Drive already exposes an applicable permission."""
    drive = _build_drive_client()
    folder = _execute(
        drive.files()
        .get(
            fileId=folder_id,
            supportsAllDrives=True,
            fields="id,mimeType,capabilities(canShare)",
        )
    )
    if folder.get("mimeType") != "application/vnd.google-apps.folder":
        raise DriveIntegrationError("drive_target_not_folder", False)
    if not folder.get("capabilities", {}).get("canShare", False):
        raise DriveIntegrationError("drive_folder_not_shareable", False)

    permissions: list[dict[str, Any]] = []
    page_token = None
    while True:
        result = _execute(
            drive.permissions()
            .list(
                fileId=folder_id,
                supportsAllDrives=True,
                fields=(
                    "nextPageToken,permissions(id,type,role,emailAddress,domain,deleted)"
                ),
                pageSize=100,
                pageToken=page_token,
            )
        )
        permissions.extend(result.get("permissions", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break

    existing = _existing_access(permissions, student_email)
    if existing is not None:
        permission_id = existing.get("id")
        return PermissionResult(
            permission_id=permission_id,
            app_created=bool(
                permission_id
                and existing_permission_id
                and permission_id == existing_permission_id
            ),
        )

    created = _execute(
        drive.permissions()
        .create(
            fileId=folder_id,
            supportsAllDrives=True,
            sendNotificationEmail=settings.GOOGLE_DRIVE_SEND_NOTIFICATION_EMAIL,
            body={
                "type": "user",
                "role": "reader",
                "emailAddress": student_email,
            },
            fields="id,type,role,emailAddress",
        )
    )
    permission_id = created.get("id")
    if not permission_id:
        raise DriveIntegrationError("drive_permission_id_missing", False)
    if (
        created.get("type") != "user"
        or created.get("role") != "reader"
        or created.get("emailAddress", "").strip().lower() != student_email
    ):
        raise DriveIntegrationError("drive_permission_verification_failed", False)
    return PermissionResult(permission_id=permission_id, app_created=True)


def delete_folder_permission(folder_id: str, permission_id: str) -> None:
    """Delete only the supplied Drive permission ID; an already-absent ID is complete."""
    drive = _build_drive_client()
    _execute(
        drive.permissions()
        .delete(
            fileId=folder_id,
            permissionId=permission_id,
            supportsAllDrives=True,
        ),
        allow_not_found=True,
    )
