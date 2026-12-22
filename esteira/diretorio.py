"""Cliente Streamable HTTP para as ferramentas MCP do diretório Nimbus."""

from __future__ import annotations

import json
import os
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from esteira.persistencia import Store


class ErroDiretorio(RuntimeError):
    """Consulta MCP falhou ou retornou erro de ferramenta."""


class Diretorio:
    def __init__(self, store: Store, pedido_id: str, url: str | None = None) -> None:
        self.store = store
        self.pedido_id = pedido_id
        self.url = url or os.getenv("NIMBUS_MCP_URL", "http://localhost:8765/mcp")
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> "Diretorio":
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()
        try:
            read_stream, write_stream, _ = await self._stack.enter_async_context(
                streamablehttp_client(self.url)
            )
            self._session = await self._stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await self._session.initialize()
            return self
        except Exception:
            await self._stack.aclose()
            self._stack = None
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None
            self._session = None

    @staticmethod
    def _result_value(result: Any) -> Any:
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            return structured
        content = getattr(result, "content", None) or []
        texts = [getattr(block, "text", "") for block in content if getattr(block, "text", None)]
        if len(texts) == 1:
            try:
                return json.loads(texts[0])
            except json.JSONDecodeError:
                return {"texto": texts[0]}
        if texts:
            decoded: list[Any] = []
            for text in texts:
                try:
                    decoded.append(json.loads(text))
                except json.JSONDecodeError:
                    decoded.append(text)
            return decoded
        return {}

    async def chamar(self, ferramenta: str, argumentos: dict[str, Any] | None = None) -> Any:
        if self._session is None:
            raise RuntimeError("Cliente do diretório ainda não foi iniciado")
        argumentos = argumentos or {}
        try:
            result = await self._session.call_tool(ferramenta, arguments=argumentos)
            valor = self._result_value(result)
            if getattr(result, "isError", False):
                raise ErroDiretorio(f"Ferramenta MCP {ferramenta} retornou erro: {valor}")
            self.store.audit(
                self.pedido_id,
                "consulta_diretorio",
                {"ferramenta": ferramenta, "argumentos": argumentos, "resultado": valor},
            )
            return valor
        except Exception as error:
            self.store.audit(
                self.pedido_id,
                "consulta_diretorio_falhou",
                {"ferramenta": ferramenta, "erro_tipo": type(error).__name__},
            )
            if isinstance(error, ErroDiretorio):
                raise
            raise ErroDiretorio(f"Falha ao consultar {ferramenta}: {error}") from error

    async def listar_times(self) -> dict[str, Any]:
        return await self.chamar("listar_times")

    async def consultar_time(self, nome_ou_id: str) -> dict[str, Any]:
        return await self.chamar("consultar_time", {"nome_ou_id": nome_ou_id})

    async def listar_cargos(self) -> dict[str, Any]:
        return await self.chamar("listar_cargos")

    async def consultar_colaborador(self, nome_ou_email: str) -> dict[str, Any]:
        return await self.chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
