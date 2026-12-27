"""Sign-in by password, for an app that is reached through a browser.

The password is the app's own: generated the first time one is needed, shown once
in the log, and replaceable from Settings. Only its scrypt hash is kept, in a file
only its owner can read.

Signing in is answered with a session cookie (app/core/api_guard.py). Every session
is tied to the password's stamp, so changing the password signs every device out.

Losing the password is recoverable by whoever owns the files: delete the password
file and restart, and a new password is generated and shown.
"""

import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.file_commit import create_private_file

MIN_LENGTH = 12
MAX_LENGTH = 128

# Interactive-login cost: ~0.1 s and 16 MB per attempt on a NAS-class CPU.
SCRYPT_COST = 2 ** 14
SCRYPT_BLOCK_SIZE = 8
SCRYPT_PARALLELISM = 1
HASH_BYTES = 32
SALT_BYTES = 16

# What a generated password is drawn from: letters and digits that can't be mistaken
# for each other when read off a log (no 0/O, 1/l/I), in groups a person can type.
# 20 characters of 57 is ~116 bits; the separator is the symbol the policy asks for.
GENERATED_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
GENERATED_GROUPS = 4
GENERATED_GROUP_LENGTH = 5
GENERATED_SEPARATOR = "-"

MAX_FAILURES = 5
LOCKOUT_SECONDS = 60
# Wrong passwords are counted per client address, for this many addresses at most;
# the one that failed longest ago is forgotten first.
MAX_COUNTED_CLIENTS = 1024

# What a new password may still need, as codes the page translates.
NEEDS_LENGTH = "length"
NEEDS_SHORTER = "shorter"
NEEDS_LOWERCASE = "lowercase"
NEEDS_UPPERCASE = "uppercase"
NEEDS_DIGIT = "digit"
NEEDS_SYMBOL = "symbol"
NEEDS_DIFFERENT = "different"

_TEMPORARY_SUFFIX = ".tmp"


class WrongPassword(Exception):
    pass


class WeakPassword(Exception):
    def __init__(self, missing: list[str]):
        super().__init__(", ".join(missing))
        self.missing = missing


class TooManyAttempts(Exception):
    def __init__(self, seconds_left: float):
        super().__init__(f"{int(seconds_left) + 1} seconds")
        self.seconds_left = int(seconds_left) + 1


def weaknesses(password: str) -> list[str]:
    """What ``password`` still needs, as codes. Empty when it is acceptable."""
    requirements = (
        (len(password) >= MIN_LENGTH, NEEDS_LENGTH),
        (len(password) <= MAX_LENGTH, NEEDS_SHORTER),
        (any(character.islower() for character in password), NEEDS_LOWERCASE),
        (any(character.isupper() for character in password), NEEDS_UPPERCASE),
        (any(character.isdigit() for character in password), NEEDS_DIGIT),
        (any(not character.isalnum() and not character.isspace() for character in password), NEEDS_SYMBOL),
    )
    return [missing for met, missing in requirements if not met]


def generate_password() -> str:
    """A random password that meets the policy it will be held to."""
    while True:
        groups = ("".join(secrets.choice(GENERATED_ALPHABET) for _ in range(GENERATED_GROUP_LENGTH))
                  for _ in range(GENERATED_GROUPS))
        candidate = GENERATED_SEPARATOR.join(groups)
        if not weaknesses(candidate):
            return candidate


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_COST, r=SCRYPT_BLOCK_SIZE,
                          p=SCRYPT_PARALLELISM, dklen=HASH_BYTES)


def _matches(password: str, record: dict) -> bool:
    if len(password) > MAX_LENGTH:
        return False
    computed = _hash(password, bytes.fromhex(record["salt"]))
    return hmac.compare_digest(computed, bytes.fromhex(record["hash"]))


@dataclass
class _Attempts:
    failures: int = 0
    locked_until: float = 0.0


class PasswordLogin:
    """The app's one password, kept as a hash in ``path``."""

    def __init__(self, path: Path):
        self._path = path
        # Also what keeps scrypt to one 16 MB computation at a time.
        self._lock = threading.Lock()
        self._record: Optional[dict] = None
        self._loaded = False
        # Wrong passwords by client address, so one machine guessing does not make
        # every other one wait. Clients that arrive from one address (some proxies,
        # some Docker networks) share a count. In this process only.
        # ponytail: no ceiling across addresses. scrypt and the lock above keep all
        # guessing to about ten a second, which a 12-character password outlasts;
        # add one if sign-in is ever flooded from many addresses.
        self._attempts: dict[str, _Attempts] = {}

    def _load(self) -> Optional[dict]:
        """The stored record, read once, or None when there is none that can be used."""
        if self._loaded:
            return self._record
        try:
            record = json.loads(self._path.read_text(encoding="utf-8"))
            bytes.fromhex(record["salt"])
            bytes.fromhex(record["hash"])
        except (OSError, ValueError, KeyError, TypeError):
            record = None
        self._record, self._loaded = record, True
        return record

    def _store(self, password: str) -> None:
        salt = secrets.token_bytes(SALT_BYTES)
        record = {"salt": salt.hex(), "hash": _hash(password, salt).hex()}
        temporary = self._path.with_name(self._path.name + _TEMPORARY_SUFFIX)
        temporary.unlink(missing_ok=True)
        with create_private_file(temporary) as stream:
            stream.write(json.dumps(record).encode("utf-8"))
        temporary.replace(self._path)
        self._record, self._loaded = record, True

    def ensure_password(self) -> Optional[str]:
        """Create the password if there is none. Returns it only when this call
        created it: the one moment it exists in the clear."""
        with self._lock:
            if self._load() is not None:
                return None
            generated = generate_password()
            self._store(generated)
            return generated

    def stamp(self) -> str:
        """What sessions are tied to: it changes whenever the password does."""
        record = self._load()
        return record["hash"] if record else ""

    def _refuse_while_locked(self, client: str) -> None:
        attempts = self._attempts.get(client)
        seconds_left = attempts.locked_until - time.monotonic() if attempts else 0
        if seconds_left > 0:
            raise TooManyAttempts(seconds_left)

    def _failed(self, client: str) -> None:
        # Taken out and put back, so the dict stays in the order clients last failed.
        attempts = self._attempts.pop(client, None) or _Attempts()
        attempts.failures += 1
        if attempts.failures >= MAX_FAILURES:
            attempts.failures = 0
            attempts.locked_until = time.monotonic() + LOCKOUT_SECONDS
        self._attempts[client] = attempts
        while len(self._attempts) > MAX_COUNTED_CLIENTS:
            del self._attempts[next(iter(self._attempts))]

    def _verify_locked(self, password: str, client: str) -> None:
        self._refuse_while_locked(client)
        record = self._load()
        if record is None or not _matches(password, record):
            self._failed(client)
            raise WrongPassword()
        self._attempts.pop(client, None)

    def verify(self, password: str, client: str = "") -> None:
        """Raises WrongPassword or TooManyAttempts unless ``password`` is the one.
        ``client`` is the address the attempt came from: wrong ones count against it alone."""
        with self._lock:
            self._verify_locked(password, client)

    def change_password(self, current: str, new: str, client: str = "") -> None:
        """Replace the password, which signs every device out."""
        with self._lock:
            self._verify_locked(current, client)
            missing = weaknesses(new)
            if new == current:
                missing.append(NEEDS_DIFFERENT)
            if missing:
                raise WeakPassword(missing)
            self._store(new)
