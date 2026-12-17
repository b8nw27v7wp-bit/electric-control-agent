"""Modbus TCP 现场模拟器（离线演练用）。

把 `config/devices/*.yaml` 里的点表原样映射成一台**真实 Modbus TCP 从站**：
地址、dtype、缩放、字序、可写性与初值都从设备档案来，客户端走
`ModbusTcpTransport`，与现场链路相同（不是 MockTransport）。

用途：在接真机前把 P1/P2 的命令跑一遍——`hardware_check --expect-raw/--write/--estop`、
`word_order_probe`、`soak`、`switchboard read --raw` 都能对着一台“设备”执行。
它**不能**替代真机验收：没有真实串口时序、总线干扰、PLC 并发与物理急停。

用法::

    # 启动模拟器，并把一份指向它的配置写到 .tmp/field-sim
    python scripts/sim_device.py --config config --port 15020 "
        "--emit-config .tmp/field-sim

    # 另一个终端
    switchboard --config .tmp/field-sim read power_distribution_room power_total --raw
    python scripts/hardware_check.py --config .tmp/field-sim "
        "--write fresh_air_plant.air_valve_1_setpoint=50 --estop

    # 故障注入：写入被接受但值不变（执行机构没动作）
    python scripts/sim_device.py --port 15020 --fail-writes

    # 故障注入：从站返回异常码
    python scripts/sim_device.py --port 15020 --exception-code 2

    # 自动化演练（起停模拟器 + 跑工具 + 收集证据）
    python scripts/field_rehearsal.py --config config
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import shutil
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from switchboard.config import DEVICES_DIRNAME, load_devices
from switchboard.devices.profile import DeviceProfile, PointSpec
from switchboard.models import PointKind, PointValue

ROOT = Path(__file__).resolve().parent.parent
#: 复制配置时绝不带走的本地/敏感文件。
_IGNORED_PATTERNS = ("*.local.yaml", "*.local.yml", ".env", ".env.*")
#: `emit_config` 生成目录的归属标记；`--force` 只覆盖带该标记的目录。
MARKER_FILENAME = ".sim-generated"

#: pymodbus 是可选依赖；导入失败时给可执行提示，而不是 traceback。
ServerModbusTcpServer: Any
DataType: Any
SimData: Any
SimDevice: Any
SimUtils: Any
ExcCodes: Any


def _load_pymodbus() -> None:
    global ServerModbusTcpServer, DataType, SimData, SimDevice, SimUtils, ExcCodes
    try:
        from pymodbus.constants import ExcCodes as _ExcCodes
        from pymodbus.server import ModbusTcpServer as _ModbusTcpServer
        from pymodbus.simulator import DataType as _DataType
        from pymodbus.simulator import SimData as _SimData
        from pymodbus.simulator import SimDevice as _SimDevice
        from pymodbus.simulator.simutils import SimUtils as _SimUtils
    except ImportError as exc:  # pragma: no cover - 依赖缺失
        raise SystemExit(
            "需要 pymodbus：pip install -e '.[modbus]'（当前环境缺少 pymodbus）"
        ) from exc
    ServerModbusTcpServer = _ModbusTcpServer
    DataType = _DataType
    SimData = _SimData
    SimDevice = _SimDevice
    SimUtils = _SimUtils
    ExcCodes = _ExcCodes


@dataclass
class Faults:
    """运行期故障注入开关。"""

    fail_writes: bool = False
    exception_code: Any = None


def _initial_value(profile: DeviceProfile, spec: PointSpec) -> PointValue:
    """档案 `transport.initial` 里的工程值；没配时按类型取零值。"""
    value = profile.transport.initial.get(spec.name)
    if value is None:
        return False if spec.kind.is_bit else 0
    return value


def _simdata_for(profile: DeviceProfile, spec: PointSpec) -> Any:
    value = _initial_value(profile, spec)
    if spec.kind.is_bit:
        return SimData(
            address=spec.address,
            count=1,
            values=bool(value),
            datatype=DataType.BITS,
            readonly=not spec.effective_writable,
        )
    words = spec.encode(value, word_order=profile.word_order)
    return SimData(
        address=spec.address,
        count=1,
        values=words,
        datatype=DataType.REGISTERS,
        readonly=not spec.effective_writable,
    )


def _dummy(kind: PointKind) -> Any:
    """pymodbus 要求四个数据区都至少有一个 SimData。"""
    return SimData(
        address=0,
        count=1,
        values=0,
        datatype=DataType.BITS if kind.is_bit else DataType.REGISTERS,
        readonly=True,
    )


def _make_action(faults: Faults) -> Any:
    """构造 pymodbus 的 SimAction。

    返回 `ExcCodes` 会让从站回异常响应；`fail_writes` 则把写入值改回当前值，
    让写命令“成功”但回读仍为旧值——这正是继电器没吸合的现场形态。
    """

    async def action(
        function_code: int,
        start_address: int,
        address: int,
        count: int,
        current_registers: list[int],
        set_values: list[int] | list[bool] | None,
    ) -> Any:
        if faults.exception_code is not None:
            return faults.exception_code
        if not faults.fail_writes or not set_values:
            return None
        if isinstance(set_values[0], bool):
            # 位区：current_registers 是打包后的寄存器（每个 16 位）。
            # 位寻址与 pymodbus 的 `get_bit_block` 保持一致（SimDevice 默认
            # `use_bit_addressing=True`）：寄存器序号相对块起点，位序号在
            # 寄存器内是 `address % 16`。只算 `int(address / 16)` 会落到该
            # 寄存器第 0 位，把"写不变"注入变成"写另一个线圈的当前值"。
            bits = SimUtils.registersToBits(current_registers)
            base = (int(address / 16) - start_address) * 16 + (address % 16)
            for index in range(len(set_values)):
                pos = base + index
                set_values[index] = bits[pos] if 0 <= pos < len(bits) else False
        else:
            offset = address - start_address
            for index in range(len(set_values)):
                pos = offset + index
                set_values[index] = (
                    current_registers[pos] if 0 <= pos < len(current_registers) else 0
                )
        return None

    return action


def _assign_units(
    profiles: dict[str, DeviceProfile], overrides: dict[str, int]
) -> dict[str, int]:
    used: set[int] = set()
    for device_id, unit in overrides.items():
        if device_id not in profiles:
            raise SystemExit(f"--unit 引用了不存在的设备 {device_id!r}")
        if not 1 <= unit <= 247:
            raise SystemExit(f"--unit {device_id}={unit} 超出 1..247")
        if unit in used:
            raise SystemExit(f"--unit 重复使用 unit_id={unit}")
        used.add(unit)
    units: dict[str, int] = dict(overrides)
    next_unit = 1
    for device_id in sorted(profiles):
        if device_id in units:
            continue
        while next_unit in used:
            next_unit += 1
        units[device_id] = next_unit
        used.add(next_unit)
        next_unit += 1
    return units


def build_devices(
    profiles: dict[str, DeviceProfile],
    units: dict[str, int],
    faults: Faults,
) -> list[Any]:
    devices = []
    action = _make_action(faults)
    for device_id in sorted(profiles):
        profile = profiles[device_id]
        blocks: dict[PointKind, list[Any]] = {kind: [] for kind in PointKind}
        for spec in profile.points.values():
            blocks[spec.kind].append(_simdata_for(profile, spec))
        for kind, items in blocks.items():
            if not items:
                items.append(_dummy(kind))
        devices.append(
            SimDevice(
                units[device_id],
                simdata=(
                    blocks[PointKind.COIL],
                    blocks[PointKind.DISCRETE_INPUT],
                    blocks[PointKind.HOLDING_REGISTER],
                    blocks[PointKind.INPUT_REGISTER],
                ),
                action=action,
            )
        )
    return devices


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    """copytree 过滤：本地覆盖/敏感文件与符号链接不进入生成配置。"""
    ignored: set[str] = set()
    base = Path(directory)
    for name in names:
        if name == MARKER_FILENAME:
            ignored.add(name)
            continue
        if any(fnmatch.fnmatch(name, pattern) for pattern in _IGNORED_PATTERNS):
            ignored.add(name)
            continue
        if (base / name).is_symlink():
            ignored.add(name)
    return ignored


def _check_emit_target(source: Path, target: Path, *, force: bool) -> None:
    """校验 --emit-config 目标，避免 --force 删除仓库/家目录/任意目录。"""
    src = source.resolve()
    dst = target.resolve()
    if dst == src:
        raise SystemExit("--emit-config 不能覆盖源配置目录")
    if dst.is_relative_to(src) or src.is_relative_to(dst):
        raise SystemExit(
            f"--emit-config 目标 {target} 不能与源配置目录 {source} 互相包含"
        )
    protected = {
        Path(dst.anchor),
        Path.home().resolve(),
        Path.cwd().resolve(),
        ROOT.resolve(),
        src,
    }
    for item in protected:
        if dst == item or item.is_relative_to(dst):
            raise SystemExit(
                f"拒绝使用 {target} 作为 --emit-config 目标："
                "它是文件系统根、家目录、项目根、当前目录或源配置目录及其上级"
            )
    if not target.exists():
        return
    if target.is_symlink() or not target.is_dir():
        raise SystemExit(f"--emit-config 目标 {target} 已存在且不是普通目录")
    if not force:
        raise SystemExit(f"{target} 已存在；加 --force 覆盖")
    # 只允许覆盖空目录或此前由 sim_device 生成的配置目录，防止误删无关文件。
    # `devices/ + runtime.yaml` 是所有配置备份/副本都有的结构，不能作为归属
    # 依据；必须存在 emit_config 写入的 `.sim-generated` 标记。
    is_empty = not any(target.iterdir())
    looks_emitted = (
        (target / MARKER_FILENAME).is_file()
        and (target / DEVICES_DIRNAME).is_dir()
        and (target / "runtime.yaml").is_file()
    )
    if not is_empty and not looks_emitted:
        raise SystemExit(
            f"拒绝 --force 覆盖 {target}：它不是空目录，也不是 --emit-config "
            f"生成的配置目录（缺少 {MARKER_FILENAME} 标记）"
        )


def emit_config(
    source: Path,
    target: Path,
    *,
    host: str,
    port: int,
    units: dict[str, int],
    force: bool,
) -> None:
    """复制配置，把每台设备的 transport 改成本机 TCP 模拟器。

    `force=True` 仅允许覆盖空目录或带 `.sim-generated` 标记的模拟器配置目录；
    复制时跳过 `*.local.yaml`、`.env*` 与符号链接，写入后打上归属标记。
    """
    _check_emit_target(source, target, force=force)
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, ignore=_copy_ignore)

    connect_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    for path in sorted((target / DEVICES_DIRNAME).glob("*.y*ml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        device_id = raw.get("id")
        if device_id not in units:
            continue
        raw["transport"] = {
            "kind": "modbus_tcp",
            "host": connect_host,
            "port": port,
            "unit_id": units[device_id],
            "timeout_s": 1.0,
            "retries": 1,
        }
        path.write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    runtime_path = target / "runtime.yaml"
    if runtime_path.exists():
        runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8")) or {}
        runtime.setdefault("state_refresh", {})["mode"] = "pull"
        # 模拟/演练配置不启用调度器：共享急停状态绑定在调度库上，
        # 演练里 hardware_check --estop 后的 soak 不应被上一个进程的闩锁拒绝。
        runtime.setdefault("scheduler", {})["enabled"] = False
        runtime_path.write_text(
            yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    # 归属标记：证明这个目录是 sim_device --emit-config 生成的，`--force`
    # 才允许覆盖（现场配置备份目录没有这个标记，必须拒绝而不是 rmtree）。
    (target / MARKER_FILENAME).write_text(
        json.dumps(
            {"generator": "sim_device", "version": 1, "source": str(source.resolve())},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _server_port(server: Any) -> int:
    """读取实际监听端口；优先使用 asyncio.Server 的公开 `sockets` 属性。"""
    transport = getattr(server, "transport", None)
    sockets: Any = None
    if isinstance(transport, asyncio.Server):
        sockets = transport.sockets
    elif transport is not None:
        get_extra = getattr(transport, "get_extra_info", None)
        if callable(get_extra):
            name = get_extra("sockname")
            if isinstance(name, tuple) and len(name) >= 2:
                return int(name[1])
        sockets = getattr(transport, "sockets", None)
    if sockets:
        for sock in sockets:
            try:
                name = sock.getsockname()
            except OSError:
                continue
            if isinstance(name, tuple) and len(name) >= 2:
                return int(name[1])
    raise SystemExit("无法从 pymodbus 服务端获取实际监听端口（请显式指定非 0 端口）")


def _write_ready(path: Path, payload: dict[str, Any]) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


async def _run(args: argparse.Namespace) -> int:
    _load_pymodbus()
    source = Path(args.config)
    profiles = load_devices(source / DEVICES_DIRNAME)
    units = _assign_units(profiles, _parse_units(args.unit))

    exception_code = None
    if args.exception_code is not None:
        try:
            exception_code = ExcCodes(args.exception_code)
        except ValueError:
            raise SystemExit(
                f"--exception-code 不是合法异常码: {args.exception_code}"
            ) from None
    faults = Faults(fail_writes=args.fail_writes, exception_code=exception_code)
    devices = build_devices(profiles, units, faults)

    server = ServerModbusTcpServer(devices, address=(args.host, args.port))
    task = asyncio.create_task(server.serve_forever(), name="switchboard-sim-server")
    for _ in range(250):
        if server.is_active():
            break
        await asyncio.sleep(0.02)
    if not server.is_active():
        raise SystemExit("模拟从站未能启动")

    actual_port = _server_port(server)
    emitted: str | None = None
    if args.emit_config:
        target = Path(args.emit_config)
        emit_config(
            source,
            target,
            host=args.host,
            port=actual_port,
            units=units,
            force=args.force,
        )
        emitted = str(target)

    ready = {
        "host": "127.0.0.1" if args.host in {"0.0.0.0", "::", ""} else args.host,
        "port": actual_port,
        "units": units,
        "devices": sorted(profiles),
        "config": emitted,
        "fail_writes": bool(args.fail_writes),
        "exception_code": args.exception_code,
    }
    if args.ready_file:
        _write_ready(Path(args.ready_file), ready)
    if args.json:
        print(json.dumps(ready, ensure_ascii=False), flush=True)
    else:
        print(
            f"Modbus TCP 模拟器已启动：{ready['host']}:{actual_port} "
            f"units={units}"
            + (f" config={emitted}" if emitted else ""),
            flush=True,
        )

    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=args.duration or None)
    except TimeoutError:
        pass
    finally:
        with suppress(Exception):
            await server.shutdown()
        with suppress(Exception):
            await asyncio.wait_for(task, timeout=2)
    return 0


def _parse_units(values: list[str] | None) -> dict[str, int]:
    units: dict[str, int] = {}
    for item in values or []:
        if "=" not in item:
            raise SystemExit(f"--unit 需要 DEVICE=ID 形式，收到 {item!r}")
        device_id, raw = item.split("=", 1)
        try:
            units[device_id] = int(raw)
        except ValueError:
            raise SystemExit(f"--unit {item!r} 的 ID 不是整数") from None
    return units


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sim_device", description="把设备档案跑成真实 Modbus TCP 从站（离线演练）"
    )
    parser.add_argument("--config", default="config", help="源配置目录（默认 ./config）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument(
        "--port", type=int, default=15020, help="监听端口（0 表示自动分配，默认 15020）"
    )
    parser.add_argument(
        "--unit",
        action="append",
        default=None,
        metavar="DEVICE=ID",
        help="指定设备的 unit_id（可重复；默认按设备 id 排序分配 1..N）",
    )
    parser.add_argument(
        "--fail-writes",
        action="store_true",
        help="写入被接受但值不变（模拟继电器没吸合，回读不一致）",
    )
    parser.add_argument(
        "--exception-code",
        type=int,
        default=None,
        help="对所有请求返回该 Modbus 异常码（例如 2=非法地址）",
    )
    parser.add_argument(
        "--emit-config",
        default=None,
        metavar="DIR",
        help="写一份指向本模拟器的配置副本（实际端口写入 transport）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="--emit-config 覆盖已存在的空目录或此前生成的模拟器配置目录（拒绝仓库根/家目录等）",
    )
    parser.add_argument(
        "--ready-file",
        default=None,
        metavar="PATH",
        help="启动后写 JSON 就绪文件（host/port/units），供自动化脚本等待",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="运行多少秒后自动退出（0 表示一直运行）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 打印就绪信息")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
