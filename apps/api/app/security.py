import hashlib
import secrets
import time
from collections import OrderedDict
from functools import cache
from threading import Lock

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from redis import Redis

from app.config import get_settings

_hasher = PasswordHasher()

# Хэш-«пустышка» для выравнивания времени ответа при несуществующем email.
_DUMMY_HASH = _hasher.hash("timing-equalizer-not-a-password")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_CHECK_LOGIN = """
for i, key in ipairs(KEYS) do
    if tonumber(redis.call("GET", key) or "0") >= tonumber(ARGV[i]) then
        return 0
    end
end
for _, key in ipairs(KEYS) do
    if redis.call("INCR", key) == 1 then
        redis.call("EXPIRE", key, ARGV[3])
    end
end
return 1
"""


@cache
def _login_redis(url: str) -> Redis:
    return Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)


class LoginRateLimiter:
    """Independent account and IP limits with shared, expiring production counters."""

    def __init__(self, capacity: int = 4096) -> None:
        self._hits: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._lock = Lock()
        self._capacity = capacity

    def check_and_hit(self, ip: str, account: str, max_attempts: int, window: int) -> bool:
        keys = (f"login:account:{token_digest(account)}", f"login:ip:{token_digest(ip)}")
        limits = (max_attempts, max_attempts * 4)
        settings = get_settings()
        if settings.app_env == "production":
            broker = _login_redis(settings.redis_url)
            arguments = (*keys, *(str(limit) for limit in limits), str(window))
            return broker.eval(_CHECK_LOGIN, len(keys), *arguments) == 1
        now = time.monotonic()
        with self._lock:
            while self._hits and next(iter(self._hits.values()))[0] <= now:
                self._hits.popitem(last=False)
            hits = [self._hits.get(key, (now + window, 0)) for key in keys]
            if any(count >= limit for (_, count), limit in zip(hits, limits, strict=True)):
                return False
            if len(self._hits) + sum(key not in self._hits for key in keys) > self._capacity:
                return False
            for key, (expires, count) in zip(keys, hits, strict=True):
                self._hits[key] = (expires, count + 1)
            return True


login_limiter = LoginRateLimiter()
