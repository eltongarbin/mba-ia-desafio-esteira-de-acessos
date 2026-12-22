import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from esteira import api
from esteira.auth import Principal, get_current_principal
from esteira.persistencia import PendenciaInvalida, Store


TEST_PRINCIPAL = Principal(
    issuer="https://issuer.test",
    subject="test-user",
    email="rh@nimbus.dev",
    email_verified=True,
    roles=frozenset({"rh", "admin", "auditor"}),
)


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    store = Store(tmp_path / "esteira-test.sqlite3")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setenv("OIDC_ISSUER", TEST_PRINCIPAL.issuer)
    monkeypatch.setenv("OIDC_AUDIENCE", "esteira-test")
    monkeypatch.setenv("OIDC_JWKS_URL", "https://issuer.test/.well-known/jwks.json")
    api.app.dependency_overrides[get_current_principal] = lambda: TEST_PRINCIPAL
    try:
        with TestClient(api.app) as client:
            yield client, store
    finally:
        api.app.dependency_overrides.pop(get_current_principal, None)


@pytest.fixture
def controlled_directory(monkeypatch):
    queries = []

    class DirectoryStub:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def consultar_time(self, name):
            queries.append(name)
            if name.strip().casefold() == "dados":
                return {
                    "encontrado": True,
                    "time": {"id": "dados", "nome": "Dados", "gestor": "Gestor Nimbus"},
                }
            return {"encontrado": False}

        async def consultar_colaborador(self, name):
            if name == "Gestor Nimbus":
                return {
                    "encontrado": True,
                    "nome": "Gestor Nimbus",
                    "email": "gestor@nimbus.dev",
                }
            return {"encontrado": False}

        async def listar_cargos(self):
            return {
                "cargos": [{"slug": "engenheiro-de-software"}],
                "niveis": ["junior", "pleno", "senior"],
            }

    monkeypatch.setattr(api, "Diretorio", DirectoryStub)
    return queries


def _set_principal(principal: Principal) -> None:
    api.app.dependency_overrides[get_current_principal] = lambda: principal


def _principal(
    subject: str,
    *,
    email: str | None = None,
    email_verified: bool = True,
    roles: frozenset[str] = frozenset(),
) -> Principal:
    return Principal(
        issuer=TEST_PRINCIPAL.issuer,
        subject=subject,
        email=email,
        email_verified=email_verified,
        roles=roles,
    )


def _create_team_pending(store):
    facts = {
        "tipo": "admissao",
        "pessoa": "Carla Mendes",
        "time": "",
        "cargo": "engenheiro-de-software",
        "nivel": "junior",
    }
    pedido_id, _ = store.create_request(
        "Admissão da Carla Mendes",
        actor={
            **TEST_PRINCIPAL.identity,
            "email": TEST_PRINCIPAL.verified_email,
        },
        idempotency_key="test-rh-pending",
    )
    store.update_request(
        pedido_id,
        estado={"facts": facts, "pending_field": "time"},
    )
    pendencia_id = store.create_pending(
        pedido_id,
        "rh",
        "Informe o time da pessoa.",
        {"campo": "time", "fatos": facts},
    )
    return pedido_id, pendencia_id


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("É do time de Dados", "Dados"),
        ("  é DO TIME DE dados.  ", "dados"),
        ("O time é de Dados", "Dados"),
        ("Time: Dados", "Dados"),
        ("no time de Dados", "Dados"),
        ("no time da Plataforma", "Plataforma"),
        ("Dados", "Dados"),
    ],
)
def test_clean_team_answer_removes_conversational_prefix(answer, expected):
    assert api._clean_answer(answer, "time") == expected


@pytest.mark.parametrize(
    ("name", "expected_email"),
    [
        ("Sra. Carla Mendes", "carla.mendes@nimbus.dev"),
        ("Dr. Alan Turing", "alan.turing@nimbus.dev"),
        ("senhora Ada Lovelace", "ada.lovelace@nimbus.dev"),
    ],
)
def test_honorifics_do_not_change_derived_identity(name, expected_email):
    assert api._email_from_name(name) == expected_email


def test_rh_answer_validates_normalized_team_with_directory(
    api_client, controlled_directory, monkeypatch
):
    client, store = api_client
    pedido_id, pendencia_id = _create_team_pending(store)
    workflow_calls = []

    async def successful_workflow(**kwargs):
        workflow_calls.append(kwargs)
        return {"errors": []}

    monkeypatch.setattr(api, "execute_workflow", successful_workflow)

    response = client.post(
        f"/pedidos/{pedido_id}/respostas",
        json={
            "pendencia_id": pendencia_id,
            "resposta": {"texto": "É do time de Dados"},
        },
    )

    assert response.status_code == 200
    result = response.json()
    assert result["situacao"] == "concluido"
    assert result["pedido"]["time"] == "dados"
    assert controlled_directory == ["Dados"]
    assert len(workflow_calls) == 1

    replay = client.post(
        f"/pedidos/{pedido_id}/respostas",
        json={"pendencia_id": pendencia_id, "resposta": {"texto": "Dados"}},
    )
    conflict = client.post(
        f"/pedidos/{pedido_id}/respostas",
        json={"pendencia_id": pendencia_id, "resposta": {"texto": "Plataforma"}},
    )

    assert replay.status_code == 200
    assert replay.json()["pedido_id"] == pedido_id
    assert conflict.status_code == 409
    assert len(workflow_calls) == 1


def test_manager_email_from_nested_directory_record_skips_name_lookup(
    api_client, monkeypatch
):
    client, store = api_client
    pedido_id, pendencia_id = _create_team_pending(store)
    workflow_calls = []

    class NestedManagerDirectory:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def consultar_time(self, _name):
            return {
                "encontrado": True,
                "time": {
                    "id": "dados",
                    "nome": "Dados",
                    "gestor": {
                        "id": "gestor-1",
                        "nome": "Gestor Nimbus",
                        "email": "GESTOR@NIMBUS.DEV",
                    },
                },
            }

        async def consultar_colaborador(self, _name):
            pytest.fail("the nested manager email should avoid a name lookup")

        async def listar_cargos(self):
            return {
                "cargos": [{"slug": "engenheiro-de-software"}],
                "niveis": ["junior", "pleno", "senior"],
            }

    async def successful_workflow(**kwargs):
        workflow_calls.append(kwargs)
        return {"errors": []}

    monkeypatch.setattr(api, "Diretorio", NestedManagerDirectory)
    monkeypatch.setattr(api, "execute_workflow", successful_workflow)

    response = client.post(
        f"/pedidos/{pedido_id}/respostas",
        json={"pendencia_id": pendencia_id, "resposta": {"texto": "Dados"}},
    )

    assert response.status_code == 200
    assert store.get_request(pedido_id)["manager_email"] == "gestor@nimbus.dev"
    assert len(workflow_calls) == 1


def test_unknown_team_remains_pending_after_directory_validation(
    api_client, controlled_directory, monkeypatch
):
    client, store = api_client
    pedido_id, pendencia_id = _create_team_pending(store)

    async def unexpected_workflow(**_kwargs):
        pytest.fail("workflow must not start for an unknown team")

    monkeypatch.setattr(api, "execute_workflow", unexpected_workflow)

    response = client.post(
        f"/pedidos/{pedido_id}/respostas",
        json={
            "pendencia_id": pendencia_id,
            "resposta": {"texto": "É do time de Desconhecido"},
        },
    )

    assert response.status_code == 200
    result = response.json()
    assert result["situacao"] == "aguardando_resposta"
    assert result["pendencia"]["tipo"] == "dado_faltante"
    assert "Desconhecido" in result["pendencia"]["mensagem"]
    assert controlled_directory == ["Desconhecido"]


def test_identical_rh_answer_is_idempotent_when_consume_races(api_client, monkeypatch):
    client, store = api_client
    request_id, pending_id = _create_team_pending(store)
    original_consume_pending = store.consume_pending

    def competing_consumer_wins(
        pedido_id, pendencia_id, answer, actor=None, *, owner=None, lease_seconds=120
    ):
        # Commit the same answer as if another API worker won the transaction,
        # then surface the stale-read signal seen by the losing worker.
        original_consume_pending(
            pedido_id,
            pendencia_id,
            answer,
            actor=actor,
            owner="competing-worker",
            lease_seconds=lease_seconds,
        )
        raise PendenciaInvalida(pendencia_id)

    monkeypatch.setattr(store, "consume_pending", competing_consumer_wins)
    process_calls = []

    async def process_once(pedido_id, _principal):
        process_calls.append(pedido_id)

    monkeypatch.setattr(api, "_process", process_once)
    response = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"texto": "Dados"}},
    )

    assert response.status_code == 200
    assert response.json()["situacao"] == "processando"
    assert process_calls == []
    assert store.get_pending(request_id, pending_id)["resposta"] == {"texto": "Dados"}


def test_whitespace_only_request_is_rejected_without_persistence(api_client):
    client, store = api_client

    response = client.post("/pedidos", json={"texto": "  \t\n  "})

    assert response.status_code == 422
    with sqlite3.connect(store.path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM pedidos").fetchone()[0]
    assert count == 0


def test_post_is_idempotent_and_rejects_key_reuse_with_different_payload(
    api_client, monkeypatch
):
    client, store = api_client
    process_calls = []

    async def process_once(pedido_id, principal):
        process_calls.append((pedido_id, principal.subject))

    monkeypatch.setattr(api, "_process", process_once)
    headers = {"Idempotency-Key": "hire-2026-001"}
    body = {"texto": "Admissão de Carla Mendes"}

    first = client.post("/pedidos", json=body, headers=headers)
    replay = client.post("/pedidos", json=body, headers=headers)
    conflict = client.post(
        "/pedidos",
        json={"texto": "Admissão de outra pessoa"},
        headers=headers,
    )

    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["pedido_id"] == first.json()["pedido_id"]
    assert conflict.status_code == 409
    assert len(process_calls) == 1
    assert process_calls[0][1] == TEST_PRINCIPAL.subject
    assert store.get_request(first.json()["pedido_id"])["actor"] == {
        "issuer": TEST_PRINCIPAL.issuer,
        "subject": TEST_PRINCIPAL.subject,
        "email": TEST_PRINCIPAL.verified_email,
        "roles": ["admin", "auditor", "rh"],
    }


def test_request_and_audit_trail_are_limited_to_owner_manager_or_auditor(api_client):
    client, store = api_client
    request_id, _ = store.create_request(
        "Pedido de acesso",
        actor={"issuer": TEST_PRINCIPAL.issuer, "subject": "owner", "email": "owner@nimbus.dev"},
        idempotency_key="owned-request",
    )
    store.update_request(request_id, manager_email="manager@nimbus.dev")

    _set_principal(_principal("unrelated", email="other@nimbus.dev"))
    assert client.get(f"/pedidos/{request_id}").status_code == 403
    assert client.get(f"/pedidos/{request_id}/trilha").status_code == 403

    _set_principal(_principal("manager", email="manager@nimbus.dev"))
    assert client.get(f"/pedidos/{request_id}").status_code == 200
    assert client.get(f"/pedidos/{request_id}/trilha").status_code == 200

    _set_principal(_principal("auditor", roles=frozenset({"auditor"})))
    assert client.get(f"/pedidos/{request_id}").status_code == 200
    assert client.get(f"/pedidos/{request_id}/trilha").status_code == 200


def test_unverified_manager_email_cannot_approve_and_pending_remains_active(api_client):
    client, store = api_client
    request_id, _ = store.create_request(
        "Admissão de Carla Mendes",
        actor={"issuer": TEST_PRINCIPAL.issuer, "subject": "requester"},
        idempotency_key="manager-approval",
    )
    store.update_request(
        request_id,
        estado={"email": "carla@nimbus.dev", "team_id": "dados", "level": "junior"},
        manager_email="manager@nimbus.dev",
    )
    pending_id = store.create_pending(
        request_id,
        "gestor",
        "Aguardando aprovação do gestor.",
        {"gestor": "Gestor Nimbus", "acessos_sensiveis": ["github:admin"]},
    )

    _set_principal(
        _principal("unverified-manager", email="manager@nimbus.dev", email_verified=False)
    )
    response = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": True}},
    )

    assert response.status_code == 403
    assert store.active_pending(request_id)["pendencia_id"] == pending_id


def test_rh_pending_requires_role_even_for_request_owner(api_client, monkeypatch):
    client, store = api_client
    request_id, pending_id = _create_team_pending(store)
    _set_principal(_principal(TEST_PRINCIPAL.subject, email="rh@nimbus.dev"))

    response = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"texto": "Dados"}},
    )

    assert response.status_code == 403
    assert store.active_pending(request_id)["pendencia_id"] == pending_id

    async def process_once(_pedido_id, _principal):
        return None

    monkeypatch.setattr(api, "_process", process_once)
    _set_principal(_principal("rh-responder", email="rh-outro@nimbus.dev", roles=frozenset({"rh"})))
    authorized = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"texto": "Dados"}},
    )

    assert authorized.status_code == 200
    assert store.active_pending(request_id) is None


def test_designated_manager_can_record_sensitive_access_decision(api_client, monkeypatch):
    client, store = api_client
    request_id, _ = store.create_request(
        "Admissão de Carla Mendes",
        actor={"issuer": TEST_PRINCIPAL.issuer, "subject": "requester"},
        idempotency_key="manager-decision",
    )
    facts = {
        "tipo": "admissao",
        "pessoa": "Carla Mendes",
        "time": "plataforma",
        "cargo": "engenheiro-de-software",
        "nivel": "junior",
    }
    store.update_request(
        request_id,
        pedido={
            "tipo": "admissao",
            "pessoa": "Carla Mendes",
            "time": "plataforma",
            "cargo": "engenheiro-de-software",
            "nivel": "junior",
        },
        estado={
            "facts": facts,
            "email": "carla@nimbus.dev",
            "team_id": "plataforma",
            "level": "junior",
        },
        manager_email="manager@nimbus.dev",
    )
    pending_id = store.create_pending(
        request_id,
        "gestor",
        "Aguardando aprovação do gestor.",
        {"gestor": "Gestor Nimbus", "acessos_sensiveis": ["github:infraestrutura"]},
    )
    _set_principal(_principal("manager", email="manager@nimbus.dev"))
    workflow_calls = []

    async def capture_workflow(**kwargs):
        workflow_calls.append(kwargs)
        return {"errors": []}

    monkeypatch.setattr(api, "execute_workflow", capture_workflow)

    response = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": False}},
    )

    assert response.status_code == 200
    assert response.json()["situacao"] == "concluido"
    assert store.active_pending(request_id) is None
    assert workflow_calls == []

    replay = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": False}},
    )
    conflict = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": True}},
    )
    assert replay.status_code == 200
    assert replay.json()["situacao"] == "concluido"
    assert conflict.status_code == 409

    with sqlite3.connect(store.path) as connection:
        audit_event = connection.execute(
            """SELECT etapa, detalhe_json, actor_issuer, actor_subject, actor_email
               FROM auditoria WHERE pedido_id = ? AND etapa = 'decisao_gestor'""",
            (request_id,),
        ).fetchone()
    assert audit_event[0] == "decisao_gestor"
    assert json.loads(audit_event[1]) == {
        "pendencia_id": pending_id,
        "tipo": "gestor",
        "aprovado": False,
    }
    assert audit_event[2:] == (
        TEST_PRINCIPAL.issuer,
        "manager",
        "manager@nimbus.dev",
    )


def test_audit_allowlist_discards_free_text_and_records_authenticated_actor(api_client):
    _client, store = api_client
    request_id, _ = store.create_request(
        "Admissão da pessoa",
        actor={
            "issuer": TEST_PRINCIPAL.issuer,
            "subject": TEST_PRINCIPAL.subject,
            "email": TEST_PRINCIPAL.verified_email,
        },
        idempotency_key="audit-privacy",
    )
    store.audit(
        request_id,
        "fatos_validados",
        {"time": "dados", "cargo": "engineer", "texto": "livre e sensível", "token": "secret"},
    )

    with sqlite3.connect(store.path) as connection:
        detail, issuer, subject, email = connection.execute(
            """SELECT detalhe_json, actor_issuer, actor_subject, actor_email FROM auditoria
               WHERE pedido_id = ? AND etapa = 'fatos_validados'""",
            (request_id,),
        ).fetchone()

    assert json.loads(detail) == {"time": "dados", "cargo": "engineer"}
    assert (issuer, subject, email) == (
        TEST_PRINCIPAL.issuer,
        TEST_PRINCIPAL.subject,
        TEST_PRINCIPAL.verified_email,
    )


def test_designated_manager_approval_runs_only_sensitive_stage_once(api_client, monkeypatch):
    client, store = api_client
    request_id, _ = store.create_request(
        "Admissão de Carla Mendes",
        actor={"issuer": TEST_PRINCIPAL.issuer, "subject": "requester"},
        idempotency_key="manager-positive-decision",
    )
    facts = {
        "tipo": "admissao",
        "pessoa": "Carla Mendes",
        "time": "plataforma",
        "cargo": "engenheiro-de-software",
        "nivel": "junior",
    }
    store.update_request(
        request_id,
        pedido={
            "tipo": "admissao",
            "pessoa": "Carla Mendes",
            "time": "plataforma",
            "cargo": "engenheiro-de-software",
            "nivel": "junior",
        },
        estado={
            "facts": facts,
            "email": "carla@nimbus.dev",
            "team_id": "plataforma",
            "level": "junior",
        },
        manager_email="manager@nimbus.dev",
    )
    pending_id = store.create_pending(
        request_id,
        "gestor",
        "Aguardando aprovação do gestor.",
        {"gestor": "Gestor Nimbus", "acessos_sensiveis": ["github:infraestrutura"]},
    )
    manager = _principal("manager", email="manager@nimbus.dev")
    _set_principal(manager)
    workflow_calls = []

    async def capture_workflow(**kwargs):
        workflow_calls.append(kwargs)
        return {"errors": []}

    monkeypatch.setattr(api, "execute_workflow", capture_workflow)

    response = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": True}},
    )

    assert response.status_code == 200
    assert response.json()["situacao"] == "concluido"
    persisted = store.get_request(request_id)
    assert persisted["estado"]["aprovacao_sensiveis"] is True
    assert persisted["estado"]["aprovador"] == {
        "issuer": manager.issuer,
        "subject": manager.subject,
    }
    assert len(workflow_calls) == 1
    assert workflow_calls[0]["stage"] == "sensiveis"
    assert workflow_calls[0]["operation"] == "grant"

    replay = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": True}},
    )
    conflict = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": False}},
    )
    assert replay.status_code == 200
    assert conflict.status_code == 409
    assert len(workflow_calls) == 1

    trail = store.trail(request_id)
    decision = next(event for event in trail if event["etapa"] == "decisao_gestor")
    assert decision["detalhe"] == {
        "pendencia_id": pending_id,
        "tipo": "gestor",
        "aprovado": True,
    }
    with sqlite3.connect(store.path) as connection:
        decision_actor = connection.execute(
            """SELECT actor_issuer, actor_subject, actor_email FROM auditoria
               WHERE pedido_id = ? AND etapa = 'decisao_gestor'""",
            (request_id,),
        ).fetchone()
    assert decision_actor == (manager.issuer, manager.subject, manager.verified_email)
    stages = [event["etapa"] for event in trail]
    assert stages.index("decisao_gestor") < stages.index("fatos_validados")
    assert stages.index("fatos_validados") < stages.index("pedido_concluido")


def test_automatic_request_deduplication_is_scoped_to_authenticated_actor(
    api_client, monkeypatch
):
    client, store = api_client
    process_calls = []

    async def process_once(pedido_id, principal):
        process_calls.append((pedido_id, principal.subject))

    monkeypatch.setattr(api, "_process", process_once)
    first = client.post("/pedidos", json={"texto": "  Admissão da Carla Mendes  "})
    replay = client.post("/pedidos", json={"texto": "admissão da carla mendes"})

    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["pedido_id"] == first.json()["pedido_id"]
    assert len(process_calls) == 1

    other_actor = _principal("another-requester", email="other@nimbus.dev")
    _set_principal(other_actor)
    separate = client.post("/pedidos", json={"texto": "admissão da carla mendes"})

    assert separate.status_code == 201
    assert separate.json()["pedido_id"] != first.json()["pedido_id"]
    assert len(process_calls) == 2
    assert process_calls[1][1] == other_actor.subject
    assert store.get_request(separate.json()["pedido_id"])["actor"]["subject"] == other_actor.subject


def test_manager_pending_survives_api_process_restart(tmp_path):
    database = tmp_path / "restart.sqlite3"
    environment = os.environ.copy()
    environment.update(
        {
            "NIMBUS_DB_PATH": str(database),
            "PYTHON_DOTENV_DISABLED": "1",
            "OIDC_ISSUER": "https://issuer.test",
            "OIDC_AUDIENCE": "esteira-test",
            "OIDC_JWKS_URL": "https://issuer.test/.well-known/jwks.json",
        }
    )
    create_pending = r'''
import json
from esteira.persistencia import Store

store = Store()
store.initialize()
request_id, _ = store.create_request(
    "Admissão de Carla Mendes",
    actor={"issuer": "https://issuer.test", "subject": "requester"},
    idempotency_key="restart-pending",
)
store.update_request(
    request_id,
    pedido={"tipo": "admissao", "pessoa": "Carla Mendes", "time": "plataforma",
            "cargo": "engenheiro-de-software", "nivel": "junior"},
    estado={"facts": {"tipo": "admissao", "pessoa": "Carla Mendes", "time": "Plataforma",
                       "cargo": "engenheiro-de-software", "nivel": "junior"},
            "email": "carla@nimbus.dev", "team_id": "plataforma", "level": "junior"},
    manager_email="manager@nimbus.dev",
)
pending_id = store.create_pending(
    request_id, "gestor", "Aguardando aprovação do gestor.",
    {"gestor": "Gestor Nimbus", "acessos_sensiveis": ["github:infraestrutura"]},
)
print(json.dumps({"pedido_id": request_id, "pendencia_id": pending_id}))
'''
    created = subprocess.run(
        [sys.executable, "-c", create_pending],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    identifiers = json.loads(created.stdout)

    answer_pending = r'''
import json
from fastapi.testclient import TestClient
from esteira import api
from esteira.auth import Principal, get_current_principal

principal = Principal(
    issuer="https://issuer.test", subject="manager", email="manager@nimbus.dev",
    email_verified=True, roles=frozenset(),
)
api.app.dependency_overrides[get_current_principal] = lambda: principal
workflow_calls = []
async def execute_workflow(**kwargs):
    workflow_calls.append(kwargs)
    return {"errors": []}
api.execute_workflow = execute_workflow
with TestClient(api.app) as client:
    request_id = __REQUEST_ID__
    pending_id = __PENDING_ID__
    before = client.get(f"/pedidos/{request_id}")
    assert before.status_code == 200
    assert before.json()["situacao"] == "aguardando_resposta", before.text
    assert before.json()["pendencia"]["id"] == pending_id
    assert workflow_calls == [], "API startup must not consume a human pendency"
    response = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": True}},
    )
    assert response.status_code == 200, response.text
    assert response.json()["situacao"] == "concluido"
    assert len(workflow_calls) == 1 and workflow_calls[0]["stage"] == "sensiveis"
    replay = client.post(
        f"/pedidos/{request_id}/respostas",
        json={"pendencia_id": pending_id, "resposta": {"aprovado": True}},
    )
    assert replay.status_code == 200
    assert len(workflow_calls) == 1
    print(json.dumps({"status": response.json()["situacao"], "workflow_calls": len(workflow_calls)}))
'''
    answer_pending = answer_pending.replace(
        "__REQUEST_ID__", repr(identifiers["pedido_id"])
    ).replace("__PENDING_ID__", repr(identifiers["pendencia_id"]))
    resumed = subprocess.run(
        [sys.executable, "-c", answer_pending],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(resumed.stdout) == {"status": "concluido", "workflow_calls": 1}
    reopened_store = Store(database)
    final_request = reopened_store.get_request(identifiers["pedido_id"])
    assert final_request["estado"]["aprovacao_sensiveis"] is True
    assert reopened_store.active_pending(identifiers["pedido_id"]) is None
    assert reopened_store.get_pending(
        identifiers["pedido_id"], identifiers["pendencia_id"]
    )["respondida"] is True


def test_recovery_worker_resumes_only_eligible_requests(api_client, monkeypatch):
    _client, store = api_client
    actor = {
        "issuer": "https://issuer.test",
        "subject": "requester-to-recover",
        "email": "requester@nimbus.dev",
        "roles": ["rh"],
    }
    recoverable_id, _ = store.create_request(
        "Pedido recuperável", actor=actor, idempotency_key="recovery-eligible"
    )
    pending_id, _ = store.create_request(
        "Pedido aguardando pessoa", actor=actor, idempotency_key="recovery-pending"
    )
    store.create_pending(
        pending_id,
        "rh",
        "Qual time?",
        {"campo": "time"},
    )
    legacy_id, _ = store.create_request(
        "Pedido legado sem ator", idempotency_key="recovery-legacy"
    )

    assert store.recoverable_requests() == [recoverable_id]
    resumed = []

    async def complete_recovered(pedido_id, principal):
        resumed.append((pedido_id, principal))
        store.update_request(pedido_id, situacao="concluido")

    monkeypatch.setattr(api, "_process", complete_recovered)

    import asyncio

    asyncio.run(api._recover_request(recoverable_id))
    asyncio.run(api._recover_request(pending_id))
    asyncio.run(api._recover_request(legacy_id))

    assert len(resumed) == 1
    resumed_id, recovered_principal = resumed[0]
    assert resumed_id == recoverable_id
    assert recovered_principal.identity == {
        "issuer": actor["issuer"],
        "subject": actor["subject"],
    }
    assert recovered_principal.verified_email == actor["email"]
    assert recovered_principal.roles == frozenset({"rh"})
    assert store.get_request(recoverable_id)["situacao"] == "concluido"
    assert store.get_request(pending_id)["situacao"] == "aguardando_resposta"
    assert store.get_request(legacy_id)["situacao"] == "processando"

    with sqlite3.connect(store.path) as connection:
        recovery_actor = connection.execute(
            """SELECT actor_issuer, actor_subject FROM auditoria
               WHERE pedido_id = ? AND etapa = 'pedido_retomado'""",
            (recoverable_id,),
        ).fetchone()
    assert recovery_actor[0] == "system:recovery"
    assert recovery_actor[1]
    assert [event["etapa"] for event in store.trail(recoverable_id)] == [
        "pedido_recebido",
        "pedido_retomado",
    ]


def test_recovery_worker_runs_across_two_lifespan_cycles(tmp_path, monkeypatch):
    store = Store(tmp_path / "recovery-lifespan.sqlite3")
    store.initialize()
    monkeypatch.setattr(api, "store", store)
    original_sleep = asyncio.sleep

    async def stop_after_poll(delay):
        if delay == 5:
            raise asyncio.CancelledError
        await original_sleep(0)

    monkeypatch.setattr(api.asyncio, "sleep", stop_after_poll)
    actor = {
        "issuer": "https://issuer.test",
        "subject": "lifespan-worker-actor",
        "email": "worker-actor@nimbus.dev",
        "roles": ["rh"],
    }
    resumed = []
    request_ids = []

    async def run_lifespan_cycles():
        for cycle in range(2):
            request_id, created = store.create_request(
                f"Pedido sintético ciclo {cycle}",
                actor=actor,
                idempotency_key=f"lifespan-worker-{cycle}",
            )
            assert created
            request_ids.append(request_id)
            processed = asyncio.Event()

            async def process_recovered(pedido_id, principal):
                resumed.append((pedido_id, principal))
                store.audit(
                    pedido_id,
                    "workflow_concluido",
                    {"stage": "recovery-test", "tipo": "admissao", "texto": "não persistir"},
                )
                store.update_request(pedido_id, situacao="concluido")
                store.audit(pedido_id, "pedido_concluido", {"tipo": "admissao"})
                processed.set()

            monkeypatch.setattr(api, "_process", process_recovered)
            async with api.lifespan(api.app):
                await asyncio.wait_for(processed.wait(), timeout=1)

    asyncio.run(run_lifespan_cycles())

    assert [pedido_id for pedido_id, _ in resumed] == request_ids
    for pedido_id, principal in resumed:
        assert principal.identity == {
            "issuer": actor["issuer"],
            "subject": actor["subject"],
        }
        assert principal.verified_email == actor["email"]
        assert principal.roles == frozenset({"rh"})
        assert store.get_request(pedido_id)["situacao"] == "concluido"
        assert [event["etapa"] for event in store.trail(pedido_id)] == [
            "pedido_recebido",
            "pedido_retomado",
            "workflow_concluido",
            "pedido_concluido",
        ]

    with sqlite3.connect(store.path) as connection:
        events = connection.execute(
            """SELECT pedido_id, etapa, actor_issuer, actor_subject, detalhe_json
               FROM auditoria WHERE pedido_id IN (?, ?) ORDER BY seq""",
            request_ids,
        ).fetchall()
    recovery_events = [row for row in events if row[1] == "pedido_retomado"]
    assert len(recovery_events) == 2
    assert all(row[2] == "system:recovery" and row[3] for row in recovery_events)
    process_events = [row for row in events if row[1] == "workflow_concluido"]
    assert [row[0] for row in process_events] == request_ids
    assert all(
        row[2:4] == (actor["issuer"], actor["subject"])
        and json.loads(row[4]) == {"stage": "recovery-test", "tipo": "admissao"}
        for row in process_events
    )
