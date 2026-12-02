"""Autenticação e controle de acesso por perfil (sem dependência do Streamlit).

- Senhas guardadas com PBKDF2-HMAC-SHA256 (600 mil iterações, sal aleatório).
- Papéis: ``admin`` (vê e gerencia todos os perfis e contas) e ``responsavel``
  (vê apenas os perfis dos quais é dono).
- Primeiro acesso: se não houver nenhuma conta, o app pede a criação do
  administrador. Defina ``ADMIN_EMAIL`` para que só esse e-mail possa fazê-lo.
- ``CADASTRO_ABERTO=true`` permite que responsáveis criem a própria conta;
  caso contrário, só o administrador cria contas.
- Após 5 senhas erradas para um e-mail, novas tentativas ficam bloqueadas por 5 minutos.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Optional

from database import db
from services.validacao import normalizar_email

ITERACOES = 600_000
MAX_FALHAS = 5
BLOQUEIO_SEGUNDOS = 300
_HASH_FICTICIO = None  # usado para não revelar, pelo tempo de resposta, se um e-mail existe

_falhas: dict[str, list[float]] = {}
_trava = threading.Lock()


class ErroAutenticacao(ValueError):
    """Mensagem já pronta para exibir ao usuário."""


# --- Senhas -----------------------------------------------------------------
def gerar_hash(senha: str, iteracoes: Optional[int] = None) -> str:
    it = iteracoes or ITERACOES
    sal = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), sal, it)
    return f"pbkdf2_sha256${it}${base64.b64encode(sal).decode()}${base64.b64encode(dk).decode()}"


def verificar_hash(senha: str, armazenado: str) -> bool:
    try:
        algoritmo, it, sal_b64, dk_b64 = armazenado.split("$")
        if algoritmo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), base64.b64decode(sal_b64), int(it))
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except (ValueError, TypeError):
        return False


def validar_senha(senha: str) -> list[str]:
    erros = []
    if len(senha or "") < 8:
        erros.append("A senha deve ter pelo menos 8 caracteres.")
    if not any(c.isalpha() for c in senha or "") or not any(c.isdigit() for c in senha or ""):
        erros.append("A senha deve ter letras e números.")
    return erros


def gerar_senha_temporaria() -> str:
    return secrets.token_urlsafe(9) + "7a"  # garante letra e número


# --- Configuração -----------------------------------------------------------
def cadastro_aberto() -> bool:
    return (os.getenv("CADASTRO_ABERTO") or "").strip().lower() in ("1", "true", "sim", "yes", "on")


def admin_email_configurado() -> Optional[str]:
    return (os.getenv("ADMIN_EMAIL") or "").strip().lower() or None


def precisa_configurar_admin(db_path=None) -> bool:
    return db.contar_usuarios(db_path=db_path) == 0


# --- Contas -----------------------------------------------------------------
def _usuario_publico(u: dict) -> dict:
    return {k: u[k] for k in ("id", "email", "nome", "papel")}


def cadastrar_usuario(email: str, nome: str, senha: str, papel: str = "responsavel", db_path=None) -> int:
    try:
        email_ok = normalizar_email(email)
    except ValueError as exc:
        raise ErroAutenticacao(str(exc)) from None
    if not email_ok:
        raise ErroAutenticacao("Informe o e-mail.")
    if not (nome or "").strip():
        raise ErroAutenticacao("Informe o nome.")
    erros = validar_senha(senha)
    if erros:
        raise ErroAutenticacao(" ".join(erros))
    try:
        return db.criar_usuario(email_ok, nome, gerar_hash(senha), papel, db_path=db_path)
    except db.UsuarioJaExiste as exc:
        raise ErroAutenticacao(str(exc)) from None


def criar_admin_inicial(email: str, nome: str, senha: str, db_path=None) -> dict:
    """Só funciona enquanto não existir nenhuma conta."""
    if not precisa_configurar_admin(db_path):
        raise ErroAutenticacao("O administrador já foi configurado.")
    esperado = admin_email_configurado()
    if esperado and (email or "").strip().lower() != esperado:
        raise ErroAutenticacao("Este e-mail não está autorizado a criar a conta de administrador (veja ADMIN_EMAIL).")
    uid = cadastrar_usuario(email, nome, senha, "admin", db_path)
    # Perfis já existentes (ex.: migrados de versões sem login) passam a pertencer ao administrador.
    for p in db.listar_perfis(db_path):
        if p.get("dono_id") is None:
            db.atualizar_perfil(p["id"], dono_id=uid, db_path=db_path)
    return _usuario_publico(db.obter_usuario(uid, db_path))


def _bloqueado(email: str) -> int:
    """Segundos restantes de bloqueio (0 = liberado)."""
    agora = time.monotonic()
    with _trava:
        tentativas = [t for t in _falhas.get(email, []) if agora - t < BLOQUEIO_SEGUNDOS]
        _falhas[email] = tentativas
        if len(tentativas) >= MAX_FALHAS:
            return int(BLOQUEIO_SEGUNDOS - (agora - tentativas[0])) + 1
    return 0


def autenticar(email: str, senha: str, db_path=None) -> dict:
    """Retorna o usuário (id, email, nome, papel) ou lança ErroAutenticacao."""
    global _HASH_FICTICIO
    chave = (email or "").strip().lower()
    espera = _bloqueado(chave)
    if espera:
        raise ErroAutenticacao(f"Muitas tentativas. Tente novamente em {espera // 60 + 1} minuto(s).")
    usuario = db.obter_usuario_por_email(chave, db_path) if chave else None
    if usuario is None:
        _HASH_FICTICIO = _HASH_FICTICIO or gerar_hash("senha-ficticia-1")
        verificar_hash(senha or "", _HASH_FICTICIO)
        ok = False
    else:
        ok = verificar_hash(senha or "", usuario["senha_hash"])
    if not ok:
        with _trava:
            _falhas.setdefault(chave, []).append(time.monotonic())
        raise ErroAutenticacao("E-mail ou senha incorretos.")
    with _trava:
        _falhas.pop(chave, None)
    from services.vacina_service import agora_local

    db.atualizar_usuario(usuario["id"], ultimo_login=agora_local().isoformat(timespec="seconds"), db_path=db_path)
    return _usuario_publico(usuario)


def trocar_senha(usuario_id: int, senha_atual: str, nova: str, db_path=None) -> None:
    usuario = db.obter_usuario(usuario_id, db_path)
    if not usuario or not verificar_hash(senha_atual, usuario["senha_hash"]):
        raise ErroAutenticacao("Senha atual incorreta.")
    definir_senha(usuario_id, nova, db_path)


def definir_senha(usuario_id: int, nova: str, db_path=None) -> None:
    erros = validar_senha(nova)
    if erros:
        raise ErroAutenticacao(" ".join(erros))
    db.atualizar_usuario(usuario_id, senha_hash=gerar_hash(nova), db_path=db_path)


def recarregar(usuario_id: int, db_path=None) -> Optional[dict]:
    """Relê a conta do banco (papel pode ter mudado; conta pode ter sido excluída)."""
    u = db.obter_usuario(usuario_id, db_path)
    return _usuario_publico(u) if u else None


# --- Acesso a perfis --------------------------------------------------------
def eh_admin(usuario: Optional[dict]) -> bool:
    return bool(usuario) and usuario.get("papel") == "admin"


def perfis_do_usuario(usuario: dict, db_path=None) -> list[dict]:
    if eh_admin(usuario):
        return db.listar_perfis(db_path)
    return db.listar_perfis(db_path, dono_id=usuario["id"])


def pode_acessar_perfil(usuario: dict, perfil: Optional[dict]) -> bool:
    return bool(perfil) and (eh_admin(usuario) or perfil.get("dono_id") == usuario.get("id"))
