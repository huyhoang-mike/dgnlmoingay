# Google Drive course access

The backend grants Viewer access to configured course folders after the existing
SePay webhook verifies a successful payment. Website enrollment remains valid if
Drive is unavailable; the order and per-folder rows retain the synchronization
status for follow-up. There is no background-job system in this repository, so
transient failures are retried by an administrator.
Migration `010_google_drive_permissions` marks existing paid orders with a user
as pending so they can be synchronized using the same admin retry operation.

## Configuration

Set these backend environment variables:

- `GOOGLE_APPLICATION_CREDENTIALS`: path inside the backend container to the
  service-account JSON file.
- `GOOGLE_DRIVE_COURSE_FOLDERS`: JSON object mapping course IDs to lists of
  Drive folder IDs. The `.env.example` maps both supplied folders to `main`.
- `GOOGLE_DRIVE_DEFAULT_COURSE_ID`: course assigned to newly created orders
  (defaults to `main`).
- `GOOGLE_DRIVE_SEND_NOTIFICATION_EMAIL`: `false` by default.

For a single folder only, `GOOGLE_DRIVE_COURSE_FOLDER_ID` can replace the JSON
mapping for the default course. If the JSON mapping is set, it takes precedence.

For Docker Compose, copy the service-account key to the ignored `secrets/`
directory, or set `GOOGLE_DRIVE_CREDENTIALS_HOST_DIR` to the host directory that
contains it. Compose mounts that directory read-only at `/run/secrets/google-drive`.
Restrict host-file access to the deployment operator and backend runtime; never
put the JSON contents in `.env`, source control, frontend variables, or logs.
Outside Compose, set `GOOGLE_APPLICATION_CREDENTIALS` to the protected local
file path directly.

Grant the service account access to each course folder with the ability to share.
The backend uses Drive API v3 with the `https://www.googleapis.com/auth/drive`
scope. Student permissions are `type=user`, `role=reader`, and notification
emails are disabled by default.

## Synchronization and operations

`GET /api/payments/orders/{order_code}` returns `drive_sync_status`.
`GET /api/drive-access/users/{student_id}/courses/{course_id}` shows per-folder
permission IDs, whether this application created them, sync state, and associated
entitlements (admin authentication required).
`GET /api/drive-access/sync-failures` lists orders with pending or failed sync
state (admin authentication required).

Retry a student's configured course folders:

```text
POST /api/drive-access/users/{student_id}/courses/{course_id}/retry
```

Transient failures can be retried without parameters. Permanent failures are not
retried automatically; after correcting the underlying configuration or folder
sharing, use `?force=true` for an explicit retry.

To revoke an entitlement associated with a paid order:

```text
DELETE /api/drive-access/users/{student_id}/courses/{course_id}/entitlements/{order_id}
```

Deactivate each entitlement that should no longer grant access. Drive access is
revoked only after no other active paid entitlement remains for that user and
course. The backend deletes only the exact permission IDs it created and stored;
pre-existing/manual permissions are never deleted. If a deletion is temporarily
unavailable, the state is `revoke_pending` and the admin retry endpoint can be
used after service recovery.

## Access-check boundary

Before creating a permission, the backend checks the folder's Drive permissions
for an exact user permission, an `anyone` permission, or a domain permission
matching the student's email domain. Those are recorded as pre-existing and are
never managed by this application. Drive API v3 alone cannot determine whether
an individual belongs to a Google Group that has folder access. If course folders
rely on group sharing, verify those memberships separately before relying on
automatic duplicate detection.

## Manual end-to-end check

1. Configure the service-account file and folder mapping in a non-production
   deployment. Confirm the service account can share both folders.
2. Use a test student Google account that has no existing direct, domain, or
   public access to either folder.
3. Create an order on the registration page for the test student's Google email
   and make a real or provider-approved test transfer that reaches the verified
   SePay webhook.
4. Confirm the order is `paid`, the student is enrolled on the website, the
   response reports `drive_sync_status: synced`, and the test account can view
   both folders but cannot edit them.
5. In Drive, remove the test permission only after confirming its stored ID and
   app-created status through the admin status endpoint; alternatively deactivate
   the paid order entitlement using the admin endpoint above and verify that the
   exact recorded permissions are removed.
6. Repeat with an account that already has permission. Confirm the status is
   `preexisting`, no duplicate direct permission is created, and revocation does
   not delete that existing permission.

## Tests

From `backend`, run:

```text
python -m unittest discover -s tests -p "test_*.py"
```

Tests use mocked Drive API responses and do not require service-account
credentials or real folders.
