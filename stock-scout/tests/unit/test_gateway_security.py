import jwt
import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError

from scout.gateway.security import allow, hash_password, issue_token, read_token, verify_password

SECRET = "s" * 40


def test_password_hash():
    h = hash_password("correct horse battery")
    assert verify_password("correct horse battery", h) and not verify_password("wrong", h)
    assert "$" not in h and h != hash_password("correct horse battery")
    assert not verify_password("x", "garbage")


def test_token_round_trip_and_forgeries():
    assert read_token(issue_token("a", SECRET, 5), SECRET) == "a"
    assert read_token(issue_token("a", SECRET, -1), SECRET) is None  # expired
    assert read_token(issue_token("a", "t" * 40, 5), SECRET) is None  # other key
    unsigned = jwt.encode({"sub": "a", "aud": "stock-scout", "exp": 9_999_999_999}, "", algorithm="none")
    assert read_token(unsigned, SECRET) is None


async def test_rate_limit_counts_and_expires():
    r = FakeAsyncRedis()
    assert [await allow(r, "k", 2, 60, if_down=True) for _ in range(3)] == [True, True, False]
    assert 0 < await r.ttl("rate:k:60") <= 60


@pytest.mark.parametrize("if_down", [True, False])
async def test_rate_limit_without_redis(if_down):
    class Down:
        def pipeline(self, **_):
            raise ConnectionError

    assert await allow(Down(), "k", 1, 60, if_down=if_down) is if_down
