from datetime import timedelta

from app.services.attempts import AttemptLimiter

from .conftest import berlin

T0 = berlin(2026, 11, 24, 10)


def test_five_failures_lock_then_window_slides():
    lim = AttemptLimiter(limit=5, window=timedelta(minutes=1))
    for i in range(5):
        assert lim.retry_after("hub", T0 + timedelta(seconds=i)) is None
        lim.record_failure("hub", T0 + timedelta(seconds=i))
    wait = lim.retry_after("hub", T0 + timedelta(seconds=10))
    assert wait == timedelta(seconds=50)  # ältester Versuch (T0) fällt nach 60 s heraus
    assert lim.retry_after("hub", T0 + timedelta(seconds=60)) is None
    assert lim.remaining("hub", T0 + timedelta(seconds=60)) == 1


def test_keys_are_independent():
    lim = AttemptLimiter(limit=1)
    lim.record_failure("a", T0)
    assert lim.retry_after("a", T0) is not None
    assert lim.retry_after("b", T0) is None


def test_expired_keys_are_forgotten():
    """Beim Login bestimmt der Angreifer die Schlüssel. Alte dürfen den Speicher nicht füllen."""
    limiter = AttemptLimiter(limit=5)
    start = berlin(2026, 11, 23, 12)
    for i in range(50):
        limiter.record_failure(f"k{i}", start)
    limiter.record_failure("neu", start + timedelta(minutes=2))
    assert set(limiter._failures) == {"neu"}
