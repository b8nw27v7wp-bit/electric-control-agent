"""设备档案的编解码与校验。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from switchboard.devices.profile import DeviceProfile, PointSpec, parse_duration
from switchboard.errors import ProfileError
from switchboard.models import DataType, PointKind


def make_spec(**overrides) -> PointSpec:
    base = {
        "name": "x",
        "kind": PointKind.HOLDING_REGISTER,
        "address": 0,
        "dtype": DataType.UINT16,
    }
    base.update(overrides)
    return PointSpec(**base)


def test_parse_duration_units() -> None:
    assert parse_duration("500ms") == timedelta(milliseconds=500)
    assert parse_duration("5s") == timedelta(seconds=5)
    assert parse_duration("2m") == timedelta(minutes=2)
    assert parse_duration(1.5) == timedelta(seconds=1.5)


def test_parse_duration_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_scaled_uint16_roundtrip() -> None:
    spec = make_spec(scale=0.1, unit="V")
    assert spec.decode([2200]) == pytest.approx(220.0)
    assert spec.encode(220.0) == [2200]


def test_int16_negative_roundtrip() -> None:
    spec = make_spec(dtype=DataType.INT16)
    assert spec.decode([0xFFFF]) == -1
    assert spec.encode(-1) == [0xFFFF]


def test_float32_roundtrip() -> None:
    spec = make_spec(dtype=DataType.FLOAT32)
    words = spec.encode(3.2)
    assert len(words) == 2
    assert spec.decode(words) == pytest.approx(3.2, rel=1e-6)


def test_bit_point_rejects_register_dtype() -> None:
    with pytest.raises(ValueError, match="dtype=bool"):
        PointSpec(name="c", kind=PointKind.COIL, address=0, dtype=DataType.UINT16)


def test_register_point_rejects_bool_dtype() -> None:
    with pytest.raises(ValueError, match="不能用 dtype=bool"):
        PointSpec(
            name="r", kind=PointKind.HOLDING_REGISTER, address=0, dtype=DataType.BOOL
        )


def test_readonly_kind_cannot_be_marked_writable() -> None:
    with pytest.raises(ValueError, match="只读区"):
        PointSpec(
            name="r",
            kind=PointKind.INPUT_REGISTER,
            address=0,
            dtype=DataType.UINT16,
            writable=True,
        )


def test_encode_rejects_out_of_range() -> None:
    spec = make_spec(min_value=0, max_value=100)
    with pytest.raises(ProfileError):
        spec.encode(150)


def test_out_of_range_detects_bad_reading() -> None:
    spec = make_spec(min_value=0, max_value=100)
    assert spec.out_of_range(120) is True
    assert spec.out_of_range(50) is False


def test_min_interval_floor_enforced() -> None:
    with pytest.raises(ValueError, match="机械寿命"):
        make_spec(min_interval="10ms")


def test_overlapping_points_rejected() -> None:
    with pytest.raises(ValueError, match="地址重叠"):
        DeviceProfile.model_validate(
            {
                "id": "board",
                "transport": {"kind": "mock"},
                "points": {
                    "wide": {
                        "kind": "holding_register",
                        "address": 0,
                        "dtype": "uint32",
                    },
                    "narrow": {
                        "kind": "holding_register",
                        "address": 1,
                        "dtype": "uint16",
                    },
                },
            }
        )


def test_profile_injects_point_names() -> None:
    profile = DeviceProfile.model_validate(
        {
            "id": "board",
            "transport": {"kind": "mock"},
            "points": {"r1": {"kind": "coil", "address": 0, "dtype": "bool"}},
        }
    )
    assert profile.points["r1"].name == "r1"


def test_unknown_point_lists_alternatives() -> None:
    profile = DeviceProfile.model_validate(
        {
            "id": "board",
            "transport": {"kind": "mock"},
            "points": {
                "r1": {"kind": "coil", "address": 0, "dtype": "bool"},
                "r2": {"kind": "coil", "address": 1, "dtype": "bool"},
            },
        }
    )
    with pytest.raises(ProfileError, match="r1"):
        profile.spec("nope")
