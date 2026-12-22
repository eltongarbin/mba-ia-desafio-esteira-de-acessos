"""Persistência transacional de pedidos, operações, pendências e auditoria."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import unicodedata
import uuid
from contextvars import ContextVar, Token
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


class PendenciaInvalida(Exception):
    """A pendência não é a atual ou já foi consumida."""


class IdempotencyConflict(Exception):
    """An idempotency key was reused with a different request payload."""


class AtorNaoAutorizado(Exception):
    """The authenticated actor is not authorized for the requested decision."""


class ClaimInvalido(RuntimeError):
    """A worker no longer owns the request or operation lease."""


_REQUEST_OWNER: ContextVar[str | None] = ContextVar("esteira_request_owner", default=None)


def bind_request_owner(owner: str) -> Token[str | None]:
    return _REQUEST_OWNER.set(owner)


def reset_request_owner(token: Token[str | None]) -> None:
    _REQUEST_OWNER.reset(token)


def current_request_owner() -> str | None:
    return _REQUEST_OWNER.get()


def agora() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def serializar(valor: Any) -> str:
    return json.dumps(valor, ensure_ascii=False, separators=(",", ":"), default=str)


def desserializar(valor: str | None, padrao: Any) -> Any:
    if valor is None:
        return padrao
    return json.loads(valor)


class Store:
    """Banco SQLite. Cada método abre sua própria conexão para ser seguro em async."""

    def __init__(self, database_path: str | Path | None = None) -> None:
        caminho = database_path or os.getenv("NIMBUS_DB_PATH", "var/esteira.sqlite3")
        self.path = Path(caminho).expanduser()
        if not self.path.is_absolute():
            self.path = Path(__file__).resolve().parents[1] / self.path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level="DEFERRED")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = FULL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS pedidos (
                    id TEXT PRIMARY KEY,
                    texto TEXT NOT NULL,
                    situacao TEXT NOT NULL,
                    pedido_json TEXT,
                    estado_json TEXT NOT NULL DEFAULT '{}',
                    acessos_json TEXT NOT NULL DEFAULT '{"criados":[],"revogados":[]}',
                    pendencia_ativa TEXT,
                    erro TEXT,
                    criado_em TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pendencias (
                    id TEXT PRIMARY KEY,
                    pedido_id TEXT NOT NULL REFERENCES pedidos(id),
                    tipo TEXT NOT NULL,
                    mensagem TEXT NOT NULL,
                    dados_json TEXT NOT NULL DEFAULT '{}',
                    criada_em TEXT NOT NULL,
                    respondida_em TEXT,
                    resposta_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_pendencias_pedido
                    ON pendencias(pedido_id, criada_em);
                CREATE TABLE IF NOT EXISTS operacoes (
                    pedido_id TEXT NOT NULL REFERENCES pedidos(id),
                    chave TEXT NOT NULL,
                    situacao TEXT NOT NULL,
                    detalhes_json TEXT NOT NULL DEFAULT '{}',
                    atualizado_em TEXT NOT NULL,
                    PRIMARY KEY (pedido_id, chave)
                );
                CREATE TABLE IF NOT EXISTS auditoria (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    pedido_id TEXT NOT NULL REFERENCES pedidos(id),
                    momento TEXT NOT NULL,
                    etapa TEXT NOT NULL,
                    detalhe_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auditoria_pedido
                    ON auditoria(pedido_id, seq);
                """
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"""
            )
            migrations = {
                "pedidos": {
                    "actor_issuer": "TEXT", "actor_subject": "TEXT", "actor_email": "TEXT",
                    "actor_roles": "TEXT NOT NULL DEFAULT '[]'",
                    "manager_email": "TEXT", "idempotency_key": "TEXT",
                    "request_fingerprint": "TEXT", "processing_owner": "TEXT",
                    "processing_lease_until": "TEXT",
                },
                "operacoes": {
                    "lease_owner": "TEXT", "lease_until": "TEXT",
                    "attempts": "INTEGER NOT NULL DEFAULT 0",
                },
                "auditoria": {
                    "actor_issuer": "TEXT", "actor_subject": "TEXT", "actor_email": "TEXT",
                },
            }
            for table, columns in migrations.items():
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            db.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_pedidos_actor_idempotency
                   ON pedidos(actor_issuer, actor_subject, idempotency_key)
                   WHERE actor_issuer IS NOT NULL AND actor_subject IS NOT NULL
                     AND idempotency_key IS NOT NULL"""
            )
            db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (1, ?)",
                (agora(),),
            )

    @staticmethod
    def _lease_deadline(lease_seconds: int) -> str:
        return (datetime.now(UTC) + timedelta(seconds=lease_seconds)).isoformat(
            timespec="milliseconds"
        )

    def claim_request(self, pedido_id: str, owner: str, lease_seconds: int = 120) -> bool:
        now = agora()
        deadline = self._lease_deadline(lease_seconds)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                """UPDATE pedidos SET processing_owner = ?, processing_lease_until = ?,
                   atualizado_em = ?
                   WHERE id = ? AND situacao = 'processando' AND pendencia_ativa IS NULL
                     AND (processing_owner IS NULL OR processing_owner = ?
                          OR processing_lease_until IS NULL OR processing_lease_until <= ?)""",
                (owner, deadline, now, pedido_id, owner, now),
            )
            if cursor.rowcount != 1:
                return False
            return True

    def renew_request_claim(
        self, pedido_id: str, owner: str, lease_seconds: int = 120
    ) -> bool:
        now = agora()
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE pedidos SET processing_lease_until = ?, atualizado_em = ?
                   WHERE id = ? AND situacao = 'processando' AND pendencia_ativa IS NULL
                     AND processing_owner = ? AND processing_lease_until > ?""",
                (self._lease_deadline(lease_seconds), now, pedido_id, owner, now),
            )
            return cursor.rowcount == 1

    def recoverable_requests(self, limit: int = 100) -> list[str]:
        now = agora()
        with self._connect() as db:
            rows = db.execute(
                """SELECT id FROM pedidos
                   WHERE situacao = 'processando' AND pendencia_ativa IS NULL
                     AND actor_issuer IS NOT NULL AND actor_issuer != ''
                     AND actor_subject IS NOT NULL AND actor_subject != ''
                     AND (processing_owner IS NULL OR processing_lease_until IS NULL
                          OR processing_lease_until <= ?)
                   ORDER BY atualizado_em LIMIT ?""",
                (now, max(1, min(limit, 1000))),
            ).fetchall()
        return [row["id"] for row in rows]

    @staticmethod
    def _audit_detail(etapa: str, detalhe: Any) -> dict[str, Any]:
        """Allowlist fields stored in new events; omit free-form provider/user data."""
        allowed = {
            "pedido_recebido": {"fingerprint"},
            "pedido_estruturado": {"tipo"},
            "fatos_validados": {"time", "cargo", "nivel"},
            "pergunta_rh": {"pendencia_id", "tipo"},
            "pendencia_aprovacao": {"pendencia_id", "tipo"},
            "resposta_rh": {"pendencia_id", "tipo", "campo"},
            "decisao_gestor": {"pendencia_id", "tipo", "aprovado"},
            "intencao_operacao": {"sistema", "operacao", "tentativa"},
            "resultado_operacao": {"sistema", "operacao", "tentativa", "write_started", "write_ambiguous", "tentativa_escrita", "confirmado_por", "status_http"},
            "operacao_concluida": {"sistema", "operacao", "tentativa"},
            "operacao_falhou": {"sistema", "operacao", "tentativa", "erro_tipo"},
            "chamada_sistema": {"sistema", "metodo", "operacao", "status_http"},
            "chamada_sistema_falhou": {"sistema", "metodo", "operacao", "erro_tipo"},
            "workflow_concluido": {"stage", "tipo"},
            "pedido_falhou": {"erro_tipo"},
            "pedido_concluido": {"tipo"},
            "pedido_retomado": {"stage"},
            "aprovacao_concedida": {"pendencia_id", "tipo"},
            "aprovacao_recusada": {"pendencia_id", "tipo"},
            "consulta_diretorio": {"ferramenta"},
            "consulta_diretorio_falhou": {"ferramenta", "erro_tipo"},
        }
        if not isinstance(detalhe, dict):
            return {}
        return {
            key: value
            for key in allowed.get(etapa, set())
            if isinstance((value := detalhe.get(key)), (str, int, float, bool))
            and len(str(value)) <= 160
        }

    def _audit(self, db: sqlite3.Connection, pedido_id: str, etapa: str, detalhe: Any, actor: dict[str, Any] | None = None) -> None:
        row = db.execute(
            "SELECT actor_issuer, actor_subject, actor_email FROM pedidos WHERE id = ?",
            (pedido_id,),
        ).fetchone()
        actor = actor or {}
        issuer = actor.get("issuer") or (row["actor_issuer"] if row else None)
        subject = actor.get("subject") or (row["actor_subject"] if row else None)
        email = actor.get("email") or (row["actor_email"] if row else None)
        db.execute(
            """INSERT INTO auditoria
               (pedido_id, momento, etapa, detalhe_json, actor_issuer, actor_subject, actor_email)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (pedido_id, agora(), etapa, serializar(self._audit_detail(etapa, detalhe)), issuer, subject, email),
        )

    def audit(
        self, pedido_id: str, etapa: str, detalhe: Any, actor: dict[str, Any] | None = None
    ) -> None:
        with self._connect() as db:
            self._audit(db, pedido_id, etapa, detalhe, actor)

    def create_request(
        self,
        texto: str,
        actor: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[str, bool]:
        normalized = unicodedata.normalize("NFKC", texto).strip().casefold()
        fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        actor = actor or {}
        issuer, subject = actor.get("issuer"), actor.get("subject")
        key = idempotency_key or f"auto:{fingerprint}"
        if len(key) > 255 or not key.strip():
            raise ValueError("Idempotency-Key deve ter entre 1 e 255 caracteres")

        pedido_id = str(uuid.uuid4())
        momento = agora()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if issuer and subject:
                existing = db.execute(
                    """SELECT id, request_fingerprint FROM pedidos
                       WHERE actor_issuer = ? AND actor_subject = ? AND idempotency_key = ?""",
                    (issuer, subject, key),
                ).fetchone()
                if existing:
                    if existing["request_fingerprint"] != fingerprint:
                        raise IdempotencyConflict(key)
                    return existing["id"], False
            db.execute(
                """INSERT INTO pedidos
                   (id, texto, situacao, estado_json, acessos_json, criado_em, atualizado_em,
                    actor_issuer, actor_subject, actor_email, actor_roles,
                    idempotency_key, request_fingerprint)
                   VALUES (?, ?, 'processando', '{}', '{"criados":[],"revogados":[]}', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    pedido_id, texto, momento, momento, issuer, subject, actor.get("email"),
                    serializar(sorted(set(actor.get("roles") or []))),
                    key if issuer and subject else None, fingerprint,
                ),
            )
            self._audit(db, pedido_id, "pedido_recebido", {"fingerprint": fingerprint}, actor)
        return pedido_id, True

    @staticmethod
    def _request_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "pedido_id": row["id"],
            "texto": row["texto"],
            "situacao": row["situacao"],
            "pedido": desserializar(row["pedido_json"], None),
            "estado": desserializar(row["estado_json"], {}),
            "acessos": desserializar(row["acessos_json"], {"criados": [], "revogados": []}),
            "pendencia_ativa": row["pendencia_ativa"],
            "erro": row["erro"],
            "criado_em": row["criado_em"],
            "atualizado_em": row["atualizado_em"],
            "actor": {
                "issuer": row["actor_issuer"],
                "subject": row["actor_subject"],
                "email": row["actor_email"],
                "roles": desserializar(row["actor_roles"], []),
            },
            "manager_email": row["manager_email"],
        }

    def get_request(self, pedido_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
        return self._request_dict(row)

    def update_request(
        self,
        pedido_id: str,
        *,
        situacao: str | None = None,
        pedido: dict[str, Any] | None = None,
        estado: dict[str, Any] | None = None,
        erro: str | None = None,
        manager_email: str | None = None,
    ) -> None:
        now = agora()
        assignments = ["atualizado_em = ?"]
        values: list[Any] = [now]
        if situacao is not None:
            assignments.append("situacao = ?")
            values.append(situacao)
        if pedido is not None:
            assignments.append("pedido_json = ?")
            values.append(serializar(pedido))
        if estado is not None:
            assignments.append("estado_json = ?")
            values.append(serializar(estado))
        if erro is not None:
            assignments.append("erro = ?")
            values.append(erro)
        if manager_email is not None:
            assignments.append("manager_email = ?")
            values.append(manager_email.strip().casefold())
        if situacao is not None and situacao != "processando":
            assignments.extend(["processing_owner = NULL", "processing_lease_until = NULL"])
        owner = current_request_owner()
        where = "id = ?"
        values.append(pedido_id)
        if owner is not None:
            where += " AND processing_owner = ? AND processing_lease_until > ?"
            values.extend([owner, now])
        with self._connect() as db:
            cursor = db.execute(
                f"UPDATE pedidos SET {', '.join(assignments)} WHERE {where}", values
            )
            if cursor.rowcount != 1:
                if owner is not None:
                    raise ClaimInvalido(pedido_id)
                raise KeyError(pedido_id)

    def create_pending(
        self,
        pedido_id: str,
        tipo: str,
        mensagem: str,
        dados: dict[str, Any],
    ) -> str:
        pendencia_id = str(uuid.uuid4())
        momento = agora()
        owner = current_request_owner()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO pendencias
                   (id, pedido_id, tipo, mensagem, dados_json, criada_em)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (pendencia_id, pedido_id, tipo, mensagem, serializar(dados), momento),
            )
            where = "id = ? AND situacao = 'processando' AND pendencia_ativa IS NULL"
            values: list[Any] = [pendencia_id, momento, pedido_id]
            if owner is not None:
                where += " AND processing_owner = ? AND processing_lease_until > ?"
                values.extend([owner, momento])
            cursor = db.execute(
                f"""UPDATE pedidos SET situacao = 'aguardando_resposta', pendencia_ativa = ?,
                   processing_owner = NULL, processing_lease_until = NULL, atualizado_em = ?
                   WHERE {where}""",
                values,
            )
            if cursor.rowcount != 1:
                if owner is not None:
                    raise ClaimInvalido(pedido_id)
                raise KeyError(pedido_id)
            self._audit(
                db,
                pedido_id,
                "pergunta_rh" if tipo == "rh" else "pendencia_aprovacao",
                {"pendencia_id": pendencia_id, "tipo": tipo, "mensagem": mensagem},
            )
        return pendencia_id

    def consume_pending(
        self,
        pedido_id: str,
        pendencia_id: str,
        resposta: dict[str, Any],
        actor: dict[str, Any] | None = None,
        *,
        owner: str | None = None,
        lease_seconds: int = 120,
    ) -> dict[str, Any]:
        momento = agora()
        actor = actor or {}
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT p.*, r.manager_email, r.estado_json, r.situacao,
                          r.processing_owner, r.processing_lease_until
                   FROM pendencias p JOIN pedidos r ON r.id = p.pedido_id
                   WHERE p.id = ? AND p.pedido_id = ? AND p.respondida_em IS NULL
                     AND r.pendencia_ativa = ?""",
                (pendencia_id, pedido_id, pendencia_id),
            ).fetchone()
            if row is None:
                raise PendenciaInvalida(pendencia_id)
            if row["situacao"] != "aguardando_resposta":
                raise PendenciaInvalida(pendencia_id)
            if row["tipo"] == "gestor":
                actor_email = actor.get("email")
                if not actor_email or actor_email.strip().casefold() != (row["manager_email"] or "").casefold():
                    raise AtorNaoAutorizado(pendencia_id)
                if not isinstance(resposta.get("aprovado"), bool):
                    raise PendenciaInvalida(pendencia_id)
            state = desserializar(row["estado_json"], {})
            if row["tipo"] == "gestor":
                state["aprovacao_sensiveis"] = resposta["aprovado"]
                state["aprovador"] = {"issuer": actor.get("issuer"), "subject": actor.get("subject")}
            elif row["tipo"] == "rh":
                answer = resposta.get("texto")
                pending_data = desserializar(row["dados_json"], {})
                field = pending_data.get("campo")
                facts = state.get("facts")
                if not isinstance(answer, str) or not answer.strip():
                    raise PendenciaInvalida(pendencia_id)
                if not isinstance(facts, dict) or field not in {"tipo", "pessoa", "time", "cargo", "nivel", "data_inicio"}:
                    raise PendenciaInvalida(pendencia_id)
                facts[field] = answer.strip()
                state["facts"] = facts
                state.pop("pending_field", None)
            db.execute(
                "UPDATE pendencias SET respondida_em = ?, resposta_json = ? WHERE id = ?",
                (momento, serializar(resposta), pendencia_id),
            )
            if owner is not None:
                processing_owner = owner
                processing_lease_until = self._lease_deadline(lease_seconds)
            else:
                processing_owner = None
                processing_lease_until = None
            cursor = db.execute(
                """UPDATE pedidos SET situacao = 'processando', pendencia_ativa = NULL,
                   estado_json = ?, processing_owner = ?, processing_lease_until = ?,
                   atualizado_em = ? WHERE id = ? AND pendencia_ativa = ?""",
                (
                    serializar(state), processing_owner, processing_lease_until,
                    momento, pedido_id, pendencia_id,
                ),
            )
            if cursor.rowcount != 1:
                raise PendenciaInvalida(pendencia_id)
            self._audit(
                db,
                pedido_id,
                "decisao_gestor" if row["tipo"] == "gestor" else "resposta_rh",
                {
                    "pendencia_id": pendencia_id,
                    "tipo": row["tipo"],
                    "campo": desserializar(row["dados_json"], {}).get("campo"),
                    "aprovado": resposta.get("aprovado") if row["tipo"] == "gestor" else None,
                },
                actor,
            )
            return {
                "pendencia_id": row["id"],
                "pedido_id": row["pedido_id"],
                "tipo": row["tipo"],
                "mensagem": row["mensagem"],
                "dados": desserializar(row["dados_json"], {}),
            }

    def active_pending(self, pedido_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT p.* FROM pendencias p JOIN pedidos r ON r.pendencia_ativa = p.id
                   WHERE r.id = ? AND p.respondida_em IS NULL""",
                (pedido_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "pendencia_id": row["id"],
            "tipo": row["tipo"],
            "mensagem": row["mensagem"],
            "dados": desserializar(row["dados_json"], {}),
        }

    def get_pending(self, pedido_id: str, pendencia_id: str) -> dict[str, Any] | None:
        """Return an internal pending record, including its durable answer state."""
        with self._connect() as db:
            row = db.execute(
                """SELECT p.*, r.pendencia_ativa FROM pendencias p
                   JOIN pedidos r ON r.id = p.pedido_id
                   WHERE p.id = ? AND p.pedido_id = ?""",
                (pendencia_id, pedido_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "pendencia_id": row["id"],
            "tipo": row["tipo"],
            "mensagem": row["mensagem"],
            "dados": desserializar(row["dados_json"], {}),
            "respondida": row["respondida_em"] is not None,
            "resposta": desserializar(row["resposta_json"], None),
            "ativa": row["pendencia_ativa"] == row["id"],
        }

    def operation(self, pedido_id: str, chave: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM operacoes WHERE pedido_id = ? AND chave = ?",
                (pedido_id, chave),
            ).fetchone()
        if row is None:
            return None
        return {
            "situacao": row["situacao"],
            "detalhes": desserializar(row["detalhes_json"], {}),
            "tentativas": row["attempts"],
            "lease_owner": row["lease_owner"],
            "lease_until": row["lease_until"],
        }

    @staticmethod
    def _assert_request_claim(
        db: sqlite3.Connection, pedido_id: str, owner: str | None
    ) -> None:
        if owner is None:
            return
        row = db.execute(
            "SELECT situacao, processing_owner, processing_lease_until FROM pedidos WHERE id = ?",
            (pedido_id,),
        ).fetchone()
        if (
            row is None
            or row["situacao"] != "processando"
            or row["processing_owner"] != owner
            or not row["processing_lease_until"]
            or row["processing_lease_until"] <= agora()
        ):
            raise ClaimInvalido(pedido_id)

    @staticmethod
    def _assert_operation_claim(
        row: sqlite3.Row | None, pedido_id: str, owner: str | None
    ) -> None:
        if owner is None:
            return
        if (
            row is None
            or row["situacao"] != "executando"
            or row["lease_owner"] != owner
            or not row["lease_until"]
            or row["lease_until"] <= agora()
        ):
            raise ClaimInvalido(f"{pedido_id}:{row['chave'] if row else 'operacao'}")

    def start_operation(
        self,
        pedido_id: str,
        chave: str,
        tentativa: int,
        detalhes_novos: dict[str, Any] | None = None,
    ) -> None:
        owner = current_request_owner()
        now = agora()
        deadline = self._lease_deadline(300)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._assert_request_claim(db, pedido_id, owner)
            row = db.execute(
                "SELECT * FROM operacoes WHERE pedido_id = ? AND chave = ?",
                (pedido_id, chave),
            ).fetchone()
            if (
                owner is not None
                and row is not None
                and row["situacao"] == "executando"
                and row["lease_until"]
                and row["lease_until"] > now
                and row["lease_owner"] != owner
            ):
                raise ClaimInvalido(f"{pedido_id}:{chave}")
            details = desserializar(row["detalhes_json"], {}) if row else {}
            details.update(detalhes_novos or {})
            persisted_attempt = (row["attempts"] if row else 0) + 1
            details["tentativa"] = max(persisted_attempt, tentativa)
            db.execute(
                """INSERT INTO operacoes
                   (pedido_id, chave, situacao, detalhes_json, atualizado_em, lease_owner,
                    lease_until, attempts)
                   VALUES (?, ?, 'executando', ?, ?, ?, ?, ?)
                   ON CONFLICT(pedido_id, chave) DO UPDATE SET situacao = 'executando',
                   detalhes_json = excluded.detalhes_json, atualizado_em = excluded.atualizado_em,
                   lease_owner = excluded.lease_owner, lease_until = excluded.lease_until,
                   attempts = excluded.attempts""",
                (pedido_id, chave, serializar(details), now, owner or str(uuid.uuid4()), deadline, persisted_attempt),
            )
            self._audit(db, pedido_id, "intencao_operacao", {"chave": chave, **details})

    def operation_note(self, pedido_id: str, chave: str, detalhes: dict[str, Any]) -> None:
        owner = current_request_owner()
        now = agora()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._assert_request_claim(db, pedido_id, owner)
            row = db.execute(
                "SELECT * FROM operacoes WHERE pedido_id = ? AND chave = ?",
                (pedido_id, chave),
            ).fetchone()
            if owner is not None:
                self._assert_operation_claim(row, pedido_id, owner)
            if row is None:
                raise KeyError(f"{pedido_id}:{chave}")
            accumulated = desserializar(row["detalhes_json"], {})
            accumulated.update(detalhes)
            cursor = db.execute(
                """UPDATE operacoes SET detalhes_json = ?, atualizado_em = ?, lease_until = ?
                   WHERE pedido_id = ? AND chave = ? AND situacao = 'executando'
                     AND (? IS NULL OR lease_owner = ?)""",
                (serializar(accumulated), now, self._lease_deadline(300), pedido_id, chave, owner, owner),
            )
            if cursor.rowcount != 1:
                raise ClaimInvalido(f"{pedido_id}:{chave}")
            self._audit(db, pedido_id, "resultado_operacao", {"chave": chave, **detalhes})

    def complete_operation(
        self,
        pedido_id: str,
        chave: str,
        *,
        detalhes: dict[str, Any],
        acesso_tipo: str | None = None,
        acesso: str | None = None,
    ) -> None:
        owner = current_request_owner()
        now = agora()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._assert_request_claim(db, pedido_id, owner)
            row = db.execute(
                "SELECT * FROM operacoes WHERE pedido_id = ? AND chave = ?",
                (pedido_id, chave),
            ).fetchone()
            if owner is not None:
                self._assert_operation_claim(row, pedido_id, owner)
            if row is None:
                raise KeyError(f"{pedido_id}:{chave}")
            accumulated = desserializar(row["detalhes_json"], {})
            accumulated.update(detalhes)
            cursor = db.execute(
                """UPDATE operacoes SET situacao = 'concluida', detalhes_json = ?,
                   atualizado_em = ?, lease_owner = NULL, lease_until = NULL
                   WHERE pedido_id = ? AND chave = ? AND situacao = 'executando'
                     AND (? IS NULL OR lease_owner = ?)""",
                (serializar(accumulated), now, pedido_id, chave, owner, owner),
            )
            if cursor.rowcount != 1:
                raise ClaimInvalido(f"{pedido_id}:{chave}")
            if acesso_tipo is not None and acesso is not None:
                request = db.execute(
                    "SELECT acessos_json FROM pedidos WHERE id = ?", (pedido_id,)
                ).fetchone()
                if request is None:
                    raise KeyError(pedido_id)
                accesses = desserializar(request["acessos_json"], {"criados": [], "revogados": []})
                if acesso not in accesses.setdefault(acesso_tipo, []):
                    accesses[acesso_tipo].append(acesso)
                    cursor = db.execute(
                        """UPDATE pedidos SET acessos_json = ?, atualizado_em = ?
                           WHERE id = ? AND (? IS NULL OR processing_owner = ?)""",
                        (serializar(accesses), now, pedido_id, owner, owner),
                    )
                    if cursor.rowcount != 1:
                        raise ClaimInvalido(pedido_id)
            self._audit(db, pedido_id, "operacao_concluida", {"chave": chave, **accumulated})

    def fail_operation(self, pedido_id: str, chave: str, detalhes: dict[str, Any]) -> None:
        owner = current_request_owner()
        now = agora()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._assert_request_claim(db, pedido_id, owner)
            row = db.execute(
                "SELECT * FROM operacoes WHERE pedido_id = ? AND chave = ?",
                (pedido_id, chave),
            ).fetchone()
            if owner is not None:
                self._assert_operation_claim(row, pedido_id, owner)
            if row is None:
                raise KeyError(f"{pedido_id}:{chave}")
            accumulated = desserializar(row["detalhes_json"], {})
            accumulated.update(detalhes)
            cursor = db.execute(
                """UPDATE operacoes SET situacao = 'falhou', detalhes_json = ?,
                   atualizado_em = ?, lease_owner = NULL, lease_until = NULL
                   WHERE pedido_id = ? AND chave = ? AND situacao = 'executando'
                     AND (? IS NULL OR lease_owner = ?)""",
                (serializar(accumulated), now, pedido_id, chave, owner, owner),
            )
            if cursor.rowcount != 1:
                raise ClaimInvalido(f"{pedido_id}:{chave}")
            self._audit(db, pedido_id, "operacao_falhou", {"chave": chave, **accumulated})

    def trail(self, pedido_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT seq, momento, etapa, detalhe_json FROM auditoria WHERE pedido_id = ? ORDER BY seq",
                (pedido_id,),
            ).fetchall()
        return [
            {
                "seq": row["seq"],
                "momento": row["momento"],
                "etapa": row["etapa"],
                "detalhe": desserializar(row["detalhe_json"], {}),
            }
            for row in rows
        ]
