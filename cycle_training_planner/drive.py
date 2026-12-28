import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload


SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
ROUTES_BACKUP = "backup_routes.db"
SESSIONS_BACKUP = "backuped_sessions.db"


def _write_private(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(content)


def _google_service(credentials_json, data_dir, scopes, token_name, service_name, version, label):
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = data_dir / token_name
    credentials = None
    if token.exists():
        credentials = Credentials.from_authorized_user_file(str(token), scopes)
    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
    elif not credentials or not credentials.valid:
        if not credentials_json:
            raise ValueError(f"Provide the desktop OAuth credentials JSON to authorize {label}.")
        try:
            config = json.loads(credentials_json)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("The OAuth credentials file is not valid JSON.") from exc
        installed = config.get("installed") if isinstance(config, dict) else None
        if not isinstance(installed, dict) or not all(
            isinstance(installed.get(key), str) and installed[key]
            for key in ("client_id", "client_secret", "auth_uri", "token_uri")
        ):
            raise ValueError("Select a valid Google Desktop app OAuth credentials JSON file.")
        flow = InstalledAppFlow.from_client_config(
            config, scopes, autogenerate_code_verifier=True
        )
        credentials = flow.run_local_server(port=0, authorization_prompt_message="")
    _write_private(token, credentials.to_json())
    return build(service_name, version, credentials=credentials, cache_discovery=False)


def drive_service(credentials_json, data_dir):
    return _google_service(
        credentials_json, data_dir, SCOPES, "drive-token.json", "drive", "v3", "Google Drive"
    )


def tasks_service(credentials_json, data_dir):
    return _google_service(
        credentials_json, data_dir, ["https://www.googleapis.com/auth/tasks"],
        "tasks-token.json", "tasks", "v1", "Google Tasks",
    )


def calendar_service(credentials_json, data_dir):
    return _google_service(
        credentials_json, data_dir, ["https://www.googleapis.com/auth/calendar.events"],
        "calendar-token.json", "calendar", "v3", "Google Calendar",
    )


def _file_md5(path):
    digest = hashlib.md5()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _refresh_backup(service, data_dir, filename, metadata_name, validation_query):
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    matches = []
    page_token = None
    while True:
        result = service.files().list(
            q=f"name = '{filename}' and trashed = false",
            orderBy="modifiedTime desc",
            fields="nextPageToken,files(id,name,modifiedTime,md5Checksum)",
            pageToken=page_token,
        ).execute()
        matches.extend(result.get("files", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    if not matches:
        raise FileNotFoundError(f"No {filename} backup was found in Google Drive.")
    remote = matches[0]
    path = data_dir / filename
    metadata_path = data_dir / metadata_name
    previous = json.loads(metadata_path.read_text()) if metadata_path.exists() else {}
    checksum = remote.get("md5Checksum")
    if (
        path.exists()
        and previous.get("id") == remote["id"]
        and previous.get("modifiedTime") == remote["modifiedTime"]
        and checksum
        and _file_md5(path) == checksum
    ):
        return path, remote, False

    fd, temporary = tempfile.mkstemp(prefix=".backup-", dir=data_dir)
    try:
        with os.fdopen(fd, "w+b") as output:
            downloader = MediaIoBaseDownload(
                output, service.files().get_media(fileId=remote["id"])
            )
            done = False
            while not done:
                _, done = downloader.next_chunk()
        temp_path = Path(temporary)
        if checksum and _file_md5(temp_path) != checksum:
            raise ValueError(f"The downloaded {filename} checksum does not match Google Drive.")
        with closing(sqlite3.connect(temp_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"The downloaded {filename} failed its integrity check.")
            db.execute(validation_query)
        os.replace(temp_path, path)
        _write_private(metadata_path, json.dumps(remote))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path, remote, True


def refresh_routes_backup(service, data_dir):
    return _refresh_backup(
        service, data_dir, ROUTES_BACKUP, "routes-backup.json",
        "SELECT _id, title, distance, elevation FROM routes LIMIT 0",
    )


def refresh_sessions_backup(service, data_dir):
    return _refresh_backup(
        service, data_dir, SESSIONS_BACKUP, "sessions-backup.json",
        "SELECT _id, title, starttime, overalltime, distance, meters FROM sessions LIMIT 0",
    )
