from datetime import datetime, timezone

import pytest

from hotvect.parameter_store import make_parameter_id, parameter_cutoff

CUTOFF = datetime(2000, 10, 26, 0, 30, tzinfo=timezone.utc)
PARAMETER_ID = "training_cutoff_time_20001026T003000Z-attempt-2.0_1"


def test_parameter_id_round_trip():
    assert make_parameter_id(CUTOFF, "attempt-2.0_1") == PARAMETER_ID
    assert parameter_cutoff(PARAMETER_ID) == CUTOFF


@pytest.mark.parametrize(
    "value",
    [
        "arbitrary",
        "training_cutoff_time_20001026T003000Z",
        "training_cutoff_time_20001026T003000Z-",
        "training_cutoff_time_20000230T003000Z-attempt",
        "training_cutoff_time_20001026T003000Z-attempt/1",
    ],
)
def test_rejects_nonconventional_parameter_ids(value):
    with pytest.raises(ValueError):
        parameter_cutoff(value)


def test_rejects_subsecond_cutoff_without_truncating_it():
    with pytest.raises(ValueError, match="whole-second"):
        make_parameter_id(CUTOFF.replace(microsecond=1), "attempt")
