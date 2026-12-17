"""Modbus 传输层的共用实现。

pymodbus 的小版本会漂移（`slave` → `device_id`、异常响应从异常变成返回值、
读位结果按字节补齐），所以对 pymodbus 的依赖全部收敛在这个模块里。
`modbus_tcp.py` 与 `modbus_rtu.py` 只负责「怎么造 client」，不重复收发逻辑。

错误映射（上层只认 `switchboard.errors`）：

    超时                          → TransportTimeout
    OSError / 连接被拒 / 断链     → TransportUnavailable
    从站异常码、空响应、长度不符  → ProtocolError

重试策略：**读可以重试，写不重试**。写命令重发可能让物理动作执行两次，
而"发出去了没回应"和"没发出去"在总线上无法区分。传输层只做读重试，
写失败原样上抛，由 gateway 决定告警还是重连。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any

from switchboard.errors import (
    ProtocolError,
    TransportError,
    TransportTimeout,
    TransportUnavailable,
)
from switchboard.models import PointKind
from switchboard.transport.base import TransportConfig

#: 造 client 的函数。测试注入假 client，生产用 pymodbus。
ClientFactory = Callable[[], Any]

#: 读失败后的重试退避基数（秒）。
_BACKOFF_BASE_S = 0.05
_BACKOFF_MAX_S = 0.5

#: Modbus 单帧上限：读线圈/离散量 2000 位，读寄存器 125 个。
_MAX_BIT_COUNT = 2000
_MAX_REGISTER_COUNT = 125

_READ_METHODS: dict[PointKind, str] = {
    PointKind.COIL: "read_coils",
    PointKind.DISCRETE_INPUT: "read_discrete_inputs",
    PointKind.HOLDING_REGISTER: "read_holding_registers",
    PointKind.INPUT_REGISTER: "read_input_registers",
}


def normalize_error(exc: BaseException, where: str = "") -> TransportError:
    """把任意底层异常归一化成 `TransportError` 的子类。

    pymodbus 的异常是可选依赖，这里惰性导入：没装 pymodbus 时仍能构造
    mock 传输层（测试环境不该被硬件依赖绑架）。
    """
    if isinstance(exc, TransportError):
        return exc
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return TransportTimeout(f"{where} 超时" if where else "总线超时")
    if isinstance(exc, (ConnectionError, OSError)):
        message = str(exc) or type(exc).__name__
        return TransportUnavailable(f"{where} 无法连接: {message}" if where else message)

    try:
        from pymodbus.exceptions import ConnectionException, ModbusException, ModbusIOException
    except ImportError:  # pragma: no cover - 没装 pymodbus 时才会走到
        return TransportError(str(exc))

    if isinstance(exc, ConnectionException):
        return TransportUnavailable(str(exc))
    if isinstance(exc, ModbusIOException):
        # pymodbus 3.x 的超时不是 TimeoutError：事务管理器内部吞掉
        # asyncio.TimeoutError 后抛 ModbusIOException("No response received ...")。
        # 写路径必须把它当作"可能已执行、结果未知"的 TransportTimeout，
        # 否则 gateway 会报 FAILED 并允许立即重试（非幂等动作被执行两次）。
        message = str(exc)
        lowered = message.lower()
        if (
            "no response received" in lowered
            or "timed out" in lowered
            or "timeout" in lowered
        ):
            return TransportTimeout(f"{where} 超时: {message}" if where else message)
        return TransportUnavailable(message)
    if isinstance(exc, ModbusException):
        return ProtocolError(str(exc))
    return ProtocolError(f"{type(exc).__name__}: {exc}")


def _check_read_request(kind: PointKind, count: int) -> None:
    if count <= 0:
        raise ValueError("count 必须为正")
    limit = _MAX_BIT_COUNT if kind.is_bit else _MAX_REGISTER_COUNT
    if count > limit:
        raise ValueError(f"{kind} 单次最多读 {limit} 个单元，收到 {count}")


#: Modbus 单帧写入上限：FC15 最多 1968 位；FC16 最多 123 个寄存器。
_MAX_WRITE_BITS = 1968
_MAX_WRITE_REGISTERS = 123


def _check_write_request(kind: PointKind, values: list[int]) -> None:
    if not kind.default_writable:
        raise ValueError(f"{kind} 是只读区，不能写入")
    if not values:
        raise ValueError("values 不能为空")
    limit = _MAX_WRITE_BITS if kind.is_bit else _MAX_WRITE_REGISTERS
    if len(values) > limit:
        raise ValueError(f"{kind} 单次最多写 {limit} 个单元，收到 {len(values)}")
    for value in values:
        if kind.is_bit:
            if isinstance(value, bool):
                continue
            if not isinstance(value, int) or value not in (0, 1):
                raise ValueError(f"位区写值必须是 0/1，收到 {value!r}")
        elif not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"寄存器写值必须是整数，收到 {value!r}")
        elif not 0 <= value <= 0xFFFF:
            raise ValueError(f"值 {value} 超出 16 位范围")


def _parse_response(
    response: Any, kind: PointKind, address: int, count: int, where: str
) -> list[int]:
    """把 pymodbus 响应拆成裸 16 位字；任何异常形状都转成 `ProtocolError`。"""
    if response is None:
        raise ProtocolError(f"{where} 返回空响应（{kind} @ {address}）", retryable=True)

    is_error = getattr(response, "isError", None)
    if callable(is_error) and is_error():
        code = getattr(response, "exception_code", None)
        if code is not None:
            raise ProtocolError(f"{where} 从站返回异常码 {code}（{kind} @ {address}）")
        raise ProtocolError(f"{where} 从站返回错误响应: {response!r}")

    if kind.is_bit:
        bits = getattr(response, "bits", None)
        got = 0 if bits is None else len(bits)
        if bits is None or got < count:
            raise ProtocolError(
                f"{where} 位响应长度不符（{kind} @ {address}）：期望 {count}，收到 {got}",
                retryable=True,
            )
        # pymodbus 把位按字节补齐，多出来的位不属于本次读取
        return [1 if bit else 0 for bit in bits[:count]]

    registers = getattr(response, "registers", None)
    got = 0 if registers is None else len(registers)
    if registers is None or got < count:
        raise ProtocolError(
            f"{where} 寄存器响应长度不符（{kind} @ {address}）：期望 {count}，收到 {got}",
            retryable=True,
        )
    return [int(word) & 0xFFFF for word in registers[:count]]


class ModbusTransportBase:
    """Modbus 传输层骨架：连接管理 + 数据区分发 + 读重试 + 错误归一化。

    子类只需要实现 `_make_client()`，必要时覆盖 `_discard()` / `_dispose()`
    来控制「丢连接」与「归还资源」的区别。
    """

    def __init__(
        self,
        config: TransportConfig,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self._config = config
        self._client_factory = client_factory
        self._client: Any | None = None
        self._connected = False
        self._lock = asyncio.Lock()
        self._unit_kwarg: str | None = None

    # -- 元信息 ------------------------------------------------------------ #

    @property
    def config(self) -> TransportConfig:
        return self._config

    @property
    def connected(self) -> bool:
        # 不能只看自己缓存的状态位：从站重启/网线拔出后 pymodbus 会把
        # `client.connected` 置 False，而我们下一次 I/O 之前不会知道。
        client = self._client
        return (
            self._connected
            and client is not None
            and bool(getattr(client, "connected", True))
        )

    def _where(self) -> str:
        return self._config.describe()

    # -- 子类钩子 ---------------------------------------------------------- #

    def _make_client(self) -> Any:
        if self._client_factory is None:
            raise TransportUnavailable(f"{self._where()} 没有可用的 client 工厂")
        return self._client_factory()

    async def _open(self, client: Any) -> None:
        """建立连接。已连接时幂等返回。"""
        if getattr(client, "connected", False):
            return
        result = await client.connect()
        if result is False or getattr(client, "connected", None) is False:
            raise TransportUnavailable(f"{self._where()} 连接失败")

    async def _discard(self, client: Any) -> None:
        """丢掉一条坏连接，但不归还它占用的资源（串口总线要用）。"""
        close = getattr(client, "close", None)
        if close is not None:
            close()

    async def _dispose(self, client: Any) -> None:
        """彻底归还 client。TCP 直接关；RTU 由子类改成引用计数释放。"""
        await self._discard(client)

    async def _reset_connection(self) -> None:
        client, self._client = self._client, None
        self._connected = False
        if client is not None:
            await self._safe_discard(client)

    async def _safe_discard(self, client: Any) -> None:
        with suppress(Exception):  # 清理失败不能盖住原始错误
            await self._discard(client)

    # -- 生命周期 ---------------------------------------------------------- #

    async def connect(self) -> None:
        async with self._lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        if self.connected:
            return
        try:
            client: Any = self._client if self._client is not None else self._make_client()
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - 构造失败也要归一化，不能击穿 Runtime.start()
            raise normalize_error(exc, self._where()) from exc
        try:
            await self._open(client)
        except TransportError:
            await self._safe_discard(client)
            self._client = None
            self._connected = False
            raise
        except Exception as exc:  # noqa: BLE001 - 统一归一化成 TransportError
            await self._safe_discard(client)
            self._client = None
            self._connected = False
            raise normalize_error(exc, self._where()) from exc
        self._client = client
        self._connected = True

    async def close(self) -> None:
        async with self._lock:
            client, self._client = self._client, None
            self._connected = False
            if client is not None:
                with suppress(Exception):  # 关闭失败不该让 stop() 炸掉
                    await self._dispose(client)

    # -- 读 ---------------------------------------------------------------- #

    async def read(self, kind: PointKind, address: int, count: int) -> list[int]:
        """读 `count` 个裸 16 位字；读失败按 `config.retries` 重试。

        每次尝试单独取传输锁，重试退避在锁外等待：一次慢超时读不能把
        共享总线（尤其 RTU 多从站）上的写命令和急停堵在整段重试之后。
        单帧尝试与失败后的连接清理仍在同一把锁内，保持帧原子性。
        """
        _check_read_request(kind, count)
        return await self._read_with_retry(kind, address, count)

    async def _read_with_retry(self, kind: PointKind, address: int, count: int) -> list[int]:
        attempts = self._config.retries + 1
        last: TransportError | None = None
        for attempt in range(attempts):
            try:
                async with self._lock:
                    try:
                        return await self._read_once(kind, address, count)
                    except (TransportTimeout, TransportUnavailable):
                        # 在同一把锁内丢弃坏连接，避免释放锁后别的请求复用陈旧 client。
                        await self._reset_connection()
                        raise
            except (TransportTimeout, TransportUnavailable) as exc:
                last = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(_BACKOFF_BASE_S * 2**attempt, _BACKOFF_MAX_S))
            except ProtocolError as exc:
                # 从站异常码是确定性失败，重试只会得到同一个答案；
                # 空响应/截断帧更像总线干扰，按配置重试。
                if not exc.retryable or attempt + 1 >= attempts:
                    raise
                last = exc
                await asyncio.sleep(min(_BACKOFF_BASE_S * 2**attempt, _BACKOFF_MAX_S))
        if last is None:  # pragma: no cover - attempts 至少为 1
            raise TransportError(f"{self._where()} 读失败")
        raise last

    async def _read_once(self, kind: PointKind, address: int, count: int) -> list[int]:
        method = _READ_METHODS.get(kind)
        if method is None:
            raise ValueError(f"未知数据区: {kind}")
        await self._connect_locked()
        client = self._client
        if client is None:  # pragma: no cover - _connect_locked 成功即已赋值
            raise TransportError(f"{self._where()} 未连接")
        kwargs: dict[str, Any] = {"count": count, **self._unit_kwargs(client)}
        try:
            response = await getattr(client, method)(address, **kwargs)
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise normalize_error(exc, self._where()) from exc
        return _parse_response(response, kind, address, count, self._where())

    # -- 写 ---------------------------------------------------------------- #

    async def write(self, kind: PointKind, address: int, values: list[int]) -> None:
        """写裸值。**不重试**：重放写命令可能让物理动作执行两次。"""
        _check_write_request(kind, values)
        async with self._lock:
            await self._write_once(kind, address, values)

    async def _write_once(self, kind: PointKind, address: int, values: list[int]) -> None:
        await self._connect_locked()
        client = self._client
        if client is None:  # pragma: no cover - _connect_locked 成功即已赋值
            raise TransportError(f"{self._where()} 未连接")
        unit = self._unit_kwargs(client)
        try:
            if kind.is_bit:
                if len(values) == 1:
                    response = await client.write_coil(
                        address, bool(values[0]), **unit
                    )
                else:
                    response = await client.write_coils(
                        address, [bool(value) for value in values], **unit
                    )
            elif len(values) == 1:
                response = await client.write_register(address, values[0], **unit)
            else:
                response = await client.write_registers(address, values, **unit)
        except Exception as exc:  # noqa: BLE001 - 统一归一化成 TransportError
            error = normalize_error(exc, self._where())
            if isinstance(error, (TransportTimeout, TransportUnavailable)):
                # 写命令一旦发出，链路可能只是没等到回应；标记重连，绝不重放
                await self._reset_connection()
            raise error from exc

        if response is None:
            raise ProtocolError(f"{self._where()} 写响应为空（{kind} @ {address}）")
        is_error = getattr(response, "isError", None)
        if callable(is_error) and is_error():
            code = getattr(response, "exception_code", None)
            if code is not None:
                raise ProtocolError(
                    f"{self._where()} 从站返回异常码 {code}（写 {kind} @ {address}）"
                )
            raise ProtocolError(f"{self._where()} 写响应异常: {response!r}")

    # -- 工具 -------------------------------------------------------------- #

    def _unit_kwargs(self, client: Any) -> dict[str, int]:
        """从站地址的关键字名。

        pymodbus <3.8 用 `slave=`，>=3.8 改成了 `device_id=`。
        按实际签名选，避免把版本差异泄露到调用方。
        """
        if self._unit_kwarg is None:
            params: Mapping[str, Any]
            try:
                params = inspect.signature(client.read_coils).parameters
            except (TypeError, ValueError):  # pragma: no cover - 奇怪的可调用对象
                params = {}
            self._unit_kwarg = "device_id" if "device_id" in params else "slave"
        return {self._unit_kwarg: self._config.unit_id}
