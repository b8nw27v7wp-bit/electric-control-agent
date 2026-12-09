"""设备注册表：按 id 查找设备，并负责批量连接/关闭。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping

from switchboard.devices.device import Device
from switchboard.devices.profile import DeviceProfile
from switchboard.errors import ProfileError, TransportError
from switchboard.transport.base import Seedable, TransportFactory

#: 启动连接失败后的有界重试。总等待远小于一个现场操作，不拖慢启动。
_CONNECT_ATTEMPTS = 2
_CONNECT_RETRY_DELAY_S = 0.05


def _apply_initial(device: Device) -> None:
    """把档案里的 `transport.initial` 预置进可 seeding 的传输层。"""
    initial = device.profile.transport.initial
    if not initial or not isinstance(device.transport, Seedable):
        return
    for name, value in initial.items():
        spec = device.spec(name)
        device.transport.seed_words(
            spec.kind,
            spec.address,
            spec.encode(value, word_order=device.profile.word_order),
        )


class DeviceRegistry:
    def __init__(self, devices: Mapping[str, Device]) -> None:
        self._devices = dict(devices)

    # -- 构造 -------------------------------------------------------------- #

    @classmethod
    def build(
        cls,
        profiles: Mapping[str, DeviceProfile],
        factory: TransportFactory,
    ) -> DeviceRegistry:
        """按档案构造设备。`factory` 决定用哪种传输层——测试时换成 mock 即可。"""
        devices: dict[str, Device] = {}
        for device_id, profile in profiles.items():
            if device_id != profile.id:
                raise ProfileError(f"注册键 {device_id} 与档案 id {profile.id} 不一致")
            device = Device(profile, factory(profile.transport))
            _apply_initial(device)
            devices[device_id] = device
        return cls(devices)

    # -- 查询 -------------------------------------------------------------- #

    def get(self, device_id: str) -> Device:
        try:
            return self._devices[device_id]
        except KeyError:
            known = "、".join(sorted(self._devices)) or "（无）"
            raise ProfileError(f"没有设备 {device_id!r}；已注册: {known}") from None

    def ids(self) -> list[str]:
        return sorted(self._devices)

    def all(self) -> list[Device]:
        return [self._devices[k] for k in sorted(self._devices)]

    def __contains__(self, device_id: object) -> bool:
        return device_id in self._devices

    def __iter__(self) -> Iterator[Device]:
        return iter(self.all())

    def __len__(self) -> int:
        return len(self._devices)

    # -- 生命周期 ---------------------------------------------------------- #

    async def connect_all(
        self,
        *,
        attempts: int = _CONNECT_ATTEMPTS,
        delay_s: float = _CONNECT_RETRY_DELAY_S,
    ) -> dict[str, str | None]:
        """并发连接。返回 `device_id → 错误信息（None 表示成功）`。

        单台失败不阻断其他设备——一套系统里总有一台在检修。

        `connect()` 失败后会做**有界**重试，并用 `Device.probe()` 确认设备是否
        其实可达：部分传输层在首次读写时惰性建链，`connect()` 失败并不等于
        设备离线。重试只等几十毫秒，不拖慢启动；最终仍失败则如实返回错误。
        """

        async def _connect(device: Device) -> tuple[str, str | None]:
            last_error: str | None = None
            for attempt in range(max(attempts, 1)):
                try:
                    await device.connect()
                    return device.id, None
                except TransportError as exc:
                    last_error = str(exc)
                if await device.probe():
                    return device.id, None
                if attempt + 1 < attempts:
                    await asyncio.sleep(delay_s)
            return device.id, last_error

        results = await asyncio.gather(*(_connect(d) for d in self.all()))
        return dict(results)

    async def close_all(self) -> None:
        await asyncio.gather(*(d.close() for d in self.all()), return_exceptions=True)

    # -- 描述 -------------------------------------------------------------- #

    def describe(self) -> str:
        return "\n\n".join(d.profile.describe() for d in self.all())
