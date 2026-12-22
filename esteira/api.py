"""API HTTP da esteira de acessos Nimbus."""

from __future__ import annotations

import asyncio
import re
import unicodedata
import uuid
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from esteira.agent import PedidoExtraido, extrair_pedido
from esteira.auth import AuthSettings, Principal, get_current_principal
from esteira.diretorio import Diretorio
from esteira.persistencia import (
    AtorNaoAutorizado,
    ClaimInvalido,
    IdempotencyConflict,
    PendenciaInvalida,
    Store,
    bind_request_owner,
    reset_request_owner,
)
from esteira.politica import Policy
from esteira.workflow import execute_workflow


load_dotenv()
store = Store()


async def _renew_request_claim(pedido_id: str, owner: str, parent: asyncio.Task[Any]) -> None:
    while True:
        await asyncio.sleep(30)
        try:
            renewed = store.renew_request_claim(pedido_id, owner)
        except Exception:
            renewed = False
        if not renewed:
            parent.cancel("request claim lost")
            return


@asynccontextmanager
async def _claimed_request(pedido_id: str, owner: str | None = None):
    owner = owner or uuid.uuid4().hex
    if not store.claim_request(pedido_id, owner):
        raise ClaimInvalido(pedido_id)
    token = bind_request_owner(owner)
    parent = asyncio.current_task()
    if parent is None:
        reset_request_owner(token)
        raise RuntimeError("Execução de pedido requer uma task asyncio")
    heartbeat = asyncio.create_task(_renew_request_claim(pedido_id, owner, parent))
    try:
        yield owner
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        reset_request_owner(token)


def _recovery_principal(request: dict[str, Any]) -> Principal | None:
    actor = request.get("actor") or {}
    issuer, subject = actor.get("issuer"), actor.get("subject")
    if not isinstance(issuer, str) or not issuer or not isinstance(subject, str) or not subject:
        return None
    email = actor.get("email")
    if not isinstance(email, str) or not email:
        email = None
    roles = actor.get("roles")
    if not isinstance(roles, list):
        roles = []
    return Principal(
        issuer=issuer,
        subject=subject,
        email=email,
        email_verified=email is not None,
        roles=frozenset(role.casefold() for role in roles if isinstance(role, str)),
    )


async def _recover_request(pedido_id: str) -> None:
    request = store.get_request(pedido_id)
    if request is None:
        return
    principal = _recovery_principal(request)
    if principal is None:
        return
    owner = uuid.uuid4().hex
    try:
        async with _claimed_request(pedido_id, owner):
            try:
                store.audit(
                    pedido_id,
                    "pedido_retomado",
                    {"stage": "processando"},
                    actor={"issuer": "system:recovery", "subject": owner},
                )
                await _process(pedido_id, principal)
            except ClaimInvalido:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _set_failed(pedido_id, type(error).__name__)
    except ClaimInvalido:
        return
    except asyncio.CancelledError as error:
        if error.args == ("request claim lost",):
            return
        raise


async def _recovery_loop() -> None:
    while True:
        try:
            for pedido_id in store.recoverable_requests():
                await _recover_request(pedido_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep the worker alive; the next poll retries after SQLite/provider recovery.
            pass
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    store.initialize()
    recovery = asyncio.create_task(_recovery_loop())
    try:
        yield
    finally:
        recovery.cancel()
        await asyncio.gather(recovery, return_exceptions=True)


app = FastAPI(title="Esteira de acessos Nimbus", lifespan=lifespan)


def _actor(principal: Principal) -> dict[str, Any]:
    return {
        **principal.identity,
        "email": principal.verified_email,
        "roles": sorted(principal.roles),
    }


def _require_roles(principal: Principal, allowed: frozenset[str]) -> None:
    if not principal.roles.intersection(allowed):
        raise HTTPException(status_code=403, detail="Papel insuficiente")


def _authorize_read(request: dict[str, Any], principal: Principal) -> None:
    settings = AuthSettings.from_env()
    if principal.roles.intersection(settings.auditor_roles | settings.admin_roles):
        return
    actor = request.get("actor") or {}
    if (
        actor.get("issuer") == principal.issuer
        and actor.get("subject") == principal.subject
    ):
        return
    email = principal.verified_email
    if email and email == request.get("manager_email"):
        return
    raise HTTPException(status_code=403, detail="Acesso ao pedido não autorizado")


class PedidoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texto: str = Field(min_length=1)

    @field_validator("texto")
    @classmethod
    def texto_nao_vazio(cls, value: str) -> str:
        texto = value.strip()
        if not texto:
            raise ValueError("O texto do pedido não pode estar vazio")
        return texto


class RespostaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pendencia_id: str = Field(min_length=1)
    resposta: dict[str, Any]


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def _catalog_text(value: str) -> str:
    normalized = _normalize(value)
    # A extração é factual e pode preservar flexão de gênero; o catálogo do
    # diretório continua sendo a autoridade e precisa confirmar o valor final.
    return normalized.replace("engenheira-de-software", "engenheiro-de-software")


def _items(value: Any, keys: tuple[str, ...]) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in keys:
            if key in value:
                return _items(value[key], keys)
        if any(key in value for key in ("id", "slug", "nome", "name", "cargo", "nivel", "valor")):
            return [value]
        # Alguns servidores expõem catálogos como mapas de identificador para
        # registro ou nome, em vez de listas.
        return [
            ({"id": key, **item} if isinstance(item, dict) and "id" not in item else item)
            if isinstance(item, dict)
            else {"id": key, "nome": item}
            for key, item in value.items()
        ]
    return []


def _entry_candidates(entry: Any) -> list[str]:
    if isinstance(entry, str):
        return [entry]
    if isinstance(entry, dict):
        result = []
        for key in (
            "slug", "valor", "id", "time_id", "team_id", "nome", "name",
            "cargo", "nivel", "label", "time", "team",
        ):
            candidate = entry.get(key)
            if isinstance(candidate, str):
                result.append(candidate)
        return result
    return []


def _catalog_match(candidate: str, entries: list[Any]) -> str | None:
    wanted = _catalog_text(candidate)
    for entry in entries:
        if any(_catalog_text(option) == wanted for option in _entry_candidates(entry)):
            # A política usa chaves canônicas; prefira slug/valor ao rótulo
            # apresentado ao RH, e só use id quando o catálogo não tiver slug.
            if isinstance(entry, dict):
                for key in ("slug", "valor", "id", "nome", "name"):
                    value = entry.get(key)
                    if isinstance(value, str):
                        return value
            if isinstance(entry, str):
                return entry
    return None


def _nested_record(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if isinstance(value, dict):
        # Desembrulhe envelopes MCP antes de interpretar o próprio envelope como
        # registro; por exemplo, {"colaborador": {...}, "time": "..."}.
        for key in keys:
            nested = value.get(key)
            if isinstance(nested, (dict, list)):
                found = _nested_record(nested, keys)
                if found:
                    return found
        if any(
            key in value
            for key in ("email", "e-mail", "nome", "name", "time", "cargo", "nivel", "nível")
        ):
            return value
    elif isinstance(value, list):
        for nested in value:
            found = _nested_record(nested, keys)
            if found:
                return found
    return {}


def _recursive_field(value: Any, keys: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        for key in keys:
            if key in value and value[key] not in (None, ""):
                return value[key]
        for nested in value.values():
            result = _recursive_field(nested, keys)
            if result not in (None, ""):
                return result
    elif isinstance(value, list):
        for nested in value:
            result = _recursive_field(nested, keys)
            if result not in (None, ""):
                return result
    return None


def _found(value: Any) -> bool:
    if isinstance(value, dict):
        if isinstance(value.get("encontrado"), bool):
            return value["encontrado"]
        if isinstance(value.get("found"), bool):
            return value["found"]
        return bool(_nested_record(value, ("time", "colaborador", "resultado", "dados")))
    return False


def _manager(value: Any) -> str | None:
    candidate = _recursive_field(value, ("gestor", "nome_gestor", "responsavel", "manager"))
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    if isinstance(candidate, dict):
        email = _valid_email(candidate.get("email") or candidate.get("e-mail"))
        if email is not None:
            return email
        name = candidate.get("nome") or candidate.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _team_candidates(value: Any) -> list[str]:
    if isinstance(value, list):
        return [candidate for item in value for candidate in _team_candidates(item)]
    if not isinstance(value, dict):
        return []
    candidates = _entry_candidates(value)
    for key in ("time", "team", "resultado", "dados"):
        nested = value.get(key)
        if isinstance(nested, (dict, list)):
            candidates.extend(_team_candidates(nested))
    return candidates


def _canonical_team(value: Any, fallback: str, policy: Policy) -> str | None:
    candidates = [fallback, *_team_candidates(value)]
    for candidate in candidates:
        normalized = _normalize(candidate)
        for team_id in policy.team_ids:
            if _normalize(team_id) == normalized:
                return team_id
    return None


def _canonical_level(value: str, policy: Policy) -> str | None:
    normalized = _normalize(value)
    return next(
        (level for level in policy.levels if _normalize(level) == normalized),
        None,
    )


def _normalize_kind(value: str | None) -> str | None:
    if not value:
        return None
    words = set(_normalize(value).split("-"))
    admission = words & {"admissao", "contratacao", "contratar", "admitir"}
    termination = words & {"desligamento", "demissao", "desligar", "demitir"}
    if admission and not termination:
        return "admissao"
    if termination and not admission:
        return "desligamento"
    return None


def _full_name(value: str) -> str:
    # Emails fornecidos explicitamente são mantidos. Para nomes, remover títulos
    # e pontuação periférica sem alterar sobrenomes compostos.
    normalized = re.sub(r"\s+", " ", value).strip().strip(".,;: ")
    return re.sub(
        r"^(?:(?:srta|sra|sr|dra|dr|profa|prof|senhora|senhor)\.?\s+)+",
        "",
        normalized,
        flags=re.I,
    ).strip()


def _valid_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    return candidate if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", candidate) else None


def _email_from_name(value: str) -> str | None:
    if "@" in value:
        return _valid_email(value)
    parts = [part for part in re.split(r"\s+", _full_name(value)) if part]
    if len(parts) < 2:
        return None
    first = _normalize(parts[0])
    last = _normalize(parts[-1])
    if not first or not last:
        return None
    return f"{first}.{last}@nimbus.dev"


def _clean_answer(text: str, field: str | None = None) -> str:
    value = re.sub(r"\s+", " ", text).strip()
    if field == "time":
        value = re.sub(
            r"^(?:(?:é|eh|fica|será|vai ser)\s+)?"
            r"(?:(?:e\s+)?o\s+)?"
            r"(?:(?:do|da|no|na)\s+)?"
            r"time\b"
            r"(?:\s+(?:(?:e|é|eh)\s+)?(?:de|do|da)\s+)?",
            "",
            value,
            flags=re.I,
        )
    else:
        value = re.sub(
            r"^(?:e\s+)?(?:o\s+)?(?:time|cargo|nivel|nível)\s+(?:e\s+)?(?:de\s+)?",
            "",
            value,
            flags=re.I,
        )
        value = re.sub(
            r"^(?:é|eh|fica|será|vai ser|do|da|no|na)\s+", "", value, flags=re.I
        )
    return value.strip(" \t\r\n.,;:")


def _pending_message(field: str, person: str | None, issue: str | None = None) -> str:
    labels = {
        "tipo": "o tipo do pedido (admissão ou desligamento)",
        "pessoa": "o nome completo da pessoa",
        "time": f"o time de {person}" if person else "o time da pessoa",
        "cargo": f"o cargo de {person}" if person else "o cargo da pessoa",
        "nivel": f"o nível de {person}" if person else "o nível da pessoa",
    }
    if issue:
        return f"{issue} Informe novamente {labels.get(field, 'esse dado')}."
    return f"Qual é {labels.get(field, 'esse dado')}?"


def _set_failed(pedido_id: str, error_type: str) -> None:
    current = store.get_request(pedido_id)
    if current is None:
        raise KeyError(pedido_id)
    safe_error_type = re.sub(r"[^A-Za-z0-9_.-]", "_", error_type)[:80] or "unknown"
    state = current.get("estado", {})
    state["erro_tipo"] = safe_error_type
    store.update_request(
        pedido_id,
        situacao="falhou",
        estado=state,
        erro=safe_error_type,
    )
    store.audit(pedido_id, "pedido_falhou", {"erro_tipo": safe_error_type})


def _public_pending(pending: dict[str, Any] | None) -> dict[str, Any] | None:
    if pending is None:
        return None
    data = pending.get("dados", {})
    result = {
        "id": pending["pendencia_id"],
        "tipo": "aprovacao" if pending["tipo"] == "gestor" else "dado_faltante",
        "mensagem": pending["mensagem"],
    }
    if pending["tipo"] == "gestor":
        result["gestor"] = data.get("gestor")
        result["acessos_sensiveis"] = data.get("acessos_sensiveis", [])
    return result


def _public_request(pedido_id: str) -> dict[str, Any]:
    request = store.get_request(pedido_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    return {
        "pedido_id": request["pedido_id"],
        "situacao": request["situacao"],
        "pendencia": _public_pending(store.active_pending(pedido_id)),
        "pedido": request.get("pedido"),
        "acessos": request.get("acessos", {"criados": [], "revogados": []}),
    }


def _create_hr_pending(
    pedido_id: str,
    field: str,
    facts: dict[str, Any],
    *,
    issue: str | None = None,
) -> None:
    person = facts.get("pessoa") if isinstance(facts.get("pessoa"), str) else None
    state = store.get_request(pedido_id)["estado"]
    state["facts"] = facts
    state["pending_field"] = field
    store.update_request(pedido_id, estado=state)
    store.create_pending(
        pedido_id,
        "rh",
        _pending_message(field, person, issue),
        {"campo": field, "fatos": facts, "issue": issue},
    )


def _value(facts: dict[str, Any], key: str) -> str | None:
    value = facts.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _record_value(record: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        candidate = record.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, dict):
            nested = (
                candidate.get("slug")
                or candidate.get("valor")
                or candidate.get("id")
                or candidate.get("nome")
                or candidate.get("name")
            )
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


async def _validate_admission(
    pedido_id: str, facts: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    required = ("tipo", "pessoa", "time", "cargo", "nivel")
    missing = next((key for key in required if not _value(facts, key)), None)
    if missing:
        _create_hr_pending(pedido_id, missing, facts)
        return None, None, None

    person = _full_name(_value(facts, "pessoa") or "")
    email = _email_from_name(person)
    if not email:
        _create_hr_pending(
            pedido_id,
            "pessoa",
            facts,
            issue="Não consegui derivar um e-mail único a partir do nome informado.",
        )
        return None, None, None

    policy = Policy()
    async with Diretorio(store, pedido_id) as directory:
        team_result = await directory.consultar_time(_value(facts, "time") or "")
        if not _found(team_result):
            _create_hr_pending(
                pedido_id,
                "time",
                facts,
                issue=f"O time '{facts['time']}' não foi encontrado no diretório.",
            )
            return None, None, None

        team_id = _canonical_team(team_result, _value(facts, "time") or "", policy)
        if team_id is None:
            _create_hr_pending(
                pedido_id,
                "time",
                facts,
                issue=(
                    f"O time '{facts['time']}' foi encontrado, mas não tem uma regra explícita "
                    "na política de acessos."
                ),
            )
            return None, None, None

        catalog = await directory.listar_cargos()
        roles = _items(catalog, ("cargos", "roles"))
        levels = _items(catalog, ("niveis", "níveis", "levels"))
        role = _catalog_match(_value(facts, "cargo") or "", roles)
        if role is None:
            _create_hr_pending(
                pedido_id,
                "cargo",
                facts,
                issue=f"O cargo '{facts['cargo']}' não foi encontrado no diretório.",
            )
            return None, None, None
        level = _catalog_match(_value(facts, "nivel") or "", levels)
        if level is None:
            _create_hr_pending(
                pedido_id,
                "nivel",
                facts,
                issue=f"O nível '{facts['nivel']}' não foi encontrado no diretório.",
            )
            return None, None, None
        level = _canonical_level(level, policy)
        if level is None:
            _create_hr_pending(
                pedido_id,
                "nivel",
                facts,
                issue=(
                    f"O nível '{facts['nivel']}' foi encontrado no diretório, mas não tem uma "
                    "regra explícita na política de acessos."
                ),
            )
            return None, None, None

    manager = _manager(team_result)
    if not manager:
        raise RuntimeError("O diretório validou o time, mas não retornou seu gestor")
    manager_email = _valid_email(manager)
    if manager_email is None:
        async with Diretorio(store, pedido_id) as directory:
            manager_result = await directory.consultar_colaborador(manager)
        manager_record = _nested_record(
            manager_result, ("colaborador", "resultado", "dados", "pessoa")
        )
        manager_email = _valid_email(_record_value(manager_record, "email", "e-mail"))
    if manager_email is None:
        raise RuntimeError("O diretório não forneceu e-mail válido para o gestor designado")
    normalized_facts = {
        "tipo": "admissao",
        "pessoa": person,
        "time": team_id,
        "cargo": role,
        "nivel": level,
    }
    return normalized_facts, email, manager_email


async def _validate_termination(
    pedido_id: str, facts: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    missing = next((key for key in ("tipo", "pessoa") if not _value(facts, key)), None)
    if missing:
        _create_hr_pending(pedido_id, missing, facts)
        return None, None, None
    person = _value(facts, "pessoa") or ""
    async with Diretorio(store, pedido_id) as directory:
        result = await directory.consultar_colaborador(person)
        if not _found(result):
            _create_hr_pending(
                pedido_id,
                "pessoa",
                facts,
                issue=f"A pessoa '{person}' não foi encontrada como colaboradora ativa no diretório.",
            )
            return None, None, None

        record = _nested_record(result, ("colaborador", "resultado", "dados", "pessoa"))
        email = _valid_email(_record_value(record, "email", "e-mail"))
        team = _record_value(record, "time", "team", "time_id")
        role_candidate = _record_value(record, "cargo", "role")
        level_candidate = _record_value(record, "nivel", "nível", "level")
        missing_record = next(
            (
                key
                for key, value in (
                    ("e-mail", email),
                    ("time", team),
                    ("cargo", role_candidate),
                    ("nivel", level_candidate),
                )
                if not value
            ),
            None,
        )
        if missing_record:
            # Em desligamento, não aceitamos que RH substitua fatos ausentes no
            # registro autoritativo por valores não validados para revogar acesso.
            raise RuntimeError(f"O diretório não forneceu {missing_record} válido para {person}")

        team_result = await directory.consultar_time(team or "")
        if not _found(team_result):
            raise RuntimeError(f"O time registrado '{team}' não foi encontrado no diretório")
        catalog = await directory.listar_cargos()
        roles = _items(catalog, ("cargos", "roles"))
        levels = _items(catalog, ("niveis", "níveis", "levels"))
        role = _catalog_match(role_candidate or "", roles)
        level = _catalog_match(level_candidate or "", levels)
        if role is None:
            raise RuntimeError(f"O cargo registrado '{role_candidate}' não foi encontrado no diretório")
        if level is None:
            raise RuntimeError(f"O nível registrado '{level_candidate}' não foi encontrado no diretório")

    policy = Policy()
    team_id = _canonical_team(team_result, team or "", policy)
    if team_id is None:
        raise RuntimeError(f"O time registrado '{team}' não possui regra explícita na política")
    level = _canonical_level(level, policy)
    if level is None:
        raise RuntimeError(
            f"O nível registrado '{level_candidate}' não possui regra explícita na política"
        )

    normalized_facts = {
        "tipo": "desligamento",
        "pessoa": _record_value(record, "nome", "name") or person,
        "time": team_id,
        "cargo": role,
        "nivel": level,
    }
    return normalized_facts, email, None


async def _process(pedido_id: str, principal: Principal) -> None:
    request = store.get_request(pedido_id)
    if request is None:
        raise KeyError(pedido_id)
    state = request.get("estado", {})
    facts = state.get("facts")
    if not isinstance(facts, dict):
        extracted: PedidoExtraido = await extrair_pedido(request["texto"])
        facts = extracted.model_dump()
        state["facts"] = facts
        store.update_request(pedido_id, estado=state)
        store.audit(pedido_id, "pedido_estruturado", facts)

    kind = _normalize_kind(_value(facts, "tipo"))
    if kind is None:
        _create_hr_pending(
            pedido_id,
            "tipo",
            facts,
            issue="Não identifiquei se o pedido é uma admissão ou um desligamento.",
        )
        return
    facts["tipo"] = kind
    state["facts"] = facts
    store.update_request(pedido_id, estado=state)
    if kind == "desligamento":
        _require_roles(principal, AuthSettings.from_env().rh_roles)

    if kind == "admissao" and isinstance(state.get("aprovacao_sensiveis"), bool):
        # The manager decision is only possible after the initial validation. Reuse
        # those persisted facts so approval recovery does not depend on a second
        # directory lookup or create a new RH pendency after the decision.
        normalized = request.get("pedido")
        email = _valid_email(state.get("email"))
        manager = request.get("manager_email")
        if (
            not isinstance(normalized, dict)
            or normalized.get("tipo") != "admissao"
            or not all(isinstance(normalized.get(key), str) for key in ("time", "cargo", "nivel"))
            or email is None
            or not isinstance(manager, str)
        ):
            raise RuntimeError("A decisão do gestor não possui fatos validados persistidos")
    elif kind == "admissao":
        normalized, email, manager = await _validate_admission(pedido_id, facts)
    else:
        normalized, email, manager = await _validate_termination(pedido_id, facts)
    if normalized is None or email is None:
        return

    request = store.get_request(pedido_id)
    state = request["estado"]
    state.update({"email": email, "team_id": normalized["time"], "level": normalized["nivel"]})
    state.pop("pending_field", None)
    store.update_request(
        pedido_id,
        pedido=normalized,
        estado=state,
        manager_email=manager if kind == "admissao" else None,
    )
    store.audit(
        pedido_id,
        "fatos_validados",
        {
            "time": normalized["time"],
            "cargo": normalized["cargo"],
            "nivel": normalized["nivel"],
        },
    )

    policy = Policy()
    partition = policy.partition(normalized["time"], normalized["nivel"])
    if kind == "admissao":
        sensitive = policy.sensitive_resources(partition)
        approval = state.get("aprovacao_sensiveis")
        if sensitive and approval is False:
            # A refusal is durably stored with the pendency consumption. Never
            # re-enter the grant stage when recovering a refused request.
            store.update_request(pedido_id, situacao="concluido")
            store.audit(pedido_id, "pedido_concluido", {"tipo": "admissao"})
            return

        stage = "sensiveis" if sensitive and approval is True else "nao_sensiveis"
        result = await execute_workflow(
            pedido_id=pedido_id,
            operation="grant",
            email=email,
            team_id=normalized["time"],
            level=normalized["nivel"],
            stage=stage,
        )
        if result["errors"]:
            _set_failed(pedido_id, "workflow_failed")
            return
        if sensitive and approval is not True:
            store.create_pending(
                pedido_id,
                "gestor",
                f"Aguardando aprovação de {manager} para os acessos sensíveis.",
                {"gestor": manager, "acessos_sensiveis": sensitive},
            )
            return
        store.update_request(pedido_id, situacao="concluido")
        store.audit(pedido_id, "pedido_concluido", {"tipo": "admissao"})
        return

    result = await execute_workflow(
        pedido_id=pedido_id,
        operation="revoke",
        email=email,
        team_id=normalized["time"],
        level=normalized["nivel"],
        stage="all",
    )
    if result["errors"]:
        _set_failed(pedido_id, "workflow_failed")
        return
    store.update_request(pedido_id, situacao="concluido")
    store.audit(pedido_id, "pedido_concluido", {"resultado": "desligamento"})


@app.post("/pedidos", status_code=status.HTTP_201_CREATED)
async def create_request(
    body: PedidoBody,
    response: Response,
    principal: Principal = Depends(get_current_principal),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    try:
        pedido_id, created = store.create_request(
            body.texto,
            actor=_actor(principal),
            idempotency_key=idempotency_key,
        )
    except IdempotencyConflict as error:
        raise HTTPException(
            status_code=409,
            detail="Idempotency-Key já foi usada com conteúdo diferente",
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    if not created:
        response.status_code = status.HTTP_200_OK
        return _public_request(pedido_id)

    try:
        async with _claimed_request(pedido_id):
            try:
                await _process(pedido_id, principal)
            except HTTPException as error:
                if error.status_code == status.HTTP_403_FORBIDDEN:
                    _set_failed(pedido_id, "authorization_denied")
                raise
            except Exception as error:
                _set_failed(pedido_id, type(error).__name__)
    except ClaimInvalido as error:
        raise HTTPException(status_code=409, detail="Pedido já está sendo processado") from error
    return _public_request(pedido_id)


@app.post("/pedidos/{pedido_id}/respostas")
async def answer_pending(
    pedido_id: str,
    body: RespostaBody,
    principal: Principal = Depends(get_current_principal),
) -> dict[str, Any]:
    request = store.get_request(pedido_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    pending = store.get_pending(pedido_id, body.pendencia_id)
    if pending is None:
        _authorize_read(request, principal)
        raise HTTPException(status_code=409, detail="Pendência inexistente, obsoleta ou já respondida")

    if pending["tipo"] == "gestor":
        designated_manager = request.get("manager_email")
        verified_email = principal.verified_email
        if (
            not isinstance(designated_manager, str)
            or not verified_email
            or verified_email.casefold() != designated_manager.casefold()
        ):
            raise HTTPException(status_code=403, detail="Somente o gestor designado pode decidir")
        approved = body.resposta.get("aprovado")
        if not isinstance(approved, bool):
            raise HTTPException(status_code=422, detail="A resposta do gestor requer aprovado: true ou false")
        normalized_answer = {"aprovado": approved}
    elif pending["tipo"] == "rh":
        _require_roles(principal, AuthSettings.from_env().rh_roles)
        answer = body.resposta.get("texto")
        if not isinstance(answer, str) or not answer.strip():
            raise HTTPException(status_code=422, detail="A resposta do RH requer um campo texto não vazio")
        field = pending.get("dados", {}).get("campo")
        if field not in {"tipo", "pessoa", "time", "cargo", "nivel"}:
            raise HTTPException(status_code=409, detail="Campo da pendência inválido ou obsoleto")
        cleaned_answer = _clean_answer(answer, field)
        if not cleaned_answer:
            raise HTTPException(status_code=422, detail="A resposta do RH não contém um valor válido")
        normalized_answer = {"texto": cleaned_answer}
    else:
        raise HTTPException(status_code=409, detail="Tipo de pendência inválido ou obsoleto")

    if pending["respondida"]:
        if pending["resposta"] == normalized_answer:
            return _public_request(pedido_id)
        raise HTTPException(status_code=409, detail="Pendência já respondida com conteúdo diferente")
    if not pending["ativa"]:
        raise HTTPException(status_code=409, detail="Pendência inexistente, obsoleta ou já respondida")

    owner = uuid.uuid4().hex
    try:
        store.consume_pending(
            pedido_id,
            body.pendencia_id,
            normalized_answer,
            actor=_actor(principal),
            owner=owner,
        )
    except PendenciaInvalida as error:
        # Another request may have consumed the same pendency while this request
        # was validating its answer. Accept only an equivalent durable replay.
        latest = store.get_pending(pedido_id, body.pendencia_id)
        if latest and latest["respondida"] and latest["resposta"] == normalized_answer:
            return _public_request(pedido_id)
        raise HTTPException(
            status_code=409,
            detail="Pendência inexistente, obsoleta ou respondida com conteúdo diferente",
        ) from error
    except AtorNaoAutorizado as error:
        raise HTTPException(status_code=403, detail="Somente o gestor designado pode decidir") from error

    try:
        async with _claimed_request(pedido_id, owner):
            try:
                await _process(pedido_id, principal)
            except HTTPException as error:
                if error.status_code == status.HTTP_403_FORBIDDEN:
                    _set_failed(pedido_id, "authorization_denied")
                raise
            except Exception as error:
                _set_failed(pedido_id, type(error).__name__)
    except ClaimInvalido as error:
        # The durable decision/facts remain queued for the recovery worker.
        raise HTTPException(status_code=409, detail="Pedido aguardando retomada do processamento") from error
    return _public_request(pedido_id)


@app.get("/pedidos/{pedido_id}")
async def get_request(
    pedido_id: str,
    principal: Principal = Depends(get_current_principal),
) -> dict[str, Any]:
    request = store.get_request(pedido_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    _authorize_read(request, principal)
    return _public_request(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def get_trail(
    pedido_id: str,
    principal: Principal = Depends(get_current_principal),
) -> list[dict[str, Any]]:
    request = store.get_request(pedido_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    _authorize_read(request, principal)
    return store.trail(pedido_id)


def main() -> None:
    import uvicorn

    uvicorn.run("esteira.api:app", host="127.0.0.1", port=8000)
