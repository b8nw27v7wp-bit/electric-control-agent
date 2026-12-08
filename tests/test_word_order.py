"""档案级字序（M6.1）与地址基准核对用的编解码行为。

字序写错不会让通信失败，只会让读数差几个数量级——所以这里既验编解码，
也验 `Device` 是否真的把档案里的 `word_order` 传给了编解码器。
"""

from __future__ import annotations

import struct

import pytest
from support import make_rig

from switchboard.devices.profile import DeviceProfile, PointSpec
from switchboard.models import DataType, DeviceCommand, PointKind, WordOrder


def make_spec(**overrides) -> PointSpec:
    base = {
        "name": "x",
        "kind": PointKind.HOLDING_REGISTER,
        "address": 0,
        "dtype": DataType.FLOAT32,
    }
    base.update(overrides)
    return PointSpec(**base)


def big_words(value: float) -> list[int]:
    return list(struct.unpack(">HH", struct.pack(">f", value)))


def test_float32_big_word_order_is_default_and_unchanged() -> None:
    spec = make_spec()
    words = big_words(3.2)

    assert spec.encode(3.2) == words
    assert spec.decode(words) == pytest.approx(3.2, rel=1e-6)


def test_float32_little_word_order_swaps_words_only() -> None:
    spec = make_spec()
    high, low = big_words(3.2)

    assert spec.encode(3.2, word_order=WordOrder.LITTLE) == [low, high]
    assert spec.decode([low, high], word_order=WordOrder.LITTLE) == pytest.approx(
        3.2, rel=1e-6
    )
    # 用反了字序必须读出差几个数量级的值，而不是悄悄成功
    assert spec.decode([low, high], word_order=WordOrder.BIG) != pytest.approx(
        3.2, rel=1e-3
    )


def test_int32_little_word_order_roundtrip() -> None:
    spec = make_spec(dtype=DataType.INT32)

    words = spec.encode(-123456, word_order=WordOrder.LITTLE)

    assert spec.decode(words, word_order=WordOrder.LITTLE) == -123456
    assert words == list(reversed(spec.encode(-123456, word_order=WordOrder.BIG)))


def test_uint32_little_word_order_roundtrip() -> None:
    spec = make_spec(dtype=DataType.UINT32)

    words = spec.encode(0x12345678, word_order=WordOrder.LITTLE)

    assert words == [0x5678, 0x1234]
    assert spec.decode(words, word_order=WordOrder.LITTLE) == 0x12345678


def test_word_order_does_not_affect_16_bit_points() -> None:
    spec = make_spec(dtype=DataType.UINT16)

    assert spec.encode(0x1234, word_order=WordOrder.LITTLE) == [0x1234]
    assert spec.decode([0x1234], word_order=WordOrder.LITTLE) == 0x1234


LITTLE_PROFILE = {
    "id": "board",
    "word_order": "little",
    "transport": {"kind": "mock", "initial": {"power": 3.2}},
    "points": {
        "power": {
            "kind": "holding_register",
            "address": 100,
            "dtype": "float32",
            "unit": "kW",
        }
    },
}


async def test_device_applies_profile_word_order_on_read_and_write() -> None:
    gateway, registry, factory = make_rig(profile=LITTLE_PROFILE)
    await registry.connect_all()

    reading = await gateway.read("board", "power")
    assert reading.value == pytest.approx(3.2, rel=1e-6)
    # 初值经 registry 预置，也必须按 little 字序落到总线
    assert reading.raw == [0xCCCD, 0x404C]  # 3.2f 的低字在前

    receipt = await gateway.write(
        DeviceCommand(device_id="board", point="power", value=1.5, actor="test")
    )
    assert receipt.verified is True

    kind, address, words = factory.created[0].write_log[-1]
    assert (kind, address) == (PointKind.HOLDING_REGISTER, 100)
    assert words == list(reversed(big_words(1.5)))


def test_profile_defaults_to_big_and_exclusive() -> None:
    profile = DeviceProfile.model_validate(
        {
            "id": "board",
            "transport": {"kind": "mock"},
            "points": {"r1": {"kind": "coil", "address": 0, "dtype": "bool"}},
        }
    )

    assert profile.word_order is WordOrder.BIG
    assert profile.exclusive_write is True
