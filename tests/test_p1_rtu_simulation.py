"""P1 RTU 运行时模拟：真实 ModbusRtuTransport + 假串口 client。

不连串口，但走完整的 Runtime → DeviceRegistry → CommandGateway → ModbusRtuTransport
链路，覆盖 P1.3 / P1.4 的运行时行为：

- 同一 COM 口两个从站共用一个 client，按 unit_id 路由
- 读超时后重建 client，兄弟从站不会继续用旧 client
- 写超时不重放（即使配置了 retries）
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_modbus_transport import FakeClient, FakeResponse

from switchboard.config import Runtime, build_runtime
from switchboard.models import DeviceCommand, Quality, ReceiptStatus
from switchboard.transport.modbus_rtu import ModbusRtuTransport, SerialBusPool


class RtuFakeClient(FakeClient):
    """在 FakeClient 上补写语义：写入要真的落到共享 store，回读才看得见。"""

    async def write_coil(
        self, address: int, value: bool, *, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("write_coil", address, bool(value), device_id))
        if self.write_error is not None:
            raise self.write_error
        if self.response_error_code is None:
            self.coils[address] = 1 if value else 0
        return FakeResponse(error_code=self.response_error_code)

    async def write_coils(
        self, address: int, values: list[bool], *, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("write_coils", address, [bool(v) for v in values], device_id))
        if self.write_error is not None:
            raise self.write_error
        if self.response_error_code is None:
            for offset, value in enumerate(values):
                self.coils[address + offset] = 1 if value else 0
        return FakeResponse(error_code=self.response_error_code)

    async def write_register(
        self, address: int, value: int, *, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("write_register", address, value, device_id))
        if self.write_error is not None:
            raise self.write_error
        if self.response_error_code is None:
            self.holding_registers[address] = value
        return FakeResponse(error_code=self.response_error_code)

    async def write_registers(
        self, address: int, values: list[int], *, device_id: int = 1
    ) -> FakeResponse:
        self.calls.append(("write_registers", address, list(values), device_id))
        if self.write_error is not None:
            raise self.write_error
        if self.response_error_code is None:
            for offset, value in enumerate(values):
                self.holding_registers[address + offset] = value
        return FakeResponse(error_code=self.response_error_code)


def make_rtu_config(tmp_path: Path, *, retries: int = 1) -> Path:
    config_dir = tmp_path / "config"
    devices = config_dir / "devices"
    devices.mkdir(parents=True)
    audit_path = tmp_path / "audit.jsonl"
    (config_dir / "runtime.yaml").write_text(
        "state_refresh:\n  mode: pull\n"
        f"audit:\n  enabled: true\n  path: {audit_path.as_posix()}\n",
        encoding="utf-8",
    )
    for device_id, unit_id in (("rtu_a", 1), ("rtu_b", 2)):
        (devices / f"{device_id}.yaml").write_text(
            f"""
id: {device_id}
transport:
  kind: modbus_rtu
  port: COM9
  baudrate: 9600
  bytesize: 8
  parity: E
  stopbits: 1
  timeout_s: 0.5
  retries: {retries}
  unit_id: {unit_id}
points:
  relay: {{kind: coil, address: 0, dtype: bool, min_interval: 100ms}}
  level: {{kind: holding_register, address: 10, dtype: uint16, min_value: 0, max_value: 100}}
""",
            encoding="utf-8",
        )
    return config_dir


def make_runtime(
    config_dir: Path,
    store: dict[str, dict[int, int]],
    created: list[RtuFakeClient],
) -> Runtime:
    pool = SerialBusPool()

    def factory(config: Any) -> ModbusRtuTransport:
        def make_client() -> RtuFakeClient:
            client = RtuFakeClient()
            client.coils = store["coils"]
            client.holding_registers = store["holding_registers"]
            client.input_registers = store["input_registers"]
            client.discrete_inputs = store["discrete_inputs"]
            created.append(client)
            return client

        return ModbusRtuTransport(config, client_factory=make_client, pool=pool)

    return build_runtime(config_dir, factory=factory)


def new_store() -> dict[str, dict[int, int]]:
    return {
        "coils": {},
        "holding_registers": {},
        "input_registers": {},
        "discrete_inputs": {},
    }


def command(device_id: str, point: str, value: Any) -> DeviceCommand:
    return DeviceCommand(device_id=device_id, point=point, value=value, actor="test")


async def test_rtu_two_units_share_one_client_and_route_unit_id(tmp_path) -> None:
    store = new_store()
    created: list[RtuFakeClient] = []
    rt = make_runtime(make_rtu_config(tmp_path), store, created)
    connect = await rt.start()

    assert connect == {"rtu_a": None, "rtu_b": None}
    assert len(created) == 1, "同一 COM 口只能打开一个 client"
    assert created[0].connect_calls == 1
    baseline = len(created[0].calls)  # start() 会预热影子状态，先记下

    reading_a = await rt.gateway.read("rtu_a", "relay")
    reading_b = await rt.gateway.read("rtu_b", "relay")
    assert reading_a.quality is Quality.GOOD
    assert reading_b.quality is Quality.GOOD
    units = [
        call[3] for call in created[0].calls[baseline:] if call[0] == "read_coils"
    ]
    assert units == [1, 2], "两个从站的请求必须带各自的 unit_id"

    receipt = await rt.gateway.write(command("rtu_a", "relay", True))
    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.verified is True
    assert store["coils"][0] == 1

    await rt.stop()


async def test_rtu_read_timeout_reconnects_and_sibling_uses_new_client(tmp_path) -> None:
    store = new_store()
    created: list[RtuFakeClient] = []
    rt = make_runtime(make_rtu_config(tmp_path, retries=1), store, created)
    await rt.start()
    assert len(created) == 1
    old_calls = len(created[0].calls)  # start() 预热后，旧 client 不应再新增调用

    created[0].read_errors = [TimeoutError()]
    reading = await rt.gateway.read("rtu_a", "relay")
    stale_calls = len(created[0].calls)  # 含失败的那次尝试

    assert reading.quality is Quality.GOOD, "重连后应当读到 good"
    assert len(created) == 2, "读超时后应重建 client"

    sibling = await rt.gateway.read("rtu_b", "relay")
    assert sibling.quality is Quality.GOOD
    assert created[1].calls[-1][3] == 2, "兄弟从站必须落到新 client 上"
    assert len(created[0].calls) == stale_calls, "旧 client 不应再被使用"
    assert stale_calls > old_calls

    await rt.stop()


async def test_rtu_write_timeout_is_not_replayed(tmp_path) -> None:
    store = new_store()
    created: list[RtuFakeClient] = []
    rt = make_runtime(make_rtu_config(tmp_path, retries=2), store, created)
    await rt.start()

    created[0].write_error = TimeoutError()
    receipt = await rt.gateway.write(command("rtu_a", "relay", True))

    # P2-2：写超时 = "可能已下发"。不能报 failed（会诱导立刻重试），
    # 也不能报 applied（没有证据）；并且要记下变位时刻挡住随后的重试。
    assert receipt.status is ReceiptStatus.UNVERIFIED
    assert "可能" in receipt.detail
    writes = [call for call in created[0].calls if call[0] == "write_coil"]
    assert len(writes) == 1, "写命令绝不重放，即使配置了 retries"
    assert rt.audit.recent()[-1].status is ReceiptStatus.UNVERIFIED

    retry = await rt.gateway.write(command("rtu_a", "relay", True))
    assert retry.status is ReceiptStatus.REJECTED, "超时后的同点重试必须被频率保护挡住"
    assert len([call for call in created[0].calls if call[0] == "write_coil"]) == 1

    await rt.stop()
