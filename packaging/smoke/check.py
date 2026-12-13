"""Smoke check of an installed package (design §18.3): health, first login, the
built-in Worker online. Standard library only: it runs on the bundled Python."""

from __future__ import annotations

import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8080"
NEW_PASSWORD = "Smoke-Check-Passw0rd!"  # noqa: S105 - a throwaway test container


def wait_for(what: str, check: object, seconds: float = 90) -> object:
    deadline = time.monotonic() + seconds
    while True:
        try:
            result = check()  # type: ignore[operator]
            if result:
                return result
        except OSError, urllib.error.URLError:
            pass
        if time.monotonic() > deadline:
            sys.exit(f"smoke: timed out waiting for {what}")
        time.sleep(1)


def main(log_path: str) -> None:
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )
    csrf = ""

    def call(method: str, path: str, body: object = None) -> object:
        request = urllib.request.Request(  # noqa: S310 - a fixed http URL
            BASE + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
        )
        with opener.open(request, timeout=10) as reply:
            raw = reply.read()
        return json.loads(raw) if raw else None

    wait_for("/healthz", lambda: call("GET", "/healthz"))
    print("smoke: healthz ok")

    def password() -> str | None:
        with open(log_path, encoding="utf-8", errors="replace") as log:
            found = re.search(r"password: (\S+)", log.read())
        return found[1] if found else None

    initial = str(wait_for("the initial password", password, 10))
    me = call("POST", "/api/v1/auth/login", {"username": "admin", "password": initial})
    csrf = me["csrf_token"]  # type: ignore[index]
    call(
        "POST",
        "/api/v1/auth/password",
        {"old_password": initial, "new_password": NEW_PASSWORD},
    )
    print("smoke: login and password change ok")

    def builtin_online() -> bool:
        listing = call("GET", "/api/v1/admin/workers")
        items = listing["items"] if isinstance(listing, dict) else listing  # type: ignore[index]
        return any(w["builtin"] and w["online"] for w in items)  # type: ignore[union-attr]

    wait_for("the built-in worker", builtin_online)
    print("smoke: built-in worker online")


if __name__ == "__main__":
    main(sys.argv[1])
