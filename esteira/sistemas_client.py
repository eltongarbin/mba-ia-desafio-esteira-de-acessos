"""Cliente HTTP resiliente para os quatro simuladores Nimbus."""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any
from urllib.parse import quote

import httpx

from esteira.persistencia import Store

MAX_TENTATIVAS = 6


class ErroSistema(RuntimeError):
    """Uma operação no simulador falhou sem confirmação de estado desejado."""


class SistemasClient:
    def __init__(self, store: Store, pedido_id: str, base_url: str | None = None) -> None:
        self.store = store
        self.pedido_id = pedido_id
        self.base_url = (base_url or os.getenv("NIMBUS_SISTEMAS_URL", "http://localhost:8100")).rstrip("/")
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "SistemasClient":
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(20.0, connect=4.0),
            follow_redirects=False,
        )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(
        self,
        sistema: str,
        metodo: str,
        caminho: str,
        *,
        operacao: str,
        params: dict[str, str] | None = None,
        corpo: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        if self._client is None:
            raise RuntimeError("Cliente dos sistemas ainda não foi iniciado")
        chamada = {
            "sistema": sistema,
            "metodo": metodo,
            "caminho": caminho,
            "params": params or {},
            "corpo": corpo,
            "operacao": operacao,
        }
        try:
            response = await self._client.request(
                metodo,
                caminho,
                params=params,
                json=corpo,
                headers=headers,
            )
            try:
                resultado = response.json()
            except ValueError:
                resultado = response.text or None
            self.store.audit(
                self.pedido_id,
                "chamada_sistema",
                {**chamada, "status_http": response.status_code, "resultado": resultado},
            )
            return response.status_code, resultado
        except httpx.HTTPError as error:
            self.store.audit(
                self.pedido_id,
                "chamada_sistema_falhou",
                {**chamada, "erro": str(error), "resultado": "desconhecido"},
            )
            raise

    @staticmethod
    def _quoted(value: str) -> str:
        return quote(value, safe="")

    def _chat_idempotency_key(self, recurso: str, email: str) -> str:
        material = f"{self.pedido_id}|chat|{recurso}|{email}".encode("utf-8")
        digest = hashlib.sha256(material).hexdigest()[:24]
        return f"nimbus-{self.pedido_id}-{digest}"

    async def _exists(self, sistema: str, recurso: str, email: str) -> bool:
        if sistema == "email":
            status, body = await self._request(
                sistema, "GET", "/email/contas", operacao="reconciliar_contas"
            )
            self._ensure_read(status, body, sistema)
            return email in (body or {}).get("contas", [])
        if sistema == "github":
            time = self._quoted(recurso)
            status, body = await self._request(
                sistema,
                "GET",
                f"/github/times/{time}/membros",
                operacao="reconciliar_membros",
            )
            self._ensure_read(status, body, sistema)
            return email in (body or {}).get("membros", [])
        if sistema == "chat":
            canal = self._quoted(recurso)
            status, body = await self._request(
                sistema,
                "GET",
                f"/chat/canais/{canal}/membros",
                operacao="reconciliar_membros",
            )
            self._ensure_read(status, body, sistema)
            return any(
                row.get("email") == email
                for row in (body or {}).get("registros", [])
                if isinstance(row, dict)
            )
        if sistema == "nuvem":
            status, body = await self._request(
                sistema,
                "GET",
                "/nuvem/papeis",
                params={"email": email},
                operacao="reconciliar_atribuicoes",
            )
            self._ensure_read(status, body, sistema)
            return any(
                row.get("papel") == recurso
                for row in (body or {}).get("atribuicoes", [])
                if isinstance(row, dict)
            )
        raise ValueError(f"Sistema desconhecido: {sistema}")

    @staticmethod
    def _ensure_read(status: int, body: Any, sistema: str) -> None:
        if not 200 <= status < 300:
            raise ErroSistema(f"Leitura de reconciliação em {sistema} retornou HTTP {status}: {body}")

    @classmethod
    def _parse_email_inventory(
        cls, status: int, body: Any, sistema: str, email: str, resource_key: str
    ) -> list[str]:
        cls._ensure_read(status, body, sistema)
        if not isinstance(body, dict) or body.get("email") != email:
            raise ErroSistema(
                f"Inventário de {sistema} não confirmou o e-mail alvo solicitado"
            )
        resources = body.get(resource_key)
        if not isinstance(resources, list) or any(
            not isinstance(resource, str) or not resource for resource in resources
        ):
            raise ErroSistema(f"Inventário de {sistema} retornou recursos inválidos")
        return list(dict.fromkeys(resources))

    async def list_github_teams(self, email: str) -> list[str]:
        if not email:
            raise ValueError("E-mail alvo é obrigatório para enumerar times do GitHub")
        status, body = await self._request(
            "github",
            "GET",
            "/github/membros",
            params={"email": email},
            operacao="enumerar_times_por_email",
        )
        return self._parse_email_inventory(status, body, "github", email, "times")

    async def list_chat_channels(self, email: str) -> list[str]:
        if not email:
            raise ValueError("E-mail alvo é obrigatório para enumerar canais do Chat")
        status, body = await self._request(
            "chat",
            "GET",
            "/chat/membros",
            params={"email": email},
            operacao="enumerar_canais_por_email",
        )
        return self._parse_email_inventory(status, body, "chat", email, "canais")

    async def list_cloud_roles(self, email: str) -> list[str]:
        if not email:
            raise ValueError("E-mail alvo é obrigatório para enumerar papéis da nuvem")
        status, body = await self._request(
            "nuvem",
            "GET",
            "/nuvem/papeis",
            params={"email": email},
            operacao="enumerar_papeis_por_email",
        )
        self._ensure_read(status, body, "nuvem")
        assignments = body.get("atribuicoes") if isinstance(body, dict) else None
        if not isinstance(assignments, list):
            raise ErroSistema("Inventário de nuvem retornou atribuições inválidas")

        roles = []
        for assignment in assignments:
            if not isinstance(assignment, dict) or assignment.get("email") != email:
                raise ErroSistema("Inventário de nuvem não confirmou o e-mail alvo solicitado")
            role = assignment.get("papel")
            assignment_id = assignment.get("id_atribuicao", assignment.get("id"))
            if (
                not isinstance(role, str)
                or not role
                or not isinstance(assignment_id, str)
                or not assignment_id
            ):
                raise ErroSistema("Inventário de nuvem retornou atribuição inválida")
            roles.append(role)
        return list(dict.fromkeys(roles))

    def _operation_key(self, action: str, system: str, resource: str) -> str:
        return f"{action}:{system}:{resource}"

    async def grant(self, sistema: str, recurso: str, email: str) -> None:
        chave = self._operation_key("grant", sistema, recurso)
        atual = self.store.operation(self.pedido_id, chave)
        if atual and atual["situacao"] == "concluida":
            return

        try:
            for tentativa in range(1, MAX_TENTATIVAS + 1):
                self.store.start_operation(self.pedido_id, chave, tentativa)
                atual = self.store.operation(self.pedido_id, chave) or {}
                detalhes_anteriores = atual.get("detalhes", {})
                if await self._exists(sistema, recurso, email):
                    criado_por_esta_operacao = bool(detalhes_anteriores.get("write_started"))
                    self.store.complete_operation(
                        self.pedido_id,
                        chave,
                        detalhes={
                            "confirmado_por": "consulta",
                            "resultado": "criado" if criado_por_esta_operacao else "ja_existia",
                            "tentativa": tentativa,
                        },
                        acesso_tipo="criados" if criado_por_esta_operacao else None,
                        acesso=self._access_label(sistema, recurso, email)
                        if criado_por_esta_operacao
                        else None,
                    )
                    return

                # A intenção durável é gravada antes da chamada; após queda/timeout,
                # a próxima execução consulta o estado antes de tentar escrever.
                self.store.operation_note(
                    self.pedido_id,
                    chave,
                    {
                        "write_started": True,
                        "write_ambiguous": False,
                        "tentativa_escrita": tentativa,
                    },
                )
                try:
                    status, body = await self._write_grant(sistema, recurso, email)
                except httpx.HTTPError as error:
                    self.store.operation_note(
                        self.pedido_id,
                        chave,
                        {
                            "write_ambiguous": True,
                            "write_was_ambiguous": True,
                            "status": "resposta_ambigua",
                            "erro": str(error),
                        },
                    )
                    await self._backoff(tentativa)
                    continue

                if 200 <= status < 300:
                    self.store.complete_operation(
                        self.pedido_id,
                        chave,
                        detalhes={
                            "confirmado_por": "resposta_http",
                            "resultado": "criado",
                            "tentativa": tentativa,
                            "status_http": status,
                        },
                        acesso_tipo="criados",
                        acesso=self._access_label(sistema, recurso, email),
                    )
                    return

                if status == 409 and sistema == "email":
                    if await self._exists(sistema, recurso, email):
                        criado_por_esta_operacao = bool(
                            (self.store.operation(self.pedido_id, chave) or {})
                            .get("detalhes", {})
                            .get("write_was_ambiguous")
                        )
                        self.store.complete_operation(
                            self.pedido_id,
                            chave,
                            detalhes={
                                "confirmado_por": "consulta_apos_409",
                                "resultado": "criado" if criado_por_esta_operacao else "ja_existia",
                                "tentativa": tentativa,
                            },
                            acesso_tipo="criados" if criado_por_esta_operacao else None,
                            acesso=self._access_label(sistema, recurso, email)
                            if criado_por_esta_operacao
                            else None,
                        )
                        return
                    raise ErroSistema("E-mail retornou 409, mas a conta não aparece no estado atual")

                if status == 503:
                    self.store.operation_note(
                        self.pedido_id,
                        chave,
                        {"status": "503_sem_efeito", "status_http": status, "resposta": body},
                    )
                    await self._backoff(tentativa)
                    continue

                if status == 504 or status >= 500:
                    self.store.operation_note(
                        self.pedido_id,
                        chave,
                        {
                            "write_ambiguous": True,
                            "write_was_ambiguous": True,
                            "status": "resposta_ambigua",
                            "status_http": status,
                            "resposta": body,
                        },
                    )
                    await self._backoff(tentativa)
                    continue

                raise ErroSistema(f"Concessão {chave} retornou HTTP {status}: {body}")

            # A última escrita também pode ter surtido efeito apesar da resposta perdida.
            if await self._exists(sistema, recurso, email):
                self.store.complete_operation(
                    self.pedido_id,
                    chave,
                    detalhes={
                        "confirmado_por": "reconciliacao_final",
                        "resultado": "criado",
                        "tentativas": MAX_TENTATIVAS,
                    },
                    acesso_tipo="criados",
                    acesso=self._access_label(sistema, recurso, email),
                )
                return
            raise ErroSistema(f"Esgotadas as tentativas para {chave}")
        except Exception as error:
            atual = self.store.operation(self.pedido_id, chave)
            if not atual or atual["situacao"] != "concluida":
                self.store.fail_operation(
                    self.pedido_id,
                    chave,
                    {
                        "motivo": "estado_desejado_nao_confirmado",
                        "erro": str(error),
                    },
                )
            if isinstance(error, ErroSistema):
                raise
            raise ErroSistema(f"Falha na concessão {chave}: {error}") from error

    async def _write_grant(self, sistema: str, recurso: str, email: str) -> tuple[int, Any]:
        if sistema == "email":
            return await self._request(
                sistema,
                "POST",
                "/email/contas",
                operacao="criar_conta",
                corpo={"email": email},
            )
        if sistema == "github":
            return await self._request(
                sistema,
                "PUT",
                f"/github/times/{self._quoted(recurso)}/membros/{self._quoted(email)}",
                operacao="adicionar_membro",
            )
        if sistema == "chat":
            return await self._request(
                sistema,
                "POST",
                f"/chat/canais/{self._quoted(recurso)}/membros",
                operacao="adicionar_membro",
                corpo={"email": email},
                headers={"Idempotency-Key": self._chat_idempotency_key(recurso, email)},
            )
        if sistema == "nuvem":
            return await self._request(
                sistema,
                "POST",
                "/nuvem/papeis",
                operacao="atribuir_papel",
                corpo={"email": email, "papel": recurso},
            )
        raise ValueError(f"Sistema desconhecido: {sistema}")

    async def revoke(self, sistema: str, recurso: str, email: str) -> None:
        chave = self._operation_key("revoke", sistema, recurso)
        atual = self.store.operation(self.pedido_id, chave)
        if atual and atual["situacao"] == "concluida":
            return

        def concluir(resultado: str, tentativa: int) -> None:
            atual_op = self.store.operation(self.pedido_id, chave) or {}
            detalhes_op = atual_op.get("detalhes", {})
            removido = resultado == "removido"
            self.store.complete_operation(
                self.pedido_id,
                chave,
                detalhes={
                    "confirmado_por": "consulta",
                    "tentativa": tentativa,
                    "resultado": resultado,
                },
                acesso_tipo="revogados" if removido else None,
                acesso=self._access_label(sistema, recurso, email) if removido else None,
            )

        try:
            for tentativa in range(1, MAX_TENTATIVAS + 1):
                self.store.start_operation(self.pedido_id, chave, tentativa)
                existentes = await self._matching(sistema, recurso, email)
                if not existentes:
                    detalhes_op = (self.store.operation(self.pedido_id, chave) or {}).get(
                        "detalhes", {}
                    )
                    foi_removido = bool(
                        detalhes_op.get("presence_observed")
                        and detalhes_op.get("delete_attempted")
                    )
                    concluir("removido" if foi_removido else "ja_ausente", tentativa)
                    return

                self.store.operation_note(
                    self.pedido_id,
                    chave,
                    {"presence_observed": True, "quantidade_observada": len(existentes)},
                )
                tentar_novamente = False
                for item in existentes:
                    self.store.operation_note(
                        self.pedido_id,
                        chave,
                        {
                            "delete_attempted": True,
                            "delete_target_id": item.get("id_atribuicao", item.get("id")),
                        },
                    )
                    try:
                        status, body = await self._delete_one(sistema, recurso, email, item)
                    except httpx.HTTPError as error:
                        self.store.operation_note(
                            self.pedido_id,
                            chave,
                            {
                                "delete_ambiguous": True,
                                "status": "resposta_ambigua",
                                "erro": str(error),
                            },
                        )
                        tentar_novamente = True
                        break

                    if status in (200, 202, 204):
                        self.store.operation_note(
                            self.pedido_id,
                            chave,
                            {"delete_confirmed": True, "status_http": status},
                        )
                        continue
                    if status == 404:
                        continue
                    if status == 503:
                        self.store.operation_note(
                            self.pedido_id,
                            chave,
                            {"status": "503_sem_efeito", "status_http": status, "resposta": body},
                        )
                        tentar_novamente = True
                        break
                    if status == 504 or status >= 500:
                        self.store.operation_note(
                            self.pedido_id,
                            chave,
                            {
                                "delete_ambiguous": True,
                                "status": "resposta_ambigua",
                                "status_http": status,
                                "resposta": body,
                            },
                        )
                        tentar_novamente = True
                        break
                    raise ErroSistema(f"Revogação {chave} retornou HTTP {status}: {body}")

                # Mesmo em sucesso HTTP, só concluir depois de confirmar ausência.
                restantes = await self._matching(sistema, recurso, email)
                if not restantes:
                    detalhes_op = (self.store.operation(self.pedido_id, chave) or {}).get(
                        "detalhes", {}
                    )
                    foi_removido = bool(
                        detalhes_op.get("presence_observed")
                        and detalhes_op.get("delete_attempted")
                    )
                    concluir("removido" if foi_removido else "ja_ausente", tentativa)
                    return

                if tentar_novamente or restantes:
                    await self._backoff(tentativa)

            # Uma resposta perdida na última tentativa ainda pode ter removido o
            # acesso; reconciliar antes de registrar falha evita falso negativo.
            restantes = await self._matching(sistema, recurso, email)
            if not restantes:
                detalhes_op = (self.store.operation(self.pedido_id, chave) or {}).get(
                    "detalhes", {}
                )
                foi_removido = bool(
                    detalhes_op.get("presence_observed")
                    and detalhes_op.get("delete_attempted")
                )
                concluir("removido" if foi_removido else "ja_ausente", MAX_TENTATIVAS)
                return
            raise ErroSistema(f"Esgotadas as tentativas para {chave}")
        except Exception as error:
            atual_op = self.store.operation(self.pedido_id, chave)
            if not atual_op or atual_op["situacao"] != "concluida":
                self.store.fail_operation(
                    self.pedido_id,
                    chave,
                    {
                        "motivo": "estado_ausente_nao_confirmado",
                        "erro": str(error),
                    },
                )
            if isinstance(error, ErroSistema):
                raise
            raise ErroSistema(f"Falha na revogação {chave}: {error}") from error

    async def _matching(self, sistema: str, recurso: str, email: str) -> list[dict[str, Any]]:
        if sistema == "nuvem":
            status, body = await self._request(
                sistema,
                "GET",
                "/nuvem/papeis",
                params={"email": email},
                operacao="reconciliar_atribuicoes",
            )
            self._ensure_read(status, body, sistema)
            return [
                row
                for row in (body or {}).get("atribuicoes", [])
                if isinstance(row, dict) and row.get("papel") == recurso
            ]

        if sistema == "email":
            status, body = await self._request(sistema, "GET", "/email/contas", operacao="listar_contas")
            self._ensure_read(status, body, sistema)
            return [{"email": email}] if email in (body or {}).get("contas", []) else []
        if sistema == "github":
            status, body = await self._request(
                sistema,
                "GET",
                f"/github/times/{self._quoted(recurso)}/membros",
                operacao="listar_membros",
            )
            self._ensure_read(status, body, sistema)
            return [{"email": email}] if email in (body or {}).get("membros", []) else []
        if sistema == "chat":
            status, body = await self._request(
                sistema,
                "GET",
                f"/chat/canais/{self._quoted(recurso)}/membros",
                operacao="listar_membros",
            )
            self._ensure_read(status, body, sistema)
            return [
                row
                for row in (body or {}).get("registros", [])
                if isinstance(row, dict) and row.get("email") == email
            ]
        raise ValueError(f"Sistema desconhecido: {sistema}")

    async def _delete_one(
        self, sistema: str, recurso: str, email: str, item: dict[str, Any]
    ) -> tuple[int, Any]:
        if sistema == "email":
            return await self._request(
                sistema,
                "DELETE",
                f"/email/contas/{self._quoted(email)}",
                operacao="remover_conta",
            )
        if sistema == "github":
            return await self._request(
                sistema,
                "DELETE",
                f"/github/times/{self._quoted(recurso)}/membros/{self._quoted(email)}",
                operacao="remover_membro",
            )
        if sistema == "chat":
            return await self._request(
                sistema,
                "DELETE",
                f"/chat/canais/{self._quoted(recurso)}/membros/{self._quoted(email)}",
                operacao="remover_membro",
            )
        if sistema == "nuvem":
            assignment_id = item.get("id_atribuicao", item.get("id"))
            if not assignment_id:
                raise ErroSistema(f"Atribuição de nuvem sem identificador: {item}")
            return await self._request(
                sistema,
                "DELETE",
                f"/nuvem/papeis/{self._quoted(str(assignment_id))}",
                operacao="remover_atribuicao",
            )
        raise ValueError(f"Sistema desconhecido: {sistema}")

    @staticmethod
    def _access_label(sistema: str, recurso: str, email: str) -> str:
        return f"{sistema}:{email if sistema == 'email' else recurso}"

    @staticmethod
    async def _backoff(tentativa: int) -> None:
        await asyncio.sleep(min(0.1 * (2 ** (tentativa - 1)), 0.8))
