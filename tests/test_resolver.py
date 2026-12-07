"""信号别名层：白名单、别名、装载期校验。"""

from __future__ import annotations

import pytest

from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.devices.resolver import DeviceResolver, SignalConfig
from switchboard.errors import SignalError
from switchboard.transport.mock import MockTransportFactory

PROFILE = {
    "id": "board",
    "transport": {"kind": "mock"},
    "points": {
        "r1": {"kind": "coil", "address": 0, "dtype": "bool"},
        "r2": {"kind": "coil", "address": 1, "dtype": "bool"},
    },
}


def registry() -> DeviceRegistry:
    profile = DeviceProfile.model_validate(PROFILE)
    return DeviceRegistry.build({"board": profile}, MockTransportFactory())


def test_resolves_by_name_and_alias() -> None:
    reg = registry()
    resolver = DeviceResolver(
        SignalConfig.model_validate(
            {
                "signals": {
                    "living_light": {
                        "device": "board",
                        "point": "r1",
                        "aliases": ["客厅灯"],
                    }
                }
            }
        ),
        reg,
    )

    device, spec = resolver.resolve("living_light")
    assert device.id == "board"
    assert spec.name == "r1"

    aliased_device, aliased_spec = resolver.resolve("客厅灯")
    assert (aliased_device.id, aliased_spec.name) == ("board", "r1")


def test_unknown_signal_lists_available_names() -> None:
    reg = registry()
    resolver = DeviceResolver(
        SignalConfig.model_validate(
            {"signals": {"living_light": {"device": "board", "point": "r1"}}}
        ),
        reg,
    )

    with pytest.raises(SignalError) as excinfo:
        resolver.resolve("garage_light")

    assert "garage_light" in str(excinfo.value)
    assert "living_light" in str(excinfo.value)


def test_binding_to_missing_point_fails_at_load() -> None:
    reg = registry()
    with pytest.raises(SignalError, match="不存在的点"):
        DeviceResolver(
            SignalConfig.model_validate(
                {"signals": {"ghost": {"device": "board", "point": "nope"}}}
            ),
            reg,
        )


def test_binding_to_missing_device_fails_at_load() -> None:
    reg = registry()
    with pytest.raises(SignalError, match="不存在的设备"):
        DeviceResolver(
            SignalConfig.model_validate(
                {"signals": {"ghost": {"device": "nope", "point": "r1"}}}
            ),
            reg,
        )


def test_duplicate_alias_rejected() -> None:
    with pytest.raises(ValueError, match="信号名重复"):
        SignalConfig.model_validate(
            {
                "signals": {
                    "a": {"device": "board", "point": "r1", "aliases": ["b"]},
                    "b": {"device": "board", "point": "r2"},
                }
            }
        )


def test_catalog_marks_readonly_signals() -> None:
    reg = registry()
    resolver = DeviceResolver(
        SignalConfig.model_validate(
            {"signals": {"lamp": {"device": "board", "point": "r1"}}}
        ),
        reg,
    )

    catalog = resolver.catalog()
    assert "lamp" in catalog
    assert "可写" in catalog
