"""Modbus RTU（串口）传输层。

现场踩过的三个坑，实现里都有对应处理：

1. **串口独占。** 同一 COM 口不能被两个 client 同时打开。多设备共享一条
   RS-485 总线时，`SerialBusPool` 按串口参数复用同一个 client，靠 `unit_id`
   区分从站；同一串口上的帧也共用一把锁，避免两个设备的请求交错。
2. **帧间隔。** 9600 波特率下帧间需要 ≥3.5 字符时间，pymodbus 的 RTU framer
   已处理，这里不自己拼帧。
3. **重试。** 读失败可以重试（重连后重发）；写命令**绝不重放**——
   "没发出去"和"发出去了没回应"在总线上无法区分，重放可能让物理动作执行两次。

一个 transport 实例对应一台从站（一个 `unit_id`），但底层 client 可以与
同一串口上的其他从站共享。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from switchboard.errors import ProfileError, TransportUnavailable
from switchboard.models import PointKind
from switchboard.transport._modbus import ClientFactory, ModbusTransportBase
from switchboard.transport.base import TransportConfig

DEFAULT_BAUDRATE = 9600


class SerialBus:
    """一条串行总线（一个 COM 口）上的共享状态。"""

    def __init__(self, key: tuple[Any, ...], port: str) -> None:
        self.key = key
        self.port = port
        #: 同一总线上的所有从站共用这把锁，保证帧不交错。
        self.lock = asyncio.Lock()
        self.client: Any | None = None
        self.refs = 0

    def client_or_create(self, factory: ClientFactory) -> Any:
        if self.client is None:
            self.client = factory()
        return self.client

    def disconnect(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            with suppress(Exception):  # 关串口失败不该掩盖原始错误
                client.close()


def _bus_key(config: TransportConfig) -> tuple[Any, ...]:
    """串口参数完全一致才能共享 client；帧格式不同必须重新打开。"""
    return (
        config.serial_port,
        config.baudrate,
        config.bytesize,
        config.parity,
        config.stopbits,
        config.timeout_s,
    )


class SerialBusPool:
    """按串口复用 client，引用计数归零时关闭串口。"""

    def __init__(self) -> None:
        self._buses: dict[tuple[Any, ...], SerialBus] = {}
        self._port_key: dict[str, tuple[Any, ...]] = {}

    def acquire(self, config: TransportConfig) -> SerialBus:
        """取一条总线并加引用。同一串口配置冲突时在装载期直接报错。"""
        port = config.serial_port or ""
        key = _bus_key(config)
        owner = self._port_key.get(port)
        if owner is not None and owner != key:
            raise ProfileError(
                f"串口 {port} 已按 {owner} 打开，与当前配置 {key} 不一致；"
                "同一串口上的设备必须使用相同的波特率与帧格式"
            )
        bus = self._buses.get(key)
        if bus is None:
            bus = SerialBus(key, port)
            self._buses[key] = bus
            self._port_key[port] = key
        bus.refs += 1
        return bus

    def release(self, bus: SerialBus) -> None:
        bus.refs -= 1
        if bus.refs > 0:
            return
        # 只移除自己这一条登记：close_all()/reset 之后同 key 可能已有新 bus，
        # 释放陈旧 bus 不能把新 bus 的 _buses/_port_key 一起删掉。
        if self._buses.get(bus.key) is bus:
            del self._buses[bus.key]
            if self._port_key.get(bus.port) == bus.key:
                self._port_key.pop(bus.port, None)
        bus.disconnect()

    def close_all(self) -> None:
        for bus in list(self._buses.values()):
            bus.refs = 0
            bus.disconnect()
        self._buses.clear()
        self._port_key.clear()

    def __len__(self) -> int:
        return len(self._buses)


_DEFAULT_POOL: SerialBusPool | None = None


def default_bus_pool() -> SerialBusPool:
    """进程级默认总线池。同一串口上的设备自动共享 client。"""
    global _DEFAULT_POOL
    if _DEFAULT_POOL is None:
        _DEFAULT_POOL = SerialBusPool()
    return _DEFAULT_POOL


def reset_default_bus_pool() -> None:
    """关闭并清空默认总线池。测试用，生产不需要。"""
    global _DEFAULT_POOL
    if _DEFAULT_POOL is not None:
        _DEFAULT_POOL.close_all()
    _DEFAULT_POOL = None


class ModbusRtuTransport(ModbusTransportBase):
    """Modbus RTU 传输层。一个实例对应一个 `unit_id`，client 按串口共享。"""

    def __init__(
        self,
        config: TransportConfig,
        client_factory: ClientFactory | None = None,
        pool: SerialBusPool | None = None,
    ) -> None:
        super().__init__(config, client_factory)
        self._pool = pool if pool is not None else default_bus_pool()
        self._bus: SerialBus | None = self._pool.acquire(config)
        # 覆盖基类的单机锁：同一物理总线上的帧必须串行
        self._lock = self._bus.lock

    def _attach(self) -> None:
        """`close()` 之后重新取回总线。

        `close()` 只释放引用、不把实例永久报废：同一进程 stop→start 时
        RTU 设备必须能重连（TCP 本来就可以）。在进入锁之前同步完成，
        避免持锁期间换锁带来的交错。
        """
        if self._bus is None:
            self._bus = self._pool.acquire(self._config)
            self._lock = self._bus.lock

    @property
    def connected(self) -> bool:
        """以**总线上的共享 client** 为准，而不是本实例的缓存引用。

        同一串口上的另一个从站读超时后会丢弃并重建 client；本实例的
        `_client` 这时已经陈旧。继续报告「已连接」会让下一次写直接落到
        已关闭的 client 上，而写命令不会重试。这里让状态如实反映共享总线。
        """
        bus = self._bus
        client = bus.client if bus is not None else None
        return (
            bus is not None
            and self._connected
            and self._client is not None
            and client is not None
            and self._client is client
            and bool(getattr(client, "connected", True))
        )

    async def connect(self) -> None:
        self._attach()
        await super().connect()

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        self._attach()
        return await super().read(kind, address, count)

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        self._attach()
        await super().write(kind, address, values)

    async def _connect_locked(self) -> None:
        """连接前先丢掉可能被同总线兄弟从站替换掉的陈旧 client。"""
        if not self.connected:
            self._client = None
        await super()._connect_locked()

    def _make_client(self) -> Any:
        if self._bus is None:  # pragma: no cover - _attach 保证不会走到
            raise TransportUnavailable(f"{self._where()} 尚未附着到串口总线")
        return self._bus.client_or_create(self._create_client)

    def _create_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        try:
            from pymodbus.client import AsyncModbusSerialClient
        except ImportError as exc:  # pragma: no cover - 可选依赖
            raise TransportUnavailable("需要 pymodbus：pip install -e '.[modbus]'") from exc
        try:
            return AsyncModbusSerialClient(
                port=self._config.serial_port or "",
                baudrate=self._config.baudrate or DEFAULT_BAUDRATE,
                bytesize=self._config.bytesize,
                parity=self._config.parity,
                stopbits=self._config.stopbits,
                timeout=self._config.timeout_s,
                # 重试由传输层显式控制，且写命令不重放
                retries=0,
            )
        except RuntimeError as exc:
            # pymodbus 3.x 在缺 pyserial 时于构造期抛 RuntimeError。
            # 这是环境缺依赖，不是协议错误；归一化后由 registry 按设备报错，
            # 而不是让整个 Runtime.start() 崩掉。
            raise TransportUnavailable(
                f"{self._where()} 串口客户端不可用（通常是缺 pyserial）: {exc}"
            ) from exc

    async def _discard(self, client: Any) -> None:
        """丢掉坏连接但保留总线与引用，下次操作重建 client。"""
        if self._bus is not None:
            self._bus.disconnect()

    async def close(self) -> None:
        """关闭本从站的连接；总线上的最后一个从站关闭时才释放串口。

        可重复调用，且**不**让实例报废：下一次读写会重新附着到总线（`_attach`）。
        """
        async with self._lock:
            # 不在这里关 client：同一总线上可能还有别的从站在用
            self._client = None
            self._connected = False
            bus, self._bus = self._bus, None
        if bus is not None:
            self._pool.release(bus)
