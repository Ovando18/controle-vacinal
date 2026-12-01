"""Camada de persistência SQLite (sem dependência do Streamlit).

Tabelas:
    perfis                — responsável, contatos e canal de alerta (1 perfil = até 4 crianças)
    criancas              — crianças vinculadas a um perfil
    registros_vacinacao   — doses aplicadas (uma por criança + vacina_id)
    log_alertas           — histórico de alertas, com chave de idempotência

O caminho do banco vem de ``VACINA_DB_PATH`` (padrão: ``vacinas.db`` na raiz
do projeto). Todas as funções aceitam ``db_path`` opcional, o que facilita
testes e uma futura API.

Bancos criados pela versão anterior (contatos dentro de ``criancas``) são
migrados automaticamente na primeira conexão.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

RAIZ_PROJETO = Path(__file__).resolve().parent.parent
CANAIS_PREFERIDOS = ("WhatsApp", "E-mail", "Ambos", "Nenhum")
MAX_CRIANCAS_POR_PERFIL = 4
_ERRO_LIMITE = "LIMITE_CRIANCAS_POR_PERFIL"


class LimiteCriancasExcedido(ValueError):
    """O perfil já possui o número máximo de crianças."""

    def __init__(self) -> None:
        super().__init__(f"Cada perfil comporta no máximo {MAX_CRIANCAS_POR_PERFIL} crianças.")


DDL_PERFIS = """
CREATE TABLE IF NOT EXISTS perfis (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    nome             TEXT NOT NULL,               -- ex.: "Família Souza"
    responsavel      TEXT NOT NULL,
    whatsapp         TEXT,                        -- somente dígitos, com DDD (ex.: 11987654321)
    email            TEXT,
    canal_preferido  TEXT NOT NULL DEFAULT 'Nenhum'
                     CHECK (canal_preferido IN ('WhatsApp','E-mail','Ambos','Nenhum')),
    criado_em        TEXT NOT NULL,
    atualizado_em    TEXT NOT NULL
);
"""

DDL_CRIANCAS = """
CREATE TABLE IF NOT EXISTS {nome} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    perfil_id        INTEGER NOT NULL REFERENCES perfis(id) ON DELETE CASCADE,
    nome             TEXT NOT NULL,
    data_nascimento  TEXT NOT NULL,              -- AAAA-MM-DD
    criado_em        TEXT NOT NULL,
    atualizado_em    TEXT NOT NULL
);
"""

SCHEMA = DDL_PERFIS + DDL_CRIANCAS.format(nome="criancas") + f"""
CREATE TABLE IF NOT EXISTS registros_vacinacao (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    crianca_id       INTEGER NOT NULL REFERENCES criancas(id) ON DELETE CASCADE,
    vacina_id        TEXT NOT NULL,               -- id da dose em data/calendario_vacinal.json
    data_aplicacao   TEXT NOT NULL,
    lote             TEXT,
    unidade_saude    TEXT,
    observacao       TEXT,
    criado_em        TEXT NOT NULL,
    UNIQUE (crianca_id, vacina_id)
);

CREATE TABLE IF NOT EXISTS log_alertas (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    crianca_id          INTEGER REFERENCES criancas(id) ON DELETE CASCADE,
    vacina_id           TEXT NOT NULL,
    status_dose         TEXT NOT NULL,
    canal               TEXT NOT NULL,            -- WhatsApp | E-mail
    destinatario        TEXT,
    modo                TEXT NOT NULL,            -- dry-run | real
    resultado           TEXT NOT NULL,            -- simulado | enviado | erro
    detalhe             TEXT,
    mensagem            TEXT,
    chave_idempotencia  TEXT NOT NULL,
    criado_em           TEXT NOT NULL
);

-- Idempotência: apenas UM envio bem-sucedido (ou simulado) por chave.
-- Tentativas com erro não bloqueiam novas tentativas.
CREATE UNIQUE INDEX IF NOT EXISTS ux_log_alertas_chave_ok
    ON log_alertas (chave_idempotencia) WHERE resultado <> 'erro';
CREATE INDEX IF NOT EXISTS ix_criancas_perfil ON criancas (perfil_id);
CREATE INDEX IF NOT EXISTS ix_registros_crianca ON registros_vacinacao (crianca_id);
CREATE INDEX IF NOT EXISTS ix_log_alertas_data ON log_alertas (criado_em);

-- Limite de crianças por perfil garantido também no banco.
CREATE TRIGGER IF NOT EXISTS trg_limite_criancas_insert
BEFORE INSERT ON criancas
WHEN (SELECT COUNT(*) FROM criancas WHERE perfil_id = NEW.perfil_id) >= {MAX_CRIANCAS_POR_PERFIL}
BEGIN
    SELECT RAISE(ABORT, '{_ERRO_LIMITE}');
END;

CREATE TRIGGER IF NOT EXISTS trg_limite_criancas_update
BEFORE UPDATE OF perfil_id ON criancas
WHEN NEW.perfil_id <> OLD.perfil_id
 AND (SELECT COUNT(*) FROM criancas WHERE perfil_id = NEW.perfil_id) >= {MAX_CRIANCAS_POR_PERFIL}
BEGIN
    SELECT RAISE(ABORT, '{_ERRO_LIMITE}');
END;
"""

# Migração da versão 1 (contatos em `criancas`) para perfis.
# Crianças com o mesmo responsável + contatos + canal viram um único perfil.
MIGRACAO_V1 = DDL_PERFIS + DDL_CRIANCAS.format(nome="criancas_nova") + """
INSERT INTO perfis (nome, responsavel, whatsapp, email, canal_preferido, criado_em, atualizado_em)
SELECT responsavel, responsavel, whatsapp, email, canal_preferido, MIN(criado_em), MAX(atualizado_em)
FROM criancas
GROUP BY responsavel, IFNULL(whatsapp, ''), IFNULL(email, ''), canal_preferido;

INSERT INTO criancas_nova (id, perfil_id, nome, data_nascimento, criado_em, atualizado_em)
SELECT c.id, p.id, c.nome, c.data_nascimento, c.criado_em, c.atualizado_em
FROM criancas c
JOIN perfis p
  ON p.responsavel = c.responsavel
 AND IFNULL(p.whatsapp, '') = IFNULL(c.whatsapp, '')
 AND IFNULL(p.email, '') = IFNULL(c.email, '')
 AND p.canal_preferido = c.canal_preferido;

DROP TABLE criancas;
ALTER TABLE criancas_nova RENAME TO criancas;
"""


def _agora() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_db_path(db_path: Optional[str | Path] = None) -> Path:
    if db_path:
        return Path(db_path)
    return Path(os.getenv("VACINA_DB_PATH") or RAIZ_PROJETO / "vacinas.db")


def _colunas(conn: sqlite3.Connection, tabela: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({tabela})").fetchall()}


def _migrar_se_necessario(conn: sqlite3.Connection) -> None:
    cols = _colunas(conn, "criancas")
    if not cols or "perfil_id" in cols:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.executescript("BEGIN;\n" + MIGRACAO_V1 + "\nCOMMIT;")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


@contextmanager
def conectar(db_path: Optional[str | Path] = None) -> Iterator[sqlite3.Connection]:
    """Abre conexão, garante schema/migração, faz commit/rollback e fecha."""
    caminho = get_db_path(db_path)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(caminho)
    conn.row_factory = sqlite3.Row
    try:
        _migrar_se_necessario(conn)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def inicializar_banco(db_path: Optional[str | Path] = None) -> Path:
    with conectar(db_path):
        pass
    return get_db_path(db_path)


def limpar_banco(db_path: Optional[str | Path] = None) -> None:
    """Apaga todos os dados (usado pelo seed com --reset)."""
    with conectar(db_path) as conn:
        conn.executescript(
            "DELETE FROM log_alertas; DELETE FROM registros_vacinacao; DELETE FROM criancas; DELETE FROM perfis;"
            "DELETE FROM sqlite_sequence WHERE name IN "
            "('perfis','criancas','registros_vacinacao','log_alertas');"
        )


def _validar_canal(canal: str) -> str:
    if canal not in CANAIS_PREFERIDOS:
        raise ValueError(f"Canal inválido: {canal}. Use um de {CANAIS_PREFERIDOS}.")
    return canal


def _limpar(campos: dict[str, Any]) -> dict[str, Any]:
    return {k: (str(v) if k == "data_nascimento" else (v.strip() if isinstance(v, str) else v) or None)
            for k, v in campos.items()}


# --- Perfis -----------------------------------------------------------------
def criar_perfil(
    responsavel: str,
    whatsapp: Optional[str] = None,
    email: Optional[str] = None,
    canal_preferido: str = "Nenhum",
    nome: Optional[str] = None,
    db_path: Optional[str | Path] = None,
) -> int:
    agora = _agora()
    with conectar(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO perfis (nome, responsavel, whatsapp, email, canal_preferido, criado_em, atualizado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ((nome or responsavel).strip(), responsavel.strip(), whatsapp or None, email or None,
             _validar_canal(canal_preferido), agora, agora),
        )
        return int(cur.lastrowid)


def atualizar_perfil(perfil_id: int, db_path: Optional[str | Path] = None, **campos: Any) -> None:
    permitidos = {"nome", "responsavel", "whatsapp", "email", "canal_preferido"}
    invalidos = set(campos) - permitidos
    if invalidos:
        raise ValueError(f"Campos não permitidos: {invalidos}")
    if not campos:
        return
    if "canal_preferido" in campos:
        _validar_canal(campos["canal_preferido"])
    campos = _limpar(campos)
    sets = ", ".join(f"{k} = ?" for k in campos)
    with conectar(db_path) as conn:
        conn.execute(f"UPDATE perfis SET {sets}, atualizado_em = ? WHERE id = ?",
                     (*campos.values(), _agora(), perfil_id))


def excluir_perfil(perfil_id: int, db_path: Optional[str | Path] = None) -> None:
    """Remove o perfil e, em cascata, suas crianças, registros e logs."""
    with conectar(db_path) as conn:
        conn.execute("DELETE FROM perfis WHERE id = ?", (perfil_id,))


def listar_perfis(db_path: Optional[str | Path] = None) -> list[dict]:
    with conectar(db_path) as conn:
        rows = conn.execute(
            """SELECT p.*, COUNT(c.id) AS total_criancas
               FROM perfis p LEFT JOIN criancas c ON c.perfil_id = p.id
               GROUP BY p.id ORDER BY p.nome COLLATE NOCASE"""
        ).fetchall()
        return [dict(r) for r in rows]


def obter_perfil(perfil_id: int, db_path: Optional[str | Path] = None) -> Optional[dict]:
    with conectar(db_path) as conn:
        row = conn.execute("SELECT * FROM perfis WHERE id = ?", (perfil_id,)).fetchone()
        return dict(row) if row else None


# --- Crianças ---------------------------------------------------------------
_SELECT_CRIANCA = """
SELECT c.*, p.nome AS perfil_nome, p.responsavel, p.whatsapp, p.email, p.canal_preferido
FROM criancas c JOIN perfis p ON p.id = c.perfil_id
"""


def contar_criancas(perfil_id: int, db_path: Optional[str | Path] = None) -> int:
    with conectar(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM criancas WHERE perfil_id = ?", (perfil_id,)).fetchone()[0]


def criar_crianca(
    perfil_id: int,
    nome: str,
    data_nascimento: str,
    db_path: Optional[str | Path] = None,
) -> int:
    """Inclui uma criança no perfil. Lança ``LimiteCriancasExcedido`` se já houver 4."""
    agora = _agora()
    with conectar(db_path) as conn:
        try:
            cur = conn.execute(
                """INSERT INTO criancas (perfil_id, nome, data_nascimento, criado_em, atualizado_em)
                   VALUES (?, ?, ?, ?, ?)""",
                (perfil_id, nome.strip(), str(data_nascimento), agora, agora),
            )
        except sqlite3.IntegrityError as exc:
            if _ERRO_LIMITE in str(exc):
                raise LimiteCriancasExcedido() from None
            raise
        return int(cur.lastrowid)


def atualizar_crianca(crianca_id: int, db_path: Optional[str | Path] = None, **campos: Any) -> None:
    permitidos = {"nome", "data_nascimento", "perfil_id"}
    invalidos = set(campos) - permitidos
    if invalidos:
        raise ValueError(f"Campos não permitidos: {invalidos}")
    if not campos:
        return
    campos = _limpar(campos)
    sets = ", ".join(f"{k} = ?" for k in campos)
    with conectar(db_path) as conn:
        try:
            conn.execute(f"UPDATE criancas SET {sets}, atualizado_em = ? WHERE id = ?",
                         (*campos.values(), _agora(), crianca_id))
        except sqlite3.IntegrityError as exc:
            if _ERRO_LIMITE in str(exc):
                raise LimiteCriancasExcedido() from None
            raise


def excluir_crianca(crianca_id: int, db_path: Optional[str | Path] = None) -> None:
    with conectar(db_path) as conn:
        conn.execute("DELETE FROM criancas WHERE id = ?", (crianca_id,))


def listar_criancas(perfil_id: Optional[int] = None, db_path: Optional[str | Path] = None) -> list[dict]:
    """Crianças com os dados de contato do perfil (responsável, whatsapp, email, canal).

    Ordenadas pela ordem de cadastro dentro do perfil — define a posição da aba (1 a 4).
    """
    with conectar(db_path) as conn:
        if perfil_id is None:
            rows = conn.execute(_SELECT_CRIANCA + " ORDER BY p.nome COLLATE NOCASE, c.id").fetchall()
        else:
            rows = conn.execute(_SELECT_CRIANCA + " WHERE c.perfil_id = ? ORDER BY c.id", (perfil_id,)).fetchall()
        return [dict(r) for r in rows]


def obter_crianca(crianca_id: int, db_path: Optional[str | Path] = None) -> Optional[dict]:
    with conectar(db_path) as conn:
        row = conn.execute(_SELECT_CRIANCA + " WHERE c.id = ?", (crianca_id,)).fetchone()
        return dict(row) if row else None


# --- Registros de vacinação -------------------------------------------------
def registrar_aplicacao(
    crianca_id: int,
    vacina_id: str,
    data_aplicacao: str,
    lote: Optional[str] = None,
    unidade_saude: Optional[str] = None,
    observacao: Optional[str] = None,
    db_path: Optional[str | Path] = None,
) -> None:
    """Insere ou atualiza (upsert) o registro de aplicação de uma dose."""
    with conectar(db_path) as conn:
        conn.execute(
            """INSERT INTO registros_vacinacao
                   (crianca_id, vacina_id, data_aplicacao, lote, unidade_saude, observacao, criado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (crianca_id, vacina_id) DO UPDATE SET
                   data_aplicacao = excluded.data_aplicacao,
                   lote = excluded.lote,
                   unidade_saude = excluded.unidade_saude,
                   observacao = excluded.observacao""",
            (crianca_id, vacina_id, str(data_aplicacao), lote or None, unidade_saude or None,
             observacao or None, _agora()),
        )


def remover_registro(crianca_id: int, vacina_id: str, db_path: Optional[str | Path] = None) -> None:
    with conectar(db_path) as conn:
        conn.execute(
            "DELETE FROM registros_vacinacao WHERE crianca_id = ? AND vacina_id = ?",
            (crianca_id, vacina_id),
        )


def listar_registros(crianca_id: int, db_path: Optional[str | Path] = None) -> dict[str, dict]:
    """Retorna ``{vacina_id: registro}`` — formato aceito por ``calcular_cronograma``."""
    with conectar(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM registros_vacinacao WHERE crianca_id = ?", (crianca_id,)
        ).fetchall()
        return {r["vacina_id"]: dict(r) for r in rows}


def registros_por_crianca(db_path: Optional[str | Path] = None) -> dict[int, dict[str, dict]]:
    with conectar(db_path) as conn:
        rows = conn.execute("SELECT * FROM registros_vacinacao").fetchall()
    resultado: dict[int, dict[str, dict]] = {}
    for r in rows:
        resultado.setdefault(r["crianca_id"], {})[r["vacina_id"]] = dict(r)
    return resultado


# --- Log de alertas ---------------------------------------------------------
def chaves_ja_enviadas(chaves: list[str], db_path: Optional[str | Path] = None) -> set[str]:
    """Quais chaves já têm envio bem-sucedido/simulado registrado."""
    if not chaves:
        return set()
    with conectar(db_path) as conn:
        enc = set()
        for i in range(0, len(chaves), 500):
            lote = chaves[i : i + 500]
            marcadores = ",".join("?" * len(lote))
            rows = conn.execute(
                f"""SELECT chave_idempotencia FROM log_alertas
                    WHERE resultado <> 'erro' AND chave_idempotencia IN ({marcadores})""",
                lote,
            ).fetchall()
            enc.update(r[0] for r in rows)
        return enc


def registrar_log_alerta(
    *,
    crianca_id: int,
    vacina_id: str,
    status_dose: str,
    canal: str,
    destinatario: Optional[str],
    modo: str,
    resultado: str,
    chave_idempotencia: str,
    detalhe: Optional[str] = None,
    mensagem: Optional[str] = None,
    db_path: Optional[str | Path] = None,
) -> bool:
    """Grava o log. Retorna False se a chave já existia (envio duplicado evitado)."""
    with conectar(db_path) as conn:
        try:
            conn.execute(
                """INSERT INTO log_alertas
                       (crianca_id, vacina_id, status_dose, canal, destinatario, modo, resultado,
                        detalhe, mensagem, chave_idempotencia, criado_em)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (crianca_id, vacina_id, status_dose, canal, destinatario, modo, resultado,
                 detalhe, mensagem, chave_idempotencia, _agora()),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def listar_log_alertas(
    limite: int = 500, perfil_id: Optional[int] = None, db_path: Optional[str | Path] = None
) -> list[dict]:
    filtro = "WHERE c.perfil_id = ?" if perfil_id is not None else ""
    params: tuple = (perfil_id, limite) if perfil_id is not None else (limite,)
    with conectar(db_path) as conn:
        rows = conn.execute(
            f"""SELECT l.*, c.nome AS crianca_nome, p.nome AS perfil_nome
                FROM log_alertas l
                LEFT JOIN criancas c ON c.id = l.crianca_id
                LEFT JOIN perfis p ON p.id = c.perfil_id
                {filtro}
                ORDER BY l.id DESC LIMIT ?""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
