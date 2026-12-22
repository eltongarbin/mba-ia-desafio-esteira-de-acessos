"""Derivação determinística dos acessos autorizados pela política Nimbus."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_SYSTEM_POLICY_KEYS = {
    "github": "times_github",
    "chat": "canais",
    "nuvem": "papeis_nuvem",
}


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


class Policy:
    """Calcula concessões e revogações sem delegar decisões ao modelo."""

    def __init__(self, policy_path: str | Path | None = None) -> None:
        self.path = Path(policy_path) if policy_path else Path(__file__).resolve().parents[1] / "dados" / "politica.json"
        with self.path.open("r", encoding="utf-8") as source:
            self.definition: dict[str, Any] = json.load(source)

    @property
    def team_ids(self) -> set[str]:
        return set(self.definition.get("por_time", {}))

    @property
    def levels(self) -> set[str]:
        return set(self.definition.get("por_nivel", {}))

    def validate_identity(self, team_id: str, level: str) -> None:
        if team_id not in self.team_ids:
            raise ValueError(f"Time sem regra explícita na política: {team_id}")
        if level not in self.levels:
            raise ValueError(f"Nível sem regra explícita na política: {level}")

    def resources(self, team_id: str, level: str) -> dict[str, list[str]]:
        self.validate_identity(team_id, level)
        universal = self.definition["todos"]
        team = self.definition["por_time"][team_id]
        level_rules = self.definition["por_nivel"][level]
        return {
            "email": ["conta"] if universal.get("email") else [],
            "github": _unique(
                list(universal.get("times_github", []))
                + list(team.get("times_github", []))
                + list(level_rules.get("times_github", []))
            ),
            "chat": _unique(
                list(universal.get("canais", []))
                + list(team.get("canais", []))
                + list(level_rules.get("canais", []))
            ),
            "nuvem": _unique(
                list(universal.get("papeis_nuvem", []))
                + list(team.get("papeis_nuvem", []))
                + list(level_rules.get("papeis_nuvem", []))
            ),
        }

    def partition(self, team_id: str, level: str) -> dict[str, dict[str, list[str]]]:
        resources = self.resources(team_id, level)
        sensitive = self.definition.get("sensiveis", {})
        result: dict[str, dict[str, list[str]]] = {}
        for system, values in resources.items():
            policy_key = _SYSTEM_POLICY_KEYS.get(system)
            sensitive_values = set(sensitive.get(policy_key, [])) if policy_key else set()
            result[system] = {
                "nao_sensiveis": [value for value in values if value not in sensitive_values],
                "sensiveis": [value for value in values if value in sensitive_values],
            }
        return result

    def display_name(self, system: str, resource: str, email: str) -> str:
        return f"{system}:{email if system == 'email' else resource}"

    def sensitive_resources(self, partition: dict[str, dict[str, list[str]]]) -> list[dict[str, str]]:
        return [
            {"sistema": system, "recurso": resource}
            for system, groups in partition.items()
            for resource in groups["sensiveis"]
        ]

    def all_resources(self, partition: dict[str, dict[str, list[str]]]) -> dict[str, list[str]]:
        return {
            system: _unique(groups["nao_sensiveis"] + groups["sensiveis"])
            for system, groups in partition.items()
        }
