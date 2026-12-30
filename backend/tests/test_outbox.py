from uuid import uuid4

import pytest
from infrapulse.messaging.envelope import Envelope, Kind, WorkRef
from infrapulse.messaging.publisher import Route


def test_outbox_envelope_round_trip() -> None:
    envelope = Envelope(uuid4(), WorkRef(uuid4(), Kind.CHECK, uuid4()), 2)
    assert Envelope.from_wire(envelope.to_wire()) == envelope


@pytest.mark.parametrize(
    "extra",
    [
        {"v": 2},
        {"v": True},
        {"generation": False},
        {"generation": 2**63},
        {"generation": -1},
        {"outbox_id": "bad-id"},
        {"kind": "unknown"},
        {"secret": "unexpected"},
    ],
)
def test_outbox_rejects_malformed_envelopes(extra: dict[str, object]) -> None:
    envelope = Envelope(uuid4(), WorkRef(uuid4(), Kind.DELIVERY, uuid4()), 0)
    with pytest.raises(ValueError):
        Envelope.from_wire(envelope.to_wire() | extra)


def test_outbox_routes_use_existing_queues() -> None:
    assert Route("control", "fixture.consume").queue == "control"
    with pytest.raises(ValueError):
        Route("unknown", "fixture.consume")
