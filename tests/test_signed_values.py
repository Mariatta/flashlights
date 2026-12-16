"""The suite stamps every signed value a second after the last (the
``every_signature_in_a_later_second`` fixture in ``conftest.py``)."""

import time

from django.core import signing


def test_two_signatures_of_one_value_differ():
    """What a clock tick does once in a while, on every run: a test that
    signs its own copy of a link cannot pass by matching the page's."""
    assert signing.dumps({"i": 1}) != signing.dumps({"i": 1})


def test_each_signature_is_one_second_after_the_last(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.5)
    signer = signing.TimestampSigner()
    stamps = [signing.b62_decode(signer.timestamp()) for _ in range(3)]
    # The first is already a second ahead of the clock, so it differs
    # from a value signed before the test began.
    assert stamps == [1_800_000_001, 1_800_000_002, 1_800_000_003]


def test_a_signed_value_still_reads_back():
    for _ in range(4):
        token = signing.dumps({"i": 1}, salt="a")
    # The fourth of this test, so stamped four seconds ahead of the
    # clock: it reads back, and is not expired however short its life,
    # even when a second ticks over before it is read.
    assert signing.loads(token, salt="a") == {"i": 1}
    assert signing.loads(token, salt="a", max_age=1) == {"i": 1}
    assert signing.loads(token, salt="a", max_age=-1) == {"i": 1}


def test_a_test_can_hold_the_clock_still(monkeypatch):
    stamp = signing.b62_encode(1_800_000_000)
    monkeypatch.setattr(signing.TimestampSigner, "timestamp", lambda self: stamp)
    assert signing.dumps({"i": 1}) == signing.dumps({"i": 1})
