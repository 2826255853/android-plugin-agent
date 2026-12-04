"""Verify first-account registration and password authentication storage."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from desktop_receiver import Receiver
from message_protocol import ProtocolError
from receiver_inbox import Inbox


class MemoryStorage:
    def __init__(self):
        self.devices = {}

    def load_devices(self):
        return self.devices

    def save_devices(self, devices):
        self.devices = devices


def request(action: str, password: str) -> dict:
    return {
        "requestId": str(uuid4()),
        "deviceId": "android-test-device",
        "deviceName": "Android test",
        "clientKeyFingerprint": "a" * 64,
        "username": "test_user",
        "password": password,
        "accountAction": action,
    }


def run() -> None:
    database = sqlite3.connect(":memory:", check_same_thread=False)
    storage = MemoryStorage()
    receiver = Receiver(storage, "b" * 64, Inbox(database))
    password = "fictional-test-password"
    registered = receiver.authenticate_account(request("register", password))
    assert registered["approved"] is True
    stored = database.execute("SELECT username, salt, password_hash, iterations FROM local_account").fetchone()
    assert stored[0] == "test_user" and stored[1] != password.encode()
    assert password.encode() not in stored[2] and stored[3] >= 310_000
    assert receiver.authenticate_account(request("login", password))["approved"] is True
    for action, value, code in (("register", password, "ACCOUNT_EXISTS"),
                                ("login", "wrong-fictional-password", "ACCOUNT_INVALID")):
        try:
            receiver.authenticate_account(request(action, value))
        except ProtocolError as error:
            assert error.code == code
        else:
            raise AssertionError(f"expected {code}")
    assert database.execute("SELECT COUNT(*) FROM local_account").fetchone()[0] == 1
    print("ACCOUNT AUTH PASSED: register, login, duplicate registration, invalid password, salted hash storage")


if __name__ == "__main__":
    run()
