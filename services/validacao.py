"""Validação e normalização de contatos (puro, reutilizável na API)."""
from __future__ import annotations

import re
from typing import Optional

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def somente_digitos(valor: Optional[str]) -> str:
    return re.sub(r"\D", "", valor or "")


def normalizar_whatsapp(valor: Optional[str]) -> Optional[str]:
    """Normaliza para DDD + número (10 ou 11 dígitos), sem o código do país.

    Aceita '(11) 98765-4321', '+55 11 98765-4321', '5511987654321'.
    Retorna None se vazio; lança ValueError se inválido.
    """
    dig = somente_digitos(valor)
    if not dig:
        return None
    if len(dig) in (12, 13) and dig.startswith("55"):
        dig = dig[2:]
    if len(dig) not in (10, 11) or dig[0] == "0":
        raise ValueError("WhatsApp deve ter DDD + número (10 ou 11 dígitos), ex.: (11) 98765-4321.")
    return dig


def whatsapp_e164(valor: str) -> str:
    """'11987654321' -> '5511987654321' (formato esperado pelas APIs)."""
    dig = somente_digitos(valor)
    return dig if dig.startswith("55") and len(dig) >= 12 else "55" + dig


def formatar_whatsapp(valor: Optional[str]) -> str:
    dig = somente_digitos(valor)
    if len(dig) == 11:
        return f"({dig[:2]}) {dig[2:7]}-{dig[7:]}"
    if len(dig) == 10:
        return f"({dig[:2]}) {dig[2:6]}-{dig[6:]}"
    return valor or ""


def normalizar_email(valor: Optional[str]) -> Optional[str]:
    v = (valor or "").strip().lower()
    if not v:
        return None
    if not _EMAIL_RE.match(v):
        raise ValueError("E-mail inválido.")
    return v
