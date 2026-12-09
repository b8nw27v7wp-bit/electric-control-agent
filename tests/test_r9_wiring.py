"""R9：把未接线能力接上（poller 缩范围、probe 重试、影子清理）。

这些用例只验证「能力真的被生产路径调用」，不重复各自的单元语义。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from switchboard.config import build_runtime
from switchboard.devices.profile import DeviceProfile
from switchboard.devices.registry import DeviceRegistry
from switchboard.errors import TransportUnavailable
from switchboard.models import PointKind
from switchboard.settings import (
    AuditSettings,
    RuntimeSettings,
    StateRefreshSettings,
)
from switchboard.transport.base import TransportConfig
from switchboard.transport.mock import MockTransportFactory

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# poller：点数超过阈值时缩范围
# --------------------------------------------------------------------------- #


def test_poller_narrows_scope_when_point_count_exceeds_threshold(tmp_path) -> None:
    config_dir = tmp_path / "config"
    shutil.copytree(ROOT / "config", config_dir)
    runtime_path = config_dir / "runtime.yaml"
    data = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    data["state_refresh"]["mode"] = "poll"
    data["state_refresh"]["max_full_poll_points"] = 5
    runtime_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    runtime = build_runtime(config_dir, factory=MockTransportFactory())
    poller = runtime.poller

    assert poller is not None
    points = set(poller.points)
    all_points = {
        (device.id, spec.name)
        for device in runtime.registry.all()
        for spec in device.profile.points.values()
    }
    assert len(points) < len(all_points), "超过阈值后不能再全量刷新"
    assert ("energy_meter", "main_breaker") in points, "互锁条件点必须保持新鲜"
    assert ("relay_board_1", "relay_1") in points, "可写点要保留在轮询范围内"
    assert ("energy_meter", "voltage_l_n") not in points, "只读观测点被跳过"
    assert ("energy_meter", "power_total") not in points


def test_poller_keeps_all_points_below_threshold(tmp_path) -> None:
    config_dir = tmp_path / "config"
    shutil.copytree(ROOT / "config", config_dir)
    runtime_path = config_dir / "runtime.yaml"
    data = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    data["state_refresh"]["mode"] = "poll"
    data["state_refresh"]["max_full_poll_points"] = 200
    runtime_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    runtime = build_runtime(config_dir, factory=MockTransportFactory())

    assert runtime.poller is not None
    assert {
        (device.id, spec.name)
        for device in runtime.registry.all()
        for spec in device.profile.points.values()
    } == set(runtime.poller.points)


# --------------------------------------------------------------------------- #
# Runtime.stop：设备关闭后清空影子状态
# --------------------------------------------------------------------------- #


async def test_runtime_stop_forgets_shadow_state() -> None:
    settings = RuntimeSettings(
        state_refresh=StateRefreshSettings(mode="pull"),
        audit=AuditSettings(enabled=False),
    )
    runtime = build_runtime(ROOT / "config", factory=MockTransportFactory(), settings=settings)
    await runtime.start()
    assert len(runtime.shadow) > 0

    await runtime.stop()

    assert len(runtime.shadow) == 0, "设备已关闭，读数不能再作为当前状态"


# --------------------------------------------------------------------------- #
# registry.connect_all：有界重试 + Device.probe()
# --------------------------------------------------------------------------- #


class _LazyTransport:
    """connect() 永远失败、首次 read 才建链的传输层。"""

    def __init__(self, config: TransportConfig) -> None:
        self._config = config
        self._connected = False
        self.connect_calls = 0

    @property
    def config(self) -> TransportConfig:
        return self._config

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self.connect_calls += 1
        raise TransportUnavailable("首次连接失败：惰性建链")

    async def close(self) -> None:
        self._connected = False

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        self._connected = True
        return [0] * count

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        self._connected = True


class _DeadTransport(_LazyTransport):
    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        raise TransportUnavailable("设备确实不在线")


def _profile(device_id: str) -> DeviceProfile:
    return DeviceProfile.model_validate(
        {
            "id": device_id,
            "transport": {"kind": "mock"},
            "points": {"p": {"kind": "coil", "address": 0, "dtype": "bool"}},
        }
    )


async def test_connect_all_probes_lazily_connected_device() -> None:
    transports: list[_LazyTransport] = []

    def factory(config: TransportConfig) -> _LazyTransport:
        transport = _LazyTransport(config)
        transports.append(transport)
        return transport

    registry = DeviceRegistry.build({"lazy": _profile("lazy")}, factory)  # type: ignore[arg-type]

    results = await registry.connect_all(attempts=2, delay_s=0)

    assert results == {"lazy": None}
    assert registry.get("lazy").connected is True
    assert transports[0].connect_calls == 1


async def test_connect_all_reports_failure_after_bounded_retries() -> None:
    transports: list[_DeadTransport] = []

    def factory(config: TransportConfig) -> _DeadTransport:
        transport = _DeadTransport(config)
        transports.append(transport)
        return transport

    registry = DeviceRegistry.build({"dead": _profile("dead")}, factory)  # type: ignore[arg-type]

    results = await registry.connect_all(attempts=3, delay_s=0)

    assert results["dead"], "最终仍失败要如实返回错误"
    assert transports[0].connect_calls == 3, "重试必须有界"
    assert registry.get("dead").connected is False
