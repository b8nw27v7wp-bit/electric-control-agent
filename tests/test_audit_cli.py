"""审计文件查询 CLI（harness-plan M2.5）。

要证明的四件事：不接设备也能查历史文件；`--tail/--since/--json/--export` 的选择结果
与文件一致；坏行与坏参数给出可读错误而不是栈；落盘后的记录能被 `--file` 原样读回。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from support import command, make_rig

from switchboard import cli
from switchboard.models import ReceiptStatus
from switchboard.policy.audit import AuditLog, AuditRecord, JsonlSink, read_jsonl

BASE = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def make_record(index: int, *, at: datetime | None = None) -> AuditRecord:
    return AuditRecord(
        ts=at or BASE + timedelta(minutes=index),
        command_id=f"cmd-{index}",
        actor="test",
        device="board",
        point="r1",
        requested=True,
        status=ReceiptStatus.APPLIED,
        verified=True,
    )


def write_records(path: Path, records: list[AuditRecord]) -> None:
    path.write_text(
        "".join(f"{record.to_jsonl()}\n" for record in records), encoding="utf-8"
    )


def stdout_records(captured: str) -> list[dict]:
    return [json.loads(line) for line in captured.splitlines() if line.strip()]


# --------------------------------------------------------------------------- #
# 文件查询
# --------------------------------------------------------------------------- #


def test_file_query_does_not_build_runtime(tmp_path, monkeypatch, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(0), make_record(1)])

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("--file 模式不应装配运行时（也不需要设备在线）")

    monkeypatch.setattr(cli, "build_runtime", boom)

    code = cli.main(["audit", "--file", str(path)])

    assert code == 0
    records = stdout_records(capsys.readouterr().out)
    assert [record["command_id"] for record in records] == ["cmd-0", "cmd-1"]


def test_tail_keeps_last_n(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(index) for index in range(5)])

    code = cli.main(["audit", "--file", str(path), "--tail", "2"])

    assert code == 0
    records = stdout_records(capsys.readouterr().out)
    assert [record["command_id"] for record in records] == ["cmd-3", "cmd-4"]


def test_tail_zero_means_no_limit(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(index) for index in range(5)])

    code = cli.main(["audit", "--file", str(path), "--tail", "0"])

    assert code == 0
    assert len(stdout_records(capsys.readouterr().out)) == 5


def test_since_filters_from_moment(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(index) for index in range(3)])

    code = cli.main(
        ["audit", "--file", str(path), "--since", "2026-12-08T10:01:00Z"]
    )

    assert code == 0
    records = stdout_records(capsys.readouterr().out)
    assert [record["command_id"] for record in records] == ["cmd-1", "cmd-2"]


def test_since_without_timezone_is_utc(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(index) for index in range(3)])

    code = cli.main(
        ["audit", "--file", str(path), "--since", "2026-12-08T10:01:00"]
    )

    assert code == 0
    records = stdout_records(capsys.readouterr().out)
    assert [record["command_id"] for record in records] == ["cmd-1", "cmd-2"]


def test_json_outputs_array(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(0), make_record(1)])

    code = cli.main(["audit", "--file", str(path), "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, list)
    assert [record["command_id"] for record in payload] == ["cmd-0", "cmd-1"]
    assert payload[0]["status"] == "applied"


def test_export_writes_selected_records(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    export = tmp_path / "out" / "selected.jsonl"
    write_records(path, [make_record(index) for index in range(5)])

    code = cli.main(
        ["audit", "--file", str(path), "--tail", "2", "--export", str(export)]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "已导出 2 条" in captured.err
    lines = export.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines == captured.out.splitlines(), "导出的内容应与 stdout 完全一致"


def test_empty_file_reports_no_records(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text("", encoding="utf-8")

    code = cli.main(["audit", "--file", str(path)])

    assert code == 0
    assert "暂无审计记录" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 坏输入
# --------------------------------------------------------------------------- #


def test_bad_line_is_skipped_with_warning(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_text(
        make_record(0).to_jsonl() + "\n{ 不是 JSON\n" + make_record(1).to_jsonl() + "\n",
        encoding="utf-8",
    )

    code = cli.main(["audit", "--file", str(path)])

    captured = capsys.readouterr()
    assert code == 0, "半截文件也要能读出现有记录"
    assert [record["command_id"] for record in stdout_records(captured.out)] == [
        "cmd-0",
        "cmd-1",
    ]
    assert "第 2 行" in captured.err


def test_missing_file_returns_1(tmp_path, capsys) -> None:
    code = cli.main(["audit", "--file", str(tmp_path / "nope.jsonl")])

    assert code == 1
    assert "无法读取审计文件" in capsys.readouterr().err


def test_bad_since_returns_2(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(0)])

    code = cli.main(["audit", "--file", str(path), "--since", "昨天"])

    assert code == 2
    assert "--since 无法解析" in capsys.readouterr().err


def test_negative_tail_returns_2(tmp_path, capsys) -> None:
    path = tmp_path / "audit.jsonl"
    write_records(path, [make_record(0)])

    code = cli.main(["audit", "--file", str(path), "--tail", "-1"])

    assert code == 2
    assert "--tail 不能为负数" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# 落盘 → 读回
# --------------------------------------------------------------------------- #


def test_file_reads_what_sink_wrote(tmp_path, capsys) -> None:
    """退出标准：写一条 → 落盘 → 用 `--file` 读回同一条记录。"""
    path = tmp_path / "audit.jsonl"

    async def produce() -> None:
        sink = JsonlSink(path)
        gateway, registry, _ = make_rig(audit=AuditLog(sink=sink))
        await registry.connect_all()
        await sink.start()
        await gateway.write(command("r1", True))
        await sink.stop()

    asyncio.run(produce())

    code = cli.main(["audit", "--file", str(path)])

    assert code == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["point"] == "r1"
    assert payload["status"] == "applied"
    assert payload["verified"] is True


def test_default_query_merges_rotation_shards(tmp_path, monkeypatch, capsys) -> None:
    """默认查询（不给 --file）必须把轮转分片一起读出来。

    Windows 上 rename 失败切分片后，活动文件停在旧内容；只读活动文件会让
    最新记录看起来"消失"。
    """
    base = tmp_path / "audit.jsonl"
    write_records(base, [make_record(0)])
    write_records(tmp_path / "audit-20261210-120000-0001.jsonl", [make_record(1)])
    monkeypatch.setattr(cli, "_default_audit_path", lambda config: base)

    code = cli.main(["audit"])

    assert code == 0
    assert [record["command_id"] for record in stdout_records(capsys.readouterr().out)] == [
        "cmd-0",
        "cmd-1",
    ]


def test_default_query_reads_shards_when_base_is_gone(tmp_path, monkeypatch, capsys) -> None:
    base = tmp_path / "audit.jsonl"
    write_records(tmp_path / "audit-20261210-120000-0001.jsonl", [make_record(0)])
    monkeypatch.setattr(cli, "_default_audit_path", lambda config: base)

    code = cli.main(["audit"])

    assert code == 0
    assert [
        record["command_id"] for record in stdout_records(capsys.readouterr().out)
    ] == ["cmd-0"]


def test_read_jsonl_normalizes_naive_timestamp(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    payload = json.loads(make_record(0).to_jsonl())
    payload["ts"] = "2026-12-08T10:00:00"  # 手写或旧文件可能没有时区
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    records, problems = read_jsonl(path)

    assert problems == []
    assert records[0].ts.tzinfo is not None
