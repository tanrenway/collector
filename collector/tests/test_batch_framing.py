"""Batch fragmentation sizes records once (sync audit A17) and frames exactly as before."""

import random
import uuid

import pytest
from tanren_collector import protocol
from tanren_collector.protocol import batches, encoded

IDENTITY = {"login": "1", "server": "S", "broker": "B", "currency": "USD", "mode": "hedging"}


def reference(records, start="a", end="b"):
    """The previous framing: re-encode the whole fragment for every record (quadratic)."""
    template = {
        "protocol": "mt5-v2",
        "identity": IDENTITY,
        "history_start": start,
        "scanned_until": start,
        "collector_version": protocol.VERSION,
        "sync_job_id": None,
    }
    fragments, current = [], []
    for record in records:
        candidate = {**template, "batch_id": str(uuid.uuid4()), "records": current + [record]}
        if len(current) >= 500 or len(encoded(candidate)) > 1_400_000:
            fragments.append(current)
            current = []
        current.append(record)
    fragments.append(current)
    return fragments


@pytest.mark.parametrize(
    ("count", "width"),
    [(0, 0), (1, 10), (500, 10), (501, 10), (1200, 10), (40, 60000), (300, 9000), (3, 690000)],
)
def test_fragments_match_the_previous_framing(count, width):
    random.seed(count)
    # Multi-byte text: sizes are encoded bytes, not characters.
    records = [
        {"kind": "deal", "ticket": str(i), "comment": "ж" * random.randint(0, width)}  # noqa: S311
        for i in range(count)
    ]
    framed = batches(IDENTITY, records, "a", "b")
    assert [b["records"] for b in framed] == reference(records)
    assert all(len(encoded(b)) <= 1_400_000 for b in framed)
    assert framed[-1]["scanned_until"] == "b"


def test_a_record_too_large_for_any_fragment_is_refused():
    with pytest.raises(RuntimeError, match="SOURCE_RECORD_TOO_LARGE"):
        batches(IDENTITY, [{"comment": "x" * 1_400_000}], "a", "b")
