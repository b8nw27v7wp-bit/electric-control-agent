"""Skill 注册表。

模型只能看到这里 `exposed=True` 的条目。急停因此天然不可见。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from switchboard.skills.base import Skill


class SkillRegistry:
    def __init__(self, skills: Iterable[Skill[Any]]) -> None:
        self._skills: dict[str, Skill[Any]] = {}
        for skill in skills:
            if skill.name in self._skills:
                raise ValueError(f"Skill 重名: {skill.name}")
            self._skills[skill.name] = skill

    def get(self, name: str) -> Skill[Any]:
        try:
            return self._skills[name]
        except KeyError:
            known = "、".join(sorted(self._skills)) or "（无）"
            raise KeyError(f"没有 Skill {name!r}；已注册: {known}") from None

    def exposed(self) -> list[Skill[Any]]:
        return [s for s in self._skills.values() if s.exposed]

    def all(self) -> list[Skill[Any]]:
        return list(self._skills.values())

    def tool_schemas(self) -> list[dict[str, Any]]:
        """给 LLM 的工具列表。顺序稳定，便于命中 prompt cache。"""
        return [skill.tool_schema() for skill in sorted(self.exposed(), key=lambda s: s.name)]

    def catalog(self) -> str:
        """进系统提示的技能清单。"""
        lines = []
        for skill in sorted(self.exposed(), key=lambda s: s.name):
            lines.append(f"- {skill.name}（{skill.risk.label}）: {skill.description}")
        return "\n".join(lines) or "（无可用技能）"

    def __iter__(self) -> Iterator[Skill[Any]]:
        return iter(self._skills.values())

    def __contains__(self, name: object) -> bool:
        return name in self._skills

    def __len__(self) -> int:
        return len(self._skills)
