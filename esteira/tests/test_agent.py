import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from esteira import agent


def _event(text: str, *, final: bool = True):
    return SimpleNamespace(
        content=SimpleNamespace(parts=[SimpleNamespace(text=text)]),
        is_final_response=lambda: final,
    )


def _install_adk_fakes(monkeypatch, events):
    captured = {}

    class FakeLlmAgent:
        def __init__(self, **kwargs):
            captured["agent_config"] = kwargs

    class FakeSessionService:
        async def create_session(self, *, app_name, user_id):
            captured["session"] = {"app_name": app_name, "user_id": user_id}
            return SimpleNamespace(id="synthetic-session")

    class FakeRunner:
        def __init__(self, **kwargs):
            captured["runner_config"] = kwargs

        async def run_async(self, **kwargs):
            captured["run"] = kwargs
            for event in events:
                yield event

    monkeypatch.setattr(agent, "LlmAgent", FakeLlmAgent)
    monkeypatch.setattr(agent, "InMemorySessionService", FakeSessionService)
    monkeypatch.setattr(agent, "Runner", FakeRunner)
    monkeypatch.setenv("GOOGLE_API_KEY", "synthetic-test-key")

    return captured


def test_pedido_extraido_accepts_facts_and_rejects_access_decisions():
    facts = {
        "tipo": "admissao",
        "pessoa": "ana@example.test",
        "time": "pagamentos",
        "cargo": "engenheira-de-software",
        "nivel": "pleno",
    }

    extracted = agent.PedidoExtraido.model_validate(facts)
    assert extracted.model_dump() == facts
    assert set(agent.PedidoExtraido.model_fields) == set(facts)
    assert agent.PedidoExtraido.model_validate({}).model_dump() == {
        "tipo": None,
        "pessoa": None,
        "time": None,
        "cargo": None,
        "nivel": None,
    }

    with pytest.raises(ValidationError):
        agent.PedidoExtraido.model_validate({**facts, "permissoes": ["admin"]})


def test_extrair_pedido_uses_restricted_agent_and_parses_final_response(monkeypatch):
    facts = {
        "tipo": "admissao",
        "pessoa": "ana@example.test",
        "time": "pagamentos",
        "cargo": "engenheira-de-software",
        "nivel": "pleno",
    }
    captured = _install_adk_fakes(monkeypatch, [_event(json.dumps(facts))])
    request_text = "Admitir Ana no time de pagamentos como engenheira pleno."

    extracted = asyncio.run(agent.extrair_pedido(request_text))

    assert extracted.model_dump() == facts
    config = captured["agent_config"]
    assert config["output_schema"] is agent.PedidoExtraido
    assert config["disallow_transfer_to_parent"] is True
    assert config["disallow_transfer_to_peers"] is True
    assert not config.get("tools")
    assert "não decida nem sugira acessos" in config["instruction"].casefold()
    assert captured["run"]["new_message"].parts[0].text == request_text
    assert captured["runner_config"]["agent"] is not None


def test_extrair_pedido_rejects_missing_structured_response(monkeypatch):
    _install_adk_fakes(monkeypatch, [_event("texto intermediário", final=False)])

    with pytest.raises(RuntimeError, match="não retornou fatos estruturados"):
        asyncio.run(agent.extrair_pedido("Pedido sem resposta final."))


@pytest.mark.parametrize(
    "output",
    [
        "{json inválido",
        json.dumps(
            {
                "tipo": "admissao",
                "pessoa": "ana@example.test",
                "time": "pagamentos",
                "cargo": "engenheira-de-software",
                "nivel": "pleno",
                "permissoes": ["admin"],
            }
        ),
    ],
    ids=["malformed-json", "permission-field-outside-schema"],
)
def test_extrair_pedido_rejects_invalid_structured_output(monkeypatch, output):
    _install_adk_fakes(monkeypatch, [_event(output)])

    with pytest.raises(RuntimeError, match="Saída estruturada inválida"):
        asyncio.run(agent.extrair_pedido("Pedido de admissão."))
