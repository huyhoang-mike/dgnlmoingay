
import os
import argparse
import sys

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError


SCOPES = ["https://www.googleapis.com/auth/drive"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--delete-permission-id",
        help="Delete a previously created test permission."
    )
    args = parser.parse_args()

    credentials_path = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    folder_id = os.environ["DRIVE_FOLDER_ID"]

    credentials = service_account.Credentials.from_service_account_file(
        credentials_path,
        scopes=SCOPES
    )

    drive = build(
        "drive",
        "v3",
        credentials=credentials,
        cache_discovery=False
    )

    try:
        # Optional cleanup: delete a permission created by this test.
        if args.delete_permission_id:
            drive.permissions().delete(
                fileId=folder_id,
                permissionId=args.delete_permission_id,
                supportsAllDrives=True
            ).execute()

            print("Successfully deleted the test permission.")
            return

        student_email = os.environ["TEST_STUDENT_EMAIL"]

        # 1. Check whether the service account can access the folder.
        folder = drive.files().get(
            fileId=folder_id,
            supportsAllDrives=True,
            fields="id,name,mimeType,capabilities(canShare)"
        ).execute()

        print("\nFolder successfully accessed!")
        print("Folder name:", folder["name"])
        print("Folder ID:", folder["id"])
        print("Can share:", folder["capabilities"].get("canShare"))

        if folder["mimeType"] != "application/vnd.google-apps.folder":
            raise RuntimeError("The supplied ID is not a folder.")

        if not folder["capabilities"].get("canShare", False):
            raise RuntimeError(
                "The service account cannot share this folder. "
                "Check its Drive role and sharing settings."
            )

        # 2. Check whether the test email already has a direct permission.
        result = drive.permissions().list(
            fileId=folder_id,
            supportsAllDrives=True,
            fields="nextPageToken,permissions(id,type,role,emailAddress)",
            pageSize=100
        ).execute()

        for permission in result.get("permissions", []):
            if (
                permission.get("type") == "user"
                and permission.get("emailAddress", "").lower()
                == student_email.lower()
            ):
                raise RuntimeError(
                    "This email already has a direct permission. "
                    "Use a different test account."
                )

        # 3. Grant Viewer permission.
        permission = drive.permissions().create(
            fileId=folder_id,
            supportsAllDrives=True,
            sendNotificationEmail=False,
            body={
                "type": "user",
                "role": "reader",
                "emailAddress": student_email
            },
            fields="id,type,role,emailAddress"
        ).execute()

        permission_id = permission["id"]

        print("\nPermission successfully created!")
        print("Email:", permission.get("emailAddress"))
        print("Role:", permission.get("role"))
        print("Permission ID:", permission_id)

        # 4. Verify the created permission.
        verified = drive.permissions().get(
            fileId=folder_id,
            permissionId=permission_id,
            supportsAllDrives=True,
            fields="id,type,role,emailAddress"
        ).execute()

        if verified.get("role") != "reader":
            raise RuntimeError("Permission verification failed.")

        print("\nSUCCESS: Google Drive sharing works!")
        print("The test account should now have Viewer access.")

        print("\nTo remove this test permission later, run:")
        print(
            f'python test_drive_sharing.py '
            f'--delete-permission-id "{permission_id}"'
        )

    except HttpError as error:
        print("\nGoogle Drive API error:")
        print("HTTP status:", error.resp.status)
        print(error)
        sys.exit(1)


if __name__ == "__main__":
    main()
