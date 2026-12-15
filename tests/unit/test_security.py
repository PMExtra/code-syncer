"""Password hashing with the production parameters (design §12, §16.1)."""

from __future__ import annotations

import pytest
from argon2 import PasswordHasher

from code_syncer.server import security


@pytest.mark.production_password_hash
def test_passwords_hashed_with_production_argon2id_req_team_03() -> None:
    encoded = security.hash_password("correct horse battery")
    defaults = PasswordHasher()
    assert encoded.startswith(
        f"$argon2id$v=19$m={defaults.memory_cost},t={defaults.time_cost},p={defaults.parallelism}$"
    )
    # Not below OWASP's minimum for Argon2id, whatever a future argon2-cffi defaults to.
    assert defaults.memory_cost >= 19456 and defaults.time_cost >= 2
    assert security.verify_password(encoded, "correct horse battery")
    assert not security.verify_password(encoded, "wrong")
    assert not security.verify_password(None, "correct horse battery")
    assert not security.verify_password("not-a-hash", "correct horse battery")
