"""Unit tests for password hashing and API-key helpers."""

from __future__ import annotations

import hashlib
import re

from api.auth import hash_api_key
from api.auth_routes import (
    generate_api_key,
    hash_password,
    password_needs_rehash,
    verify_password,
)


def test_password_hash_round_trip():
    stored = hash_password("SecurePass123!")

    assert stored.startswith("$argon2id$")
    assert verify_password("SecurePass123!", stored) is True
    assert verify_password("wrong-password", stored) is False


def test_password_hashes_are_salted():
    first = hash_password("same-password")
    second = hash_password("same-password")

    assert first != second
    assert verify_password("same-password", first) is True
    assert verify_password("same-password", second) is True


def test_legacy_salted_sha256_hash_is_accepted():
    salt = "legacy-salt"
    legacy_hash = hashlib.sha256(("LegacyPass123!" + salt).encode()).hexdigest()
    stored = f"{salt}:{legacy_hash}"

    assert verify_password("LegacyPass123!", stored) is True
    assert verify_password("wrong-password", stored) is False
    assert password_needs_rehash(stored) is True


def test_argon2_hash_does_not_need_rehash():
    stored = hash_password("SecurePass123!")

    assert password_needs_rehash(stored) is False


def test_malformed_password_hash_is_rejected():
    assert verify_password("anything", "not-a-valid-hash") is False
    assert verify_password("anything", "") is False


def test_generate_api_key_shape_and_hash():
    raw_key, prefix, key_hash = generate_api_key()

    assert raw_key.startswith("cs_")
    assert prefix.startswith("cs_")
    assert len(prefix) == len("cs_") + 8
    assert raw_key.startswith(prefix)
    assert key_hash == hash_api_key(raw_key)
    assert re.fullmatch(r"[0-9a-f]{64}", key_hash)


def test_generated_api_keys_are_unique():
    keys = {generate_api_key()[0] for _ in range(20)}

    assert len(keys) == 20
