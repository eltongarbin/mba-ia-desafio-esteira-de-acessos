"""Workflow ADK: política determinística e ramos concorrentes por sistema."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from google.adk import Workflow
from google.adk.workflow import JoinNode
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from esteira.persistencia import Store
from esteira.politica import Policy
from esteira.sistemas_client import SistemasClient


SYSTEMS = ("email", "github", "chat", "nuvem")


def _content_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    text = getattr(value, "text", None)
    if isinstance(text, str):
        return text
    parts = getattr(value, "parts", None)
    if parts:
        return "".join(
            part_text
            for part in parts
            if isinstance((part_text := getattr(part, "text", None)), str)
        )
    user_content = getattr(value, "user_content", None)
    if user_content is not None and user_content is not value:
        return _content_text(user_content)
    return None


def _decode_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        if "pedido_id" in value:
            return dict(value)
        for key in ("input", "value", "payload", "user_content"):
            if key in value:
                try:
                    return _decode_payload(value[key])
                except (ValueError, TypeError):
                    pass
    text = _content_text(value)
    if text is None:
        raise ValueError("O workflow ADK recebeu uma entrada sem conteúdo textual")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError("A entrada do workflow não contém JSON válido") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("pedido_id"), str):
        raise ValueError("A entrada do workflow não contém pedido_id")
    return payload


def _validate_and_calculate(node_input: Any) -> dict[str, Any]:
    """Recalcula os recursos permitidos; ignora listas de acesso fornecidas pelo LLM."""
    payload = _decode_payload(node_input)
    team_id = payload.get("team_id")
    level = payload.get("level")
    operation = payload.get("operation")
    stage = payload.get("stage", "all")
    if not isinstance(team_id, str) or not isinstance(level, str):
        raise ValueError("O workflow requer time e nível validados pelo diretório MCP")
    if operation not in {"grant", "revoke"}:
        raise ValueError("Operação de workflow desconhecida")
    if stage not in {"all", "nao_sensiveis", "sensiveis"}:
        raise ValueError(f"Etapa de workflow desconhecida: {stage}")
    if operation == "revoke" and stage != "all":
        raise ValueError("Revogações devem cobrir todos os recursos da política")

    policy = Policy()
    partition = policy.partition(team_id, level)
    if operation == "revoke":
        resources = policy.all_resources(partition)
    elif stage == "sensiveis":
        resources = {system: groups["sensiveis"] for system, groups in partition.items()}
    elif stage == "nao_sensiveis":
        resources = {system: groups["nao_sensiveis"] for system, groups in partition.items()}
    else:
        resources = policy.all_resources(partition)

    requires_approval = operation == "grant" and any(
        groups["sensiveis"] for groups in partition.values()
    ) and stage in {"all", "sensiveis"}
    if requires_approval:
        request = Store().get_request(payload["pedido_id"])
        if request is None:
            raise KeyError(payload["pedido_id"])
        if request.get("estado", {}).get("aprovacao_sensiveis") is not True:
            raise PermissionError(
                "A política contém concessões sensíveis, mas não há aprovação de gestor persistida"
            )

    payload["resources"] = resources
    payload["policy_partition"] = partition
    return payload


async def _run_system(system: str, node_input: Any) -> dict[str, Any]:
    payload = _decode_payload(node_input)
    pedido_id = payload["pedido_id"]
    email = payload.get("email")
    resources = payload.get("resources", {}).get(system, [])
    if not isinstance(email, str) or not email:
        raise ValueError("E-mail validado é obrigatório antes da execução do workflow")
    if not isinstance(resources, list) or not all(isinstance(item, str) for item in resources):
        raise ValueError(f"Recursos inválidos calculados para {system}")

    store = Store()
    resultados: list[dict[str, str]] = []
    async with SistemasClient(store, pedido_id) as client:
        if payload["operation"] == "revoke" and system in {"github", "chat", "nuvem"}:
            try:
                if system == "github":
                    discovered = await client.list_github_teams(email)
                elif system == "chat":
                    discovered = await client.list_chat_channels(email)
                else:
                    discovered = await client.list_cloud_roles(email)
            except Exception as error:
                resultados.append(
                    {"recurso": "inventario", "situacao": "falhou", "erro": str(error)}
                )
            else:
                resources = list(dict.fromkeys([*resources, *discovered]))

        for resource in resources:
            try:
                if payload["operation"] == "grant":
                    await client.grant(system, resource, email)
                else:
                    await client.revoke(system, resource, email)
                resultados.append({"recurso": resource, "situacao": "concluida"})
            except Exception as error:
                resultados.append(
                    {"recurso": resource, "situacao": "falhou", "erro": str(error)}
                )

    falhas = [item for item in resultados if item["situacao"] == "falhou"]
    store.audit(
        pedido_id,
        "ramo_workflow_concluido" if not falhas else "ramo_workflow_falhou",
        {"sistema": system, "operacao": payload["operation"], "resultados": resultados},
    )
    return {
        "workflow_system": system,
        "workflow_context": {
            "pedido_id": pedido_id,
            "operation": payload["operation"],
            "stage": payload.get("stage", "all"),
        },
        "operation": payload["operation"],
        "resultados": resultados,
    }


async def _email_branch(node_input: Any) -> dict[str, Any]:
    return await _run_system("email", node_input)


async def _github_branch(node_input: Any) -> dict[str, Any]:
    return await _run_system("github", node_input)


async def _chat_branch(node_input: Any) -> dict[str, Any]:
    return await _run_system("chat", node_input)


async def _cloud_branch(node_input: Any) -> dict[str, Any]:
    return await _run_system("nuvem", node_input)


def _branch_results(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        if value.get("workflow_system") in SYSTEMS:
            return [dict(value)]
        results: list[dict[str, Any]] = []
        for nested in value.values():
            results.extend(_branch_results(nested))
        return results
    if isinstance(value, (list, tuple)):
        results = []
        for nested in value:
            results.extend(_branch_results(nested))
        return results
    return []


def _finish(node_input: Any) -> dict[str, Any]:
    branches = _branch_results(node_input)
    if not branches:
        raise RuntimeError("JoinNode não entregou os resultados dos ramos do workflow")
    context = branches[0].get("workflow_context")
    if not isinstance(context, Mapping):
        raise RuntimeError("Os ramos do workflow não preservaram o contexto do pedido")
    payload = _decode_payload(context)

    # JoinNode pode entregar os resultados como um mapa por predecessor ou como
    # uma lista; manter a ordem canônica deixa a trilha estável entre execuções.
    by_system = {item["workflow_system"]: item for item in branches}
    missing_systems = set(SYSTEMS) - set(by_system)
    if missing_systems:
        raise RuntimeError(
            "JoinNode não entregou todos os sistemas: "
            + ", ".join(sorted(missing_systems))
        )
    ordered = [by_system[system] for system in SYSTEMS]
    falhas = [
        {"sistema": result["workflow_system"], **item}
        for result in ordered
        for item in result.get("resultados", [])
        if item.get("situacao") == "falhou"
    ]

    store = Store()
    request = store.get_request(payload["pedido_id"])
    if request is None:
        raise KeyError(payload["pedido_id"])
    state = request.get("estado", {})
    runs = state.setdefault("workflow_runs", [])
    runs.append(
        {
            "operation": payload["operation"],
            "stage": payload.get("stage", "all"),
            "systems": ordered,
            "errors": falhas,
        }
    )
    store.update_request(payload["pedido_id"], estado=state)
    store.audit(
        payload["pedido_id"],
        "workflow_concluido" if not falhas else "workflow_falhou",
        {"operation": payload["operation"], "stage": payload.get("stage", "all"), "errors": falhas},
    )
    return {"pedido_id": payload["pedido_id"], "errors": falhas}


_JOIN = JoinNode(name="aguardar_sistemas")
_WORKFLOW = Workflow(
    name="esteira_de_acessos_nimbus",
    edges=[
        ("START", _validate_and_calculate),
        (_validate_and_calculate, (_email_branch, _github_branch, _chat_branch, _cloud_branch)),
        ((_email_branch, _github_branch, _chat_branch, _cloud_branch), _JOIN),
        (_JOIN, _finish),
    ],
)


async def execute_workflow(
    *,
    pedido_id: str,
    operation: str,
    email: str,
    team_id: str,
    level: str,
    stage: str = "all",
) -> dict[str, Any]:
    """Executa uma etapa do grafo e devolve o estado persistido pelo nó final."""
    payload = {
        "pedido_id": pedido_id,
        "operation": operation,
        "email": email,
        "team_id": team_id,
        "level": level,
        "stage": stage,
    }
    store = Store()
    request_before = store.get_request(pedido_id)
    if request_before is None:
        raise KeyError(pedido_id)
    runs_before = len(request_before.get("estado", {}).get("workflow_runs", []))

    app_name = "nimbus-esteira"
    user_id = "api"
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app_name, user_id=user_id)
    runner = Runner(node=_WORKFLOW, app_name=app_name, session_service=sessions)
    message = types.Content(
        role="user",
        parts=[types.Part(text=json.dumps(payload, ensure_ascii=False))],
    )
    async for _event in runner.run_async(
        user_id=user_id,
        session_id=session.id,
        new_message=message,
    ):
        pass

    request = Store().get_request(pedido_id)
    if request is None:
        raise KeyError(pedido_id)
    state = request.get("estado", {})
    runs = state.get("workflow_runs", [])
    if len(runs) <= runs_before:
        raise RuntimeError("O workflow ADK terminou sem persistir o resultado desta etapa")
    latest = runs[-1]
    if latest.get("operation") != operation or latest.get("stage") != stage:
        raise RuntimeError("O workflow ADK não persistiu a etapa solicitada")
    return latest
