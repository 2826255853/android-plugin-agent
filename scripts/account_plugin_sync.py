"""Account plugin catalog and validated package snapshots in the receiver database."""

from __future__ import annotations

import io
import zipfile
from hashlib import sha256

from message_protocol import ProtocolError
from plugin_package import MAX_TOTAL_BYTES, PackageError, validate_package


PATH = "/v1/plugin-sync"
PLUGIN_ID = r"[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+"
MAX_PLUGINS = 256
MAX_SYNC_BYTES = MAX_TOTAL_BYTES + 1024 * 1024
MAX_PACKAGE_STORAGE = 512 * 1024 * 1024


def version_key(version: str) -> tuple:
    return tuple((len(part), part) for part in version.split("."))


def entry(row) -> dict:
    return dict(zip(("id", "revision", "version", "manifestSha256", "packageSha256", "sizeBytes"), row))


class AccountPluginSync:
    def __init__(self, database):
        self.database = database
        with database:
            database.execute("""CREATE TABLE IF NOT EXISTS account_plugins (
                account_id TEXT NOT NULL, plugin_id TEXT NOT NULL, revision INTEGER NOT NULL,
                version TEXT, manifest_sha256 TEXT, package_sha256 TEXT, package BLOB,
                PRIMARY KEY (account_id, plugin_id)
            )""")

    def catalog(self, account_id: str) -> dict:
        rows = self.database.execute("""
            SELECT plugin_id, revision, version, manifest_sha256, package_sha256, length(package)
            FROM account_plugins WHERE account_id = ? ORDER BY plugin_id
        """, (account_id,))
        return {"accountId": account_id, "plugins": [entry(row) for row in rows]}

    def download(self, account_id: str, plugin_id: str, revision: int) -> bytes:
        row = self.database.execute("""
            SELECT package FROM account_plugins WHERE account_id = ? AND plugin_id = ? AND revision = ?
        """, (account_id, plugin_id, revision)).fetchone()
        if row is None or row[0] is None:
            raise ProtocolError("PLUGIN_SYNC_CONFLICT")
        return row[0]

    @staticmethod
    def validate_upload(plugin_id: str, package: bytes) -> tuple[str, str, str]:
        try:
            manifest = validate_package(package, plugin_id, max_zip_bytes=MAX_SYNC_BYTES)
        except PackageError as exc:
            raise ProtocolError("PLUGIN_SYNC_PACKAGE_INVALID") from exc
        version = manifest["version"]
        # Keep the full catalog within the shared JSON response limit.
        if len(version) > 128:
            raise ProtocolError("PLUGIN_SYNC_PACKAGE_INVALID")
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            manifest_sha = sha256(archive.read("manifest.json")).hexdigest()
        return version, manifest_sha, sha256(package).hexdigest()

    def change(self, account_id: str, plugin_id: str, revision: int, action: str,
               package: bytes | None, metadata: tuple[str, str, str] | None) -> dict:
        with self.database:
            current = self.database.execute("""
                SELECT revision, version, manifest_sha256, package_sha256, length(package)
                FROM account_plugins WHERE account_id = ? AND plugin_id = ?
            """, (account_id, plugin_id)).fetchone()
            version, manifest_sha, package_sha = metadata or (None, None, None)
            if current is not None and current[1:3] == (version, manifest_sha):
                return entry((plugin_id, *current))
            if revision != (current[0] if current is not None else 0):
                raise ProtocolError("PLUGIN_SYNC_CONFLICT")
            old_version = current[1] if current is not None else None
            if action == "rollback" and (old_version is None or version_key(version) >= version_key(old_version)):
                raise ProtocolError("PLUGIN_SYNC_CONFLICT")
            if action == "install" and old_version is not None and version_key(version) <= version_key(old_version):
                raise ProtocolError("PLUGIN_SYNC_CONFLICT")
            if action == "remove" and old_version is None:
                raise ProtocolError("PLUGIN_SYNC_CONFLICT")
            count, size = self.database.execute("""
                SELECT count(*), coalesce(sum(length(package)), 0) FROM account_plugins WHERE account_id = ?
            """, (account_id,)).fetchone()
            length = len(package) if package is not None else None
            if ((current is None and count >= MAX_PLUGINS)
                    or size - ((current[4] or 0) if current is not None else 0) + (length or 0) > MAX_PACKAGE_STORAGE):
                raise ProtocolError("PLUGIN_SYNC_LIMIT")
            result = entry((plugin_id, revision + 1, version, manifest_sha, package_sha, length))
            self.database.execute("""
                INSERT INTO account_plugins VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (account_id, plugin_id) DO UPDATE SET revision = excluded.revision,
                version = excluded.version, manifest_sha256 = excluded.manifest_sha256,
                package_sha256 = excluded.package_sha256, package = excluded.package
            """, (account_id, plugin_id, result["revision"], version, manifest_sha, package_sha, package))
            return result
