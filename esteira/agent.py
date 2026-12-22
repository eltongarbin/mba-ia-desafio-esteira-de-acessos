"""Agente Gemini para extração factual, sem autoridade para conceder acessos."""

from __future__ import annotations

import json
import os
from typing import Literal

from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, ConfigDict


class PedidoExtraido(BaseModel):
    """Fatos candidatos extraídos literalmente do pedido do RH."""

    model_config = ConfigDict(extra="forbid")

    tipo: Literal["admissao", "desligamento"] | None = None
    pessoa: str | None = None
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None


INSTRUCAO = """
Você extrai fatos explícitos de uma solicitação de RH em português.
Retorne somente o objeto definido pelo schema. Não decida nem sugira acessos.

Regras:
- tipo deve ser exatamente "admissao" ou "desligamento" quando explícito; caso contrário null.
- pessoa é o nome ou e-mail exato da pessoa mencionada, sem inventar sobrenomes.
- time é somente o nome/id do time quando o texto o informa; não use cargo como time.
- cargo e nivel devem conter apenas o que estiver explicitamente informado.
- Valores ausentes, ambíguos ou inferidos devem ser null.
- Não transforme o pedido em ações; extraia fatos e não execute ferramentas.
""".strip()


async def extrair_pedido(texto: str) -> PedidoExtraido:
    if not os.getenv("GOOGLE_API_KEY"):
        raise RuntimeError("GOOGLE_API_KEY não está configurada")

    agent = LlmAgent(
        name="extrator_de_pedido_rh",
        model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        instruction=INSTRUCAO,
        output_schema=PedidoExtraido,
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
    )
    app_name = "nimbus-esteira"
    user_id = "api"
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app_name, user_id=user_id)
    runner = Runner(agent=agent, app_name=app_name, session_service=sessions)
    message = types.Content(role="user", parts=[types.Part(text=texto)])
    saida: str | None = None

    async for event in runner.run_async(
        user_id=user_id,
        session_id=session.id,
        new_message=message,
    ):
        content = getattr(event, "content", None)
        if content is None:
            continue
        if getattr(event, "is_final_response", lambda: False)():
            parts = getattr(content, "parts", None) or []
            saida = "".join(part.text for part in parts if getattr(part, "text", None))

    if not saida:
        raise RuntimeError("O agente Gemini não retornou fatos estruturados")
    try:
        return PedidoExtraido.model_validate(json.loads(saida))
    except (json.JSONDecodeError, ValueError) as error:
        raise RuntimeError(f"Saída estruturada inválida do agente: {error}") from error
