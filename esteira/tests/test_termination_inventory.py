import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from esteira import api, sistemas_client, workflow
from esteira.auth import Principal, get_current_principal
from esteira.persistencia import Store
from esteira.politica import Policy
from esteira.sistemas_client import ErroSistema, SistemasClient
from nimbus import estado as modulo_estado
from nimbus.sistemas import app

MARCOS = "marcos.vieira@nimbus.dev"
PRISCILA = "priscila.alencar@nimbus.dev"


@pytest.fixture
def nimbus_client():
    modulo_estado.reset()
    with TestClient(app) as client:
        yield client
    modulo_estado.reset()


def test_inventory_routes_require_email_and_only_return_matching_resources(nimbus_client):
    github_marcos = nimbus_client.get("/github/membros", params={"email": MARCOS})
    github_priscila = nimbus_client.get("/github/membros", params={"email": PRISCILA})
    chat_marcos = nimbus_client.get("/chat/membros", params={"email": MARCOS})
    chat_priscila = nimbus_client.get("/chat/membros", params={"email": PRISCILA})

    assert github_marcos.status_code == github_priscila.status_code == 200
    assert github_marcos.json() == {"email": MARCOS, "times": ["pagamentos"]}
    assert github_priscila.json() == {"email": PRISCILA, "times": ["dados"]}
    assert chat_marcos.json() == {
        "email": MARCOS,
        "canais": ["avisos", "geral", "pagamentos"],
    }
    assert chat_priscila.json() == {
        "email": PRISCILA,
        "canais": ["avisos", "dados", "geral"],
    }

    assert nimbus_client.get("/github/membros").status_code == 422
    assert nimbus_client.get("/chat/membros", params={"email": "not-an-email"}).status_code == 422


def test_systems_client_consumes_email_scoped_inventory():
    class StoreStub:
        def audit(self, *_args, **_kwargs):
            pass

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://nimbus") as http:
            client = SistemasClient(StoreStub(), "pedido-inventory")
            client._client = http
            return (
                await client.list_github_teams(MARCOS),
                await client.list_chat_channels(MARCOS),
                await client.list_cloud_roles(MARCOS),
            )

    modulo_estado.reset()
    try:
        github_teams, chat_channels, cloud_roles = asyncio.run(run())
    finally:
        modulo_estado.reset()

    assert github_teams == ["pagamentos"]
    assert chat_channels == ["avisos", "geral", "pagamentos"]
    assert cloud_roles == [
        "leitura-basica",
        "pagamentos-leitura",
        "deploy-homolog",
        "deploy-producao",
    ]


def test_systems_client_rejects_inventory_for_a_different_email():
    class StoreStub:
        def audit(self, *_args, **_kwargs):
            pass

    async def run():
        def respond(_request):
            return httpx.Response(200, json={"email": PRISCILA, "times": ["dados"]})

        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport, base_url="http://nimbus") as http:
            client = SistemasClient(StoreStub(), "pedido-inventory")
            client._client = http
            await client.list_github_teams(MARCOS)

    with pytest.raises(ErroSistema, match="não confirmou o e-mail alvo"):
        asyncio.run(run())


def test_systems_client_rejects_cloud_inventory_for_a_different_email():
    class StoreStub:
        def audit(self, *_args, **_kwargs):
            pass

    async def run():
        def respond(_request):
            return httpx.Response(
                200,
                json={
                    "atribuicoes": [
                        {"id": "atr-synthetic", "email": PRISCILA, "papel": "dados"}
                    ]
                },
            )

        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport, base_url="http://nimbus") as http:
            client = SistemasClient(StoreStub(), "pedido-inventory")
            client._client = http
            await client.list_cloud_roles(MARCOS)

    with pytest.raises(ErroSistema, match="não confirmou o e-mail alvo"):
        asyncio.run(run())


@pytest.mark.parametrize(
    ("system", "discovered"),
    [
        ("github", ["managed", "extra-team"]),
        ("chat", ["managed", "extra-channel"]),
        ("nuvem", ["managed", "extra-role"]),
    ],
)
def test_revoke_branches_union_discovered_and_policy_resources(
    monkeypatch, system, discovered
):
    target_email = "termination@nimbus.dev"
    revoked = []
    inventory_queries = []

    class StoreStub:
        def __init__(self):
            self.audits = []

        def audit(self, *args):
            self.audits.append(args)

    store = StoreStub()

    class ClientStub:
        def __init__(self, _store, _pedido_id):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def list_github_teams(self, email):
            inventory_queries.append(("github", email))
            return discovered

        async def list_chat_channels(self, email):
            inventory_queries.append(("chat", email))
            return discovered

        async def list_cloud_roles(self, email):
            inventory_queries.append(("nuvem", email))
            return discovered

        async def revoke(self, system_name, resource, email):
            revoked.append((system_name, resource, email))

    monkeypatch.setattr(workflow, "Store", lambda: store)
    monkeypatch.setattr(workflow, "SistemasClient", ClientStub)
    payload = {
        "pedido_id": "pedido-inventory",
        "operation": "revoke",
        "email": target_email,
        "resources": {system: ["policy-only", "managed"]},
    }

    result = asyncio.run(workflow._run_system(system, payload))

    assert inventory_queries == [(system, target_email)]
    assert revoked == [
        (system, "policy-only", target_email),
        (system, "managed", target_email),
        (system, discovered[1], target_email),
    ]
    assert [item["recurso"] for item in result["resultados"]] == [
        "policy-only",
        "managed",
        discovered[1],
    ]
    assert all(item["situacao"] == "concluida" for item in result["resultados"])


def test_inventory_failure_is_reported_while_policy_revocation_is_attempted(monkeypatch):
    target_email = "termination@nimbus.dev"
    revoked = []

    class StoreStub:
        def __init__(self):
            self.audits = []

        def audit(self, *args):
            self.audits.append(args)

    store = StoreStub()

    class ClientStub:
        def __init__(self, _store, _pedido_id):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def list_github_teams(self, _email):
            raise ErroSistema("inventário indisponível")

        async def revoke(self, system_name, resource, email):
            revoked.append((system_name, resource, email))

    monkeypatch.setattr(workflow, "Store", lambda: store)
    monkeypatch.setattr(workflow, "SistemasClient", ClientStub)
    payload = {
        "pedido_id": "pedido-inventory",
        "operation": "revoke",
        "email": target_email,
        "resources": {"github": ["policy-only"]},
    }

    result = asyncio.run(workflow._run_system("github", payload))

    assert revoked == [("github", "policy-only", target_email)]
    assert result["resultados"] == [
        {
            "recurso": "inventario",
            "situacao": "falhou",
            "erro": "inventário indisponível",
        },
        {"recurso": "policy-only", "situacao": "concluida"},
    ]
    assert store.audits[-1][1] == "ramo_workflow_falhou"


def test_cloud_inventory_failure_is_reported_while_policy_revocation_is_attempted(monkeypatch):
    target_email = "termination@nimbus.dev"
    revoked = []

    class StoreStub:
        def audit(self, *args):
            pass

    class ClientStub:
        def __init__(self, _store, _pedido_id):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def list_cloud_roles(self, _email):
            raise ErroSistema("inventário de nuvem indisponível")

        async def revoke(self, system_name, resource, email):
            revoked.append((system_name, resource, email))

    monkeypatch.setattr(workflow, "Store", StoreStub)
    monkeypatch.setattr(workflow, "SistemasClient", ClientStub)
    payload = {
        "pedido_id": "pedido-cloud-inventory",
        "operation": "revoke",
        "email": target_email,
        "resources": {"nuvem": ["policy-role"]},
    }

    result = asyncio.run(workflow._run_system("nuvem", payload))

    assert revoked == [("nuvem", "policy-role", target_email)]
    assert result["resultados"] == [
        {
            "recurso": "inventario",
            "situacao": "falhou",
            "erro": "inventário de nuvem indisponível",
        },
        {"recurso": "policy-role", "situacao": "concluida"},
    ]


def test_join_persists_inventory_failure_as_workflow_failure(monkeypatch):
    class StoreStub:
        def __init__(self):
            self.request = {"estado": {}}
            self.audits = []

        def get_request(self, _pedido_id):
            return self.request

        def update_request(self, _pedido_id, *, estado):
            self.request["estado"] = estado

        def audit(self, *args):
            self.audits.append(args)

    store = StoreStub()
    monkeypatch.setattr(workflow, "Store", lambda: store)
    context = {"pedido_id": "pedido-inventory", "operation": "revoke", "stage": "all"}
    branches = [
        {
            "workflow_system": system,
            "workflow_context": context,
            "operation": "revoke",
            "resultados": (
                [
                    {
                        "recurso": "inventario",
                        "situacao": "falhou",
                        "erro": "inventário indisponível",
                    }
                ]
                if system == "github"
                else []
            ),
        }
        for system in workflow.SYSTEMS
    ]

    result = workflow._finish(branches)

    assert result["errors"] == [
        {
            "sistema": "github",
            "recurso": "inventario",
            "situacao": "falhou",
            "erro": "inventário indisponível",
        }
    ]
    assert store.request["estado"]["workflow_runs"][-1]["errors"] == result["errors"]
    assert store.audits[-1][1] == "workflow_falhou"


@pytest.fixture
def persisted_systems_store(tmp_path):
    store = Store(tmp_path / "systems.sqlite3")
    store.initialize()
    pedido_id, created = store.create_request(
        "pedido sintético para teste do cliente de sistemas",
        actor={
            "issuer": "https://issuer.test",
            "subject": "systems-test-actor",
            "email": "actor-test@nimbus.dev",
            "roles": ["rh"],
        },
    )
    assert created
    modulo_estado.reset()
    yield store, pedido_id
    modulo_estado.reset()


async def _run_systems_client(store, pedido_id, action, transport=None):
    transport = transport or httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://nimbus") as http:
        client = SistemasClient(store, pedido_id)
        client._client = http
        return await action(client)


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner):
        self.inner = inner
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


@pytest.fixture
def fast_systems_client(monkeypatch):
    async def no_backoff(_self, _attempt):
        return None

    monkeypatch.setattr(SistemasClient, "_backoff", no_backoff)
    monkeypatch.setattr(modulo_estado, "ESPERA_ESCRITA_MS", 0)


def test_grant_reconciles_ambiguous_cloud_write_without_duplicate(
    persisted_systems_store, fast_systems_client
):
    store, pedido_id = persisted_systems_store
    target = "grant-cloud@nimbus.dev"
    modulo_estado.estado.configurar_falha("nuvem", "grava_e_falha", 1, None)

    asyncio.run(
        _run_systems_client(
            store,
            pedido_id,
            lambda client: client.grant("nuvem", "synthetic-role", target),
        )
    )

    atribuicoes = [
        item
        for item in modulo_estado.estado.papeis_nuvem
        if item["email"] == target and item["papel"] == "synthetic-role"
    ]
    operacao = store.operation(pedido_id, "grant:nuvem:synthetic-role")
    pedido = store.get_request(pedido_id)
    chamadas = [
        item
        for item in modulo_estado.estado.registro
        if item["sistema"] == "nuvem" and item["operacao"] == "atribuir_papel"
    ]

    assert len(atribuicoes) == 1
    assert len(chamadas) == 1
    assert chamadas[0]["status"] == 504
    assert chamadas[0]["efeito"] == "criado"
    assert operacao["situacao"] == "concluida"
    assert operacao["tentativas"] == 2
    assert operacao["detalhes"]["confirmado_por"] == "consulta"
    assert pedido["acessos"]["criados"] == ["nuvem:synthetic-role"]

    eventos = store.trail(pedido_id)
    etapas = [evento["etapa"] for evento in eventos]
    assert etapas.index("intencao_operacao") < etapas.index("resultado_operacao")
    assert etapas[-1] == "operacao_concluida"
    assert all(target not in str(evento["detalhe"]) for evento in eventos)


def test_grant_retries_chat_with_same_idempotency_key(
    persisted_systems_store, fast_systems_client
):
    store, pedido_id = persisted_systems_store
    target = "grant-chat@nimbus.dev"
    modulo_estado.estado.configurar_falha("chat", "indisponivel", 1, None)
    transport = RecordingTransport(httpx.ASGITransport(app=app))

    asyncio.run(
        _run_systems_client(
            store,
            pedido_id,
            lambda client: client.grant("chat", "synthetic-channel", target),
            transport,
        )
    )

    write_requests = [
        request
        for request in transport.requests
        if request.method == "POST" and request.url.path == "/chat/canais/synthetic-channel/membros"
    ]
    keys = [request.headers.get("Idempotency-Key") for request in write_requests]
    registros = [
        row
        for row in modulo_estado.estado.canais_chat.get("synthetic-channel", [])
        if row["email"] == target
    ]
    operacao = store.operation(pedido_id, "grant:chat:synthetic-channel")

    assert len(keys) == 2
    assert keys[0] and keys[0] == keys[1]
    assert len(registros) == 1
    assert operacao["situacao"] == "concluida"
    assert operacao["tentativas"] == 2
    assert store.get_request(pedido_id)["acessos"]["criados"] == [
        "chat:synthetic-channel"
    ]


def test_grant_persists_terminal_failure_and_safe_audit(
    persisted_systems_store, fast_systems_client, monkeypatch
):
    store, pedido_id = persisted_systems_store
    target = "grant-failure@nimbus.dev"
    monkeypatch.setattr(sistemas_client, "MAX_TENTATIVAS", 2)
    modulo_estado.estado.configurar_falha("github", "indisponivel", 2, None)

    with pytest.raises(ErroSistema, match="Esgotadas as tentativas"):
        asyncio.run(
            _run_systems_client(
                store,
                pedido_id,
                lambda client: client.grant("github", "synthetic-team", target),
            )
        )

    operacao = store.operation(pedido_id, "grant:github:synthetic-team")
    assert operacao["situacao"] == "falhou"
    assert operacao["tentativas"] == 2
    assert len(
        [
            item
            for item in modulo_estado.estado.registro
            if item["sistema"] == "github" and item["operacao"] == "adicionar_membro"
        ]
    ) == 2

    eventos = store.trail(pedido_id)
    etapas = [evento["etapa"] for evento in eventos]
    assert etapas.count("intencao_operacao") == 2
    assert etapas[-1] == "operacao_falhou"
    assert all(target not in str(evento["detalhe"]) for evento in eventos)
    assert all(
        not ({"texto", "body", "corpo", "resposta", "erro"} & evento["detalhe"].keys())
        for evento in eventos
    )


def test_revoke_reconciles_duplicate_cloud_assignments_by_exact_id(
    persisted_systems_store, fast_systems_client
):
    store, pedido_id = persisted_systems_store
    target = "revoke-cloud@nimbus.dev"
    other = "another-person@nimbus.dev"
    first = modulo_estado.estado.nova_atribuicao_nuvem(target, "synthetic-role")
    second = modulo_estado.estado.nova_atribuicao_nuvem(target, "synthetic-role")
    unrelated_role = modulo_estado.estado.nova_atribuicao_nuvem(target, "other-role")
    unrelated_person = modulo_estado.estado.nova_atribuicao_nuvem(other, "synthetic-role")
    modulo_estado.estado.configurar_falha("nuvem", "grava_e_falha", 1, None)

    asyncio.run(
        _run_systems_client(
            store,
            pedido_id,
            lambda client: client.revoke("nuvem", "synthetic-role", target),
        )
    )

    remaining = modulo_estado.estado.papeis_nuvem
    removed_calls = [
        item
        for item in modulo_estado.estado.registro
        if item["sistema"] == "nuvem" and item["operacao"] == "remover_atribuicao"
    ]
    operacao = store.operation(pedido_id, "revoke:nuvem:synthetic-role")

    assert {first["id"], second["id"]}.isdisjoint({item["id"] for item in remaining})
    assert unrelated_role in remaining
    assert unrelated_person in remaining
    assert {item["alvo"] for item in removed_calls} == {first["id"], second["id"]}
    assert len(removed_calls) == 2
    assert sum(item["status"] == 504 for item in removed_calls) == 1
    assert operacao["situacao"] == "concluida"
    assert operacao["tentativas"] == 2
    assert store.get_request(pedido_id)["acessos"]["revogados"] == [
        "nuvem:synthetic-role"
    ]


def test_revoke_absent_resource_completes_without_write(
    persisted_systems_store, fast_systems_client
):
    store, pedido_id = persisted_systems_store

    asyncio.run(
        _run_systems_client(
            store,
            pedido_id,
            lambda client: client.revoke(
                "github", "never-assigned-team", "absent-person@nimbus.dev"
            ),
        )
    )

    operacao = store.operation(pedido_id, "revoke:github:never-assigned-team")
    assert operacao["situacao"] == "concluida"
    assert operacao["tentativas"] == 1
    assert operacao["detalhes"]["resultado"] == "ja_ausente"
    assert not [
        item
        for item in modulo_estado.estado.registro
        if item["sistema"] == "github" and item["operacao"] == "remover_membro"
    ]


def test_api_termination_uses_authoritative_identity_and_cleans_local_systems(
    tmp_path, monkeypatch, nimbus_client
):
    store = Store(tmp_path / "termination.sqlite3")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(workflow, "Store", lambda: store)
    monkeypatch.setenv("OIDC_ISSUER", "https://issuer.test")
    monkeypatch.setenv("OIDC_AUDIENCE", "esteira-test")
    monkeypatch.setenv("OIDC_JWKS_URL", "https://issuer.test/.well-known/jwks.json")

    rh = Principal(
        issuer="https://issuer.test",
        subject="termination-rh-test",
        email="rh@nimbus.dev",
        email_verified=True,
        roles=frozenset({"rh"}),
    )
    monkeypatch.setitem(api.app.dependency_overrides, get_current_principal, lambda: rh)

    extracted_facts = {
        "tipo": "desligamento",
        "pessoa": "Nome inventado pelo extrator",
        "email": PRISCILA,
        "time": "dados",
        "cargo": "cargo-inventado",
        "nivel": "senior",
    }

    class ExtractedRequest:
        def model_dump(self):
            return dict(extracted_facts)

    async def extract_synthetic_request(_text):
        return ExtractedRequest()

    monkeypatch.setattr(api, "extrair_pedido", extract_synthetic_request)

    directory_profile = {
        "nome": "Marcos Vieira",
        "email": MARCOS,
        "time": "pagamentos",
        "cargo": "engenheiro-de-software",
        "nivel": "pleno",
    }
    directory_queries = []

    class DirectoryStub:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def consultar_colaborador(self, name):
            directory_queries.append(("colaborador", name))
            return {"encontrado": True, "colaborador": dict(directory_profile)}

        async def consultar_time(self, name):
            directory_queries.append(("time", name))
            return {
                "encontrado": True,
                "time": {"id": "pagamentos", "nome": "Pagamentos"},
            }

        async def listar_cargos(self):
            directory_queries.append(("cargos", None))
            return {
                "cargos": [{"slug": "engenheiro-de-software"}],
                "niveis": ["junior", "pleno", "senior"],
            }

    monkeypatch.setattr(api, "Diretorio", DirectoryStub)

    policy = Policy()
    expected_resources = policy.all_resources(policy.partition("pagamentos", "pleno"))
    cloud_role = expected_resources["nuvem"][0]
    state = modulo_estado.estado
    state.times_github.setdefault("legacy-extra-team", set()).add(MARCOS)
    state.novo_registro_chat("legacy-extra-channel", MARCOS)
    state.nova_atribuicao_nuvem(MARCOS, cloud_role)
    state.nova_atribuicao_nuvem(MARCOS, cloud_role)
    target_before = state.consolidado(MARCOS)
    other_before = state.consolidado(PRISCILA)

    transports = []

    class LocalSystemsClient(SistemasClient):
        async def __aenter__(self):
            transport = RecordingTransport(httpx.ASGITransport(app=app))
            transports.append(transport)
            self._client = httpx.AsyncClient(
                transport=transport,
                base_url="http://nimbus",
            )
            return self

        async def __aexit__(self, *_args):
            if self._client is not None:
                await self._client.aclose()

    async def no_backoff(_self, _attempt):
        return None

    monkeypatch.setattr(workflow, "SistemasClient", LocalSystemsClient)
    monkeypatch.setattr(SistemasClient, "_backoff", no_backoff)
    monkeypatch.setattr(modulo_estado, "ESPERA_ESCRITA_MS", 0)

    with TestClient(api.app) as client:
        response = client.post(
            "/pedidos",
            headers={"Idempotency-Key": "termination-authoritative-valid"},
            json={"texto": "Desligar a pessoa do teste integrado."},
        )
        assert response.status_code == 201
        result = response.json()
        pedido_id = result["pedido_id"]
        assert result["situacao"] == "concluido"
        assert result["pedido"] == {
            "tipo": "desligamento",
            "pessoa": "Marcos Vieira",
            "time": "pagamentos",
            "cargo": "engenheiro-de-software",
            "nivel": "pleno",
        }

        persisted = store.get_request(pedido_id)
        assert persisted["actor"]["issuer"] == rh.issuer
        assert persisted["actor"]["subject"] == rh.subject
        assert persisted["actor"]["email"] == rh.verified_email
        assert persisted["estado"]["email"] == MARCOS
        assert persisted["estado"]["team_id"] == "pagamentos"
        assert persisted["estado"]["level"] == "pleno"
        assert directory_queries[:2] == [
            ("colaborador", "Nome inventado pelo extrator"),
            ("time", "pagamentos"),
        ]

        assert state.consolidado(MARCOS) == {
            "email": False,
            "times_github": [],
            "canais": [],
            "papeis_nuvem": [],
        }, {
            "expected_resources": expected_resources,
            "remaining_assignments": [
                item for item in state.papeis_nuvem if item["email"] == MARCOS
            ],
            "cloud_calls": [
                item for item in state.registro if item["sistema"] == "nuvem"
            ],
        }
        assert state.consolidado(PRISCILA) == other_before
        assert target_before["email"] is True
        assert "legacy-extra-team" in target_before["times_github"]
        assert any(
            item["canal"] == "legacy-extra-channel" for item in target_before["canais"]
        )

        inventory_requests = [
            request
            for transport in transports
            for request in transport.requests
            if request.method == "GET"
            and request.url.path
            in {"/github/membros", "/chat/membros", "/nuvem/papeis"}
        ]
        assert {request.url.path for request in inventory_requests} == {
            "/github/membros",
            "/chat/membros",
            "/nuvem/papeis",
        }
        assert all(request.url.params.get("email") == MARCOS for request in inventory_requests)
        assert all(request.url.host == "nimbus" for transport in transports for request in transport.requests)

        audit_response = client.get(f"/pedidos/{pedido_id}/trilha")
        assert audit_response.status_code == 200

        with store._connect() as db:
            audit_rows = db.execute(
                """SELECT etapa, actor_issuer, actor_subject, actor_email, detalhe_json
                   FROM auditoria WHERE pedido_id = ? ORDER BY seq""",
                (pedido_id,),
            ).fetchall()
        stages = [row["etapa"] for row in audit_rows]
        for expected_stage in (
            "pedido_recebido",
            "pedido_estruturado",
            "fatos_validados",
            "intencao_operacao",
            "resultado_operacao",
            "operacao_concluida",
            "chamada_sistema",
            "workflow_concluido",
            "pedido_concluido",
        ):
            assert expected_stage in stages
        assert stages.index("pedido_recebido") < stages.index("pedido_estruturado")
        assert stages.index("pedido_estruturado") < stages.index("fatos_validados")
        assert stages.index("fatos_validados") < stages.index("intencao_operacao")
        assert stages.index("intencao_operacao") < stages.index("resultado_operacao")
        assert stages.index("resultado_operacao") < stages.index("operacao_concluida")
        assert stages.index("operacao_concluida") < stages.index("workflow_concluido")
        assert stages.index("workflow_concluido") < stages.index("pedido_concluido")
        assert all(
            row["actor_issuer"] == rh.issuer
            and row["actor_subject"] == rh.subject
            and row["actor_email"] == rh.verified_email
            for row in audit_rows
        )
        audit_details = [row["detalhe_json"] for row in audit_rows]
        assert all("Nome inventado pelo extrator" not in detail for detail in audit_details)
        assert all(PRISCILA not in detail for detail in audit_details)
        assert all(
            not ({"texto", "body", "corpo", "resposta", "email"} & set(__import__("json").loads(detail)))
            for detail in audit_details
        )

        # Recreate synthetic access, then prove incomplete directory data fails closed.
        state.contas_email.add(MARCOS)
        state.times_github.setdefault("pagamentos", set()).add(MARCOS)
        state.novo_registro_chat("pagamentos", MARCOS)
        state.nova_atribuicao_nuvem(MARCOS, cloud_role)
        target_before_invalid = state.consolidado(MARCOS)
        writes_before_invalid = len(state.registro)
        directory_profile.pop("nivel")

        invalid_response = client.post(
            "/pedidos",
            headers={"Idempotency-Key": "termination-authoritative-incomplete"},
            json={"texto": "Desligar a pessoa sem dados completos no diretório."},
        )
        assert invalid_response.status_code == 201
        invalid = invalid_response.json()
        assert invalid["situacao"] == "falhou"
        assert store.get_request(invalid["pedido_id"])["erro"] == "RuntimeError"
        assert state.consolidado(MARCOS) == target_before_invalid
        assert len(state.registro) == writes_before_invalid
