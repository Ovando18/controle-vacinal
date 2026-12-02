"""Notificadores desacoplados: WhatsApp (Evolution API / Twilio / Meta Cloud API) e E-mail (SMTP).

Todos iniciam em MODO SIMULAÇÃO (dry-run) por padrão: nada é enviado, a
mensagem é apenas registrada em log. Para envio real, defina
``ALERTAS_DRY_RUN=false`` no ``.env`` e preencha as credenciais do provedor.

Uso:
    notifs = criar_notificadores()          # lê o .env
    notifs["WhatsApp"].enviar("11987654321", "assunto", "texto")
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Optional

from services.validacao import whatsapp_e164

try:  # python-dotenv é opcional em tempo de execução
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

logger = logging.getLogger(__name__)

CANAL_WHATSAPP = "WhatsApp"
CANAL_EMAIL = "E-mail"
PROVEDORES_WHATSAPP = ("evolution", "twilio", "meta")


def _env_bool(nome: str, padrao: bool) -> bool:
    valor = os.getenv(nome)
    if valor is None or valor.strip() == "":
        return padrao
    return valor.strip().lower() in ("1", "true", "sim", "yes", "on")


def dry_run_padrao() -> bool:
    """Simulação ligada, a menos que ALERTAS_DRY_RUN=false."""
    return _env_bool("ALERTAS_DRY_RUN", True)


def mascarar(destinatario: str) -> str:
    """'11987654321' -> '*******4321'; 'ana@x.com' -> 'a**@x.com' (para logs)."""
    d = destinatario or ""
    if "@" in d:
        usuario, dominio = d.split("@", 1)
        return (usuario[:1] + "*" * max(len(usuario) - 1, 2)) + "@" + dominio
    return "*" * max(len(d) - 4, 0) + d[-4:]


@dataclass
class ResultadoEnvio:
    sucesso: bool
    simulado: bool
    canal: str
    destinatario: str
    detalhe: str = ""

    @property
    def resultado(self) -> str:
        if not self.sucesso:
            return "erro"
        return "simulado" if self.simulado else "enviado"


class Notificador(ABC):
    canal: str = ""

    def __init__(self, dry_run: Optional[bool] = None):
        self.dry_run = dry_run_padrao() if dry_run is None else dry_run

    @property
    def modo(self) -> str:
        return "dry-run" if self.dry_run else "real"

    def enviar(self, destinatario: str, assunto: str, mensagem: str) -> ResultadoEnvio:
        if not destinatario:
            return ResultadoEnvio(False, self.dry_run, self.canal, "", "Destinatário não informado")
        if self.dry_run:
            logger.info("[DRY-RUN][%s] para=%s assunto=%s\n%s", self.canal, mascarar(destinatario), assunto, mensagem)
            return ResultadoEnvio(True, True, self.canal, destinatario, "Simulação: nenhuma mensagem foi enviada")
        try:
            detalhe = self._enviar_real(destinatario, assunto, mensagem)
            return ResultadoEnvio(True, False, self.canal, destinatario, detalhe or "OK")
        except Exception as exc:  # noqa: BLE001 — erro deve virar log, não derrubar a rotina
            logger.error("Falha ao enviar via %s para %s: %s", self.canal, mascarar(destinatario), exc)
            return ResultadoEnvio(False, False, self.canal, destinatario, f"{type(exc).__name__}: {exc}")

    @abstractmethod
    def _enviar_real(self, destinatario: str, assunto: str, mensagem: str) -> str: ...

    @abstractmethod
    def configurado(self) -> tuple[bool, list[str]]:
        """(está_configurado, variáveis_faltando) — usado pela UI sem expor valores."""


# --- WhatsApp ---------------------------------------------------------------
@dataclass
class ConfigWhatsApp:
    provedor: str = "evolution"
    # Evolution API
    evolution_url: str = ""
    evolution_instance: str = ""
    evolution_apikey: str = ""
    # Twilio
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from: str = ""  # ex.: +14155238886
    # Meta Cloud API
    meta_token: str = ""
    meta_phone_number_id: str = ""
    meta_api_version: str = "v21.0"
    timeout: int = 15

    @classmethod
    def do_ambiente(cls) -> "ConfigWhatsApp":
        e = os.getenv
        return cls(
            provedor=(e("WHATSAPP_PROVIDER") or "evolution").strip().lower(),
            evolution_url=(e("EVOLUTION_API_URL") or "").rstrip("/"),
            evolution_instance=e("EVOLUTION_INSTANCE") or "",
            evolution_apikey=e("EVOLUTION_API_KEY") or "",
            twilio_account_sid=e("TWILIO_ACCOUNT_SID") or "",
            twilio_auth_token=e("TWILIO_AUTH_TOKEN") or "",
            twilio_from=e("TWILIO_WHATSAPP_FROM") or "",
            meta_token=e("META_WHATSAPP_TOKEN") or "",
            meta_phone_number_id=e("META_PHONE_NUMBER_ID") or "",
            meta_api_version=e("META_API_VERSION") or "v21.0",
            timeout=int(e("NOTIFIER_TIMEOUT") or 15),
        )

    def requeridos(self) -> dict[str, str]:
        return {
            "evolution": {
                "EVOLUTION_API_URL": self.evolution_url,
                "EVOLUTION_INSTANCE": self.evolution_instance,
                "EVOLUTION_API_KEY": self.evolution_apikey,
            },
            "twilio": {
                "TWILIO_ACCOUNT_SID": self.twilio_account_sid,
                "TWILIO_AUTH_TOKEN": self.twilio_auth_token,
                "TWILIO_WHATSAPP_FROM": self.twilio_from,
            },
            "meta": {
                "META_WHATSAPP_TOKEN": self.meta_token,
                "META_PHONE_NUMBER_ID": self.meta_phone_number_id,
            },
        }.get(self.provedor, {})


class WhatsAppNotifier(Notificador):
    canal = CANAL_WHATSAPP

    def __init__(self, config: Optional[ConfigWhatsApp] = None, dry_run: Optional[bool] = None, session=None):
        super().__init__(dry_run)
        self.config = config or ConfigWhatsApp.do_ambiente()
        if self.config.provedor not in PROVEDORES_WHATSAPP:
            raise ValueError(f"WHATSAPP_PROVIDER inválido: {self.config.provedor}. Use {PROVEDORES_WHATSAPP}.")
        self._session = session

    @property
    def session(self):
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def configurado(self) -> tuple[bool, list[str]]:
        faltando = [k for k, v in self.config.requeridos().items() if not v]
        return (not faltando, faltando)

    def _enviar_real(self, destinatario: str, assunto: str, mensagem: str) -> str:
        ok, faltando = self.configurado()
        if not ok:
            raise RuntimeError(f"Configuração incompleta para '{self.config.provedor}': {', '.join(faltando)}")
        numero = whatsapp_e164(destinatario)
        envio = {"evolution": self._evolution, "twilio": self._twilio, "meta": self._meta}[self.config.provedor]
        return envio(numero, mensagem)

    def _checar(self, resp) -> str:
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        return f"HTTP {resp.status_code}"

    def _evolution(self, numero: str, mensagem: str) -> str:
        c = self.config
        resp = self.session.post(
            f"{c.evolution_url}/message/sendText/{c.evolution_instance}",
            headers={"apikey": c.evolution_apikey, "Content-Type": "application/json"},
            json={"number": numero, "text": mensagem},
            timeout=c.timeout,
        )
        return "Evolution API: " + self._checar(resp)

    def _twilio(self, numero: str, mensagem: str) -> str:
        c = self.config
        remetente = c.twilio_from if c.twilio_from.startswith("whatsapp:") else f"whatsapp:{c.twilio_from}"
        resp = self.session.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{c.twilio_account_sid}/Messages.json",
            auth=(c.twilio_account_sid, c.twilio_auth_token),
            data={"From": remetente, "To": f"whatsapp:+{numero}", "Body": mensagem},
            timeout=c.timeout,
        )
        return "Twilio: " + self._checar(resp)

    def _meta(self, numero: str, mensagem: str) -> str:
        # Observação: fora da janela de 24h de conversa, a Meta exige mensagem de
        # TEMPLATE aprovado. Este envio de texto livre serve para testes/sandbox.
        c = self.config
        resp = self.session.post(
            f"https://graph.facebook.com/{c.meta_api_version}/{c.meta_phone_number_id}/messages",
            headers={"Authorization": f"Bearer {c.meta_token}"},
            json={"messaging_product": "whatsapp", "to": numero, "type": "text",
                  "text": {"preview_url": False, "body": mensagem}},
            timeout=c.timeout,
        )
        return "Meta Cloud API: " + self._checar(resp)


# --- E-mail -----------------------------------------------------------------
@dataclass
class ConfigEmail:
    host: str = ""
    port: int = 587
    usuario: str = ""
    senha: str = field(default="", repr=False)
    remetente: str = ""
    usar_starttls: bool = True
    usar_ssl: bool = False
    timeout: int = 15

    @classmethod
    def do_ambiente(cls) -> "ConfigEmail":
        e = os.getenv
        return cls(
            host=e("SMTP_HOST") or "",
            port=int(e("SMTP_PORT") or 587),
            usuario=e("SMTP_USER") or "",
            senha=e("SMTP_PASSWORD") or "",
            remetente=e("SMTP_FROM") or e("SMTP_USER") or "",
            usar_starttls=_env_bool("SMTP_STARTTLS", True),
            usar_ssl=_env_bool("SMTP_SSL", False),
            timeout=int(e("NOTIFIER_TIMEOUT") or 15),
        )


class EmailNotifier(Notificador):
    canal = CANAL_EMAIL

    def __init__(self, config: Optional[ConfigEmail] = None, dry_run: Optional[bool] = None):
        super().__init__(dry_run)
        self.config = config or ConfigEmail.do_ambiente()

    def configurado(self) -> tuple[bool, list[str]]:
        c = self.config
        faltando = [k for k, v in {"SMTP_HOST": c.host, "SMTP_FROM / SMTP_USER": c.remetente}.items() if not v]
        return (not faltando, faltando)

    def _enviar_real(self, destinatario: str, assunto: str, mensagem: str) -> str:
        ok, faltando = self.configurado()
        if not ok:
            raise RuntimeError(f"Configuração SMTP incompleta: {', '.join(faltando)}")
        c = self.config
        msg = EmailMessage()
        msg["Subject"] = assunto
        msg["From"] = c.remetente
        msg["To"] = destinatario
        msg.set_content(mensagem)

        contexto = ssl.create_default_context()
        if c.usar_ssl:
            servidor = smtplib.SMTP_SSL(c.host, c.port, timeout=c.timeout, context=contexto)
        else:
            servidor = smtplib.SMTP(c.host, c.port, timeout=c.timeout)
        with servidor:
            if c.usar_starttls and not c.usar_ssl:
                servidor.starttls(context=contexto)
            if c.usuario:
                servidor.login(c.usuario, c.senha)
            servidor.send_message(msg)
        return f"SMTP {c.host}:{c.port}"


# --- Fábrica ----------------------------------------------------------------
def criar_notificadores(dry_run: Optional[bool] = None) -> dict[str, Notificador]:
    """Cria os notificadores a partir do ambiente (.env)."""
    return {
        CANAL_WHATSAPP: WhatsAppNotifier(dry_run=dry_run),
        CANAL_EMAIL: EmailNotifier(dry_run=dry_run),
    }
