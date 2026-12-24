"""Ferramentas do Jarvis: email pelo Gmail (rascunho, código falado e envio)."""

from __future__ import annotations

import asyncio
import difflib
import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from livekit.agents import RunContext, function_tool

from jarvis.core.confirmation import (
    confirmation_phrase,
    new_code,
    normalize_code,
    spoken_digits,
    voice_refusal,
    wait_for_user_confirmation,
)
from jarvis.core.hud import show_card, tool_status
from jarvis.core.settings import Settings
from jarvis.tools.common import (
    PENDING_EMAIL_KEY,
    _get_session_state,
    _truncate,
    _validate_email_address,
    assemble_email_address,
    spell_email_address,
)

logger = logging.getLogger("jarvis-tools")

def build_email_tools(settings: Settings) -> list[Any]:
    def _closest_allowed(address: str) -> str | None:
        """The authorized address the transcriber probably meant ("zavarise" -> "zavarize")."""
        matches = difflib.get_close_matches(address, settings.effective_allowed_emails, n=1, cutoff=0.8)
        return matches[0] if matches else None

    def _validate_recipient_policy(to_email: str, cc_email: str | None) -> None:
        allowed = set(settings.effective_allowed_emails)
        recipients = [to_email]
        if cc_email:
            recipients.append(cc_email)

        blocked = [email for email in recipients if email not in allowed]
        if blocked:
            blocked_list = ", ".join(blocked)
            hints = [
                f" Você quis dizer {suggestion}? Confirme com o usuário antes de rascunhar de novo."
                for suggestion in (_closest_allowed(email) for email in blocked)
                if suggestion
            ]
            raise PermissionError(
                "Envio bloqueado: destinatário fora da política permitida "
                f"({blocked_list})." + "".join(hints)
            )

    @function_tool()
    async def check_email_address(
        context: RunContext,
        spoken_address: str,
    ) -> str:
        """Assemble an email address the user dictated and check it before drafting.

        Call it whenever the address was spoken ("gabriel m silva arroba gmail ponto com").
        Read the assembled address back to the user and only call draft_email after they
        confirm it.

        Args:
            spoken_address: Exactly what the user said for the address.
        """
        address = assemble_email_address(spoken_address)
        if not address:
            return (
                f"Não consegui montar um email válido a partir de '{_truncate(spoken_address, 80)}'. "
                "Peça para o usuário soletrar o endereço dizendo 'arroba' e 'ponto'."
            )

        allowed = address in settings.effective_allowed_emails
        suggestion = None if allowed else _closest_allowed(address)
        await show_card(
            "email",
            {"status": "address", "to": address, "allowed": allowed, "suggestion": suggestion},
        )
        lines = [f"Endereço montado: {address}", f"Para ler em voz alta: {spell_email_address(address)}"]
        if allowed:
            lines.append(
                "Está na lista de destinatários autorizados. Confirme o endereço com o usuário "
                "e só então chame draft_email."
            )
        elif suggestion:
            lines.append(
                f"Não está na lista autorizada. O autorizado mais parecido é {suggestion} "
                f"({spell_email_address(suggestion)}): pergunte se é esse e use o que o usuário confirmar."
            )
        else:
            lines.append(
                "Não está na lista de destinatários autorizados (JARVIS_ALLOWED_EMAILS): "
                "um email para ele seria bloqueado."
            )
        return "\n".join(lines)

    def _send_pending_email(payload: dict[str, Any]) -> None:
        msg = MIMEMultipart()
        msg["From"] = settings.gmail_user or ""
        msg["To"] = payload["to_email"]
        msg["Subject"] = payload["subject"]

        recipients = [payload["to_email"]]
        if payload.get("cc_email"):
            msg["Cc"] = payload["cc_email"]
            recipients.append(payload["cc_email"])

        msg.attach(MIMEText(payload["message"], "plain"))

        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
            server.starttls()
            server.login(settings.gmail_user, settings.gmail_app_password)
            server.sendmail(settings.gmail_user, recipients, msg.as_string())

    @function_tool()
    async def draft_email(
        context: RunContext,
        to_email: str,
        subject: str,
        message: str,
        cc_email: str | None = None,
    ) -> str:
        """Prepare an email draft and require explicit user confirmation before sending.

        After it, tell the user the confirmation code digit by digit, say it is also on
        the HUD email panel, and explain that to send they must say "confirmar" + the code.

        Args:
            to_email: Recipient address (a dictated one is assembled; confirm it first with
                check_email_address).
            subject: Email subject.
            message: Email body.
            cc_email: Optional CC address.
        """
        try:
            normalized_to = _validate_email_address(to_email, "to_email")
            normalized_cc = (
                _validate_email_address(cc_email, "cc_email")
                if cc_email
                else None
            )
            trimmed_subject = subject.strip()
            trimmed_message = message.strip()

            if not trimmed_subject:
                return "Não foi possível criar o rascunho: o assunto está vazio."
            if not trimmed_message:
                return "Não foi possível criar o rascunho: a mensagem está vazia."

            _validate_recipient_policy(normalized_to, normalized_cc)

            code = new_code()
            state = _get_session_state(context)
            state[PENDING_EMAIL_KEY] = {
                "code": code,
                "to_email": normalized_to,
                "cc_email": normalized_cc,
                "subject": trimmed_subject,
                "message": trimmed_message,
            }

            preview_lines = [
                "Rascunho pronto (ainda NÃO enviado).",
                f"Para: {normalized_to}",
            ]
            if normalized_cc:
                preview_lines.append(f"CC: {normalized_cc}")
            preview_lines.extend(
                [
                    f"Assunto: {trimmed_subject}",
                    f"Mensagem: {_truncate(trimmed_message, limit=240)}",
                    f"Código de confirmação: {code} (fale dígito por dígito: {spoken_digits(code)}).",
                    "O código também aparece no painel de email do HUD.",
                    f"Para enviar, o usuário precisa dizer: {confirmation_phrase('email', code)}. "
                    "'Pode ir', 'manda' ou 'sim' não enviam: nesse caso repita o código e a frase.",
                ]
            )
            await show_card(
                "email",
                {
                    "status": "draft",
                    "to": normalized_to,
                    "cc": normalized_cc,
                    "subject": trimmed_subject,
                    "preview": _truncate(trimmed_message, limit=400),
                    "code": code,
                },
            )
            logger.info("Rascunho de email criado para '%s'.", normalized_to)
            return "\n".join(preview_lines)
        except PermissionError as exc:
            logger.warning("Tentativa bloqueada de criar rascunho de email.")
            return str(exc)
        except ValueError as exc:
            logger.warning("Email rejeitado por validação: %s", exc)
            return f"Não foi possível criar o rascunho: {exc}"
        except Exception:
            logger.exception("Erro inesperado ao criar rascunho de email.")
            return "Ocorreu um erro ao criar o rascunho de email."

    @function_tool()
    async def confirm_email_send(
        context: RunContext,
        code: str,
    ) -> str:
        """Send the last drafted email only after explicit user confirmation.

        Call it only when the user's latest words were "confirmar" followed by the code.

        Args:
            code: The 6-digit confirmation code the user said.
        """
        state = _get_session_state(context)
        pending = state.get(PENDING_EMAIL_KEY)
        if not pending:
            return "Não há nenhum email pendente para envio."

        expected_code = pending.get("code")
        if normalize_code(code) != expected_code:
            logger.warning("Confirmação de email rejeitada por código inválido.")
            return "Código de confirmação inválido. O email não foi enviado."

        confirmed, _ = await wait_for_user_confirmation(context, "email", expected_code)
        if not confirmed:
            if refused := voice_refusal(context):
                return refused
            logger.warning("Confirmação de email rejeitada: a última fala não tinha a frase com o código.")
            return (
                "Envio bloqueado: a última fala do usuário não foi a confirmação com o código. "
                f"Repita o código ({spoken_digits(expected_code)}) e peça para ele dizer: "
                f"{confirmation_phrase('email', expected_code)}."
            )

        try:
            await tool_status("confirm_email_send", "running", pending["to_email"])
            await asyncio.to_thread(_send_pending_email, pending)
            state[PENDING_EMAIL_KEY] = None
            await show_card(
                "email",
                {
                    "status": "sent",
                    "to": pending["to_email"],
                    "cc": pending.get("cc_email"),
                    "subject": pending["subject"],
                },
            )
            await tool_status("confirm_email_send", "done", pending["to_email"])
            logger.info("Email enviado para '%s'.", pending["to_email"])
            return f"Email enviado com sucesso para {pending['to_email']}."
        except smtplib.SMTPAuthenticationError:
            logger.exception("Falha de autenticação ao enviar email.")
            await tool_status("confirm_email_send", "error", "autenticação")
            return (
                "Falha ao enviar email: erro de autenticação. "
                "Verifique as credenciais configuradas."
            )
        except smtplib.SMTPException as exc:
            logger.exception("Falha SMTP ao enviar email.")
            await tool_status("confirm_email_send", "error", "SMTP")
            return f"Falha ao enviar email: erro SMTP - {exc}"
        except Exception:
            logger.exception("Erro inesperado ao enviar email.")
            await tool_status("confirm_email_send", "error")
            return "Ocorreu um erro ao enviar o email."

    @function_tool()
    async def cancel_pending_email(
        context: RunContext,
    ) -> str:
        """Cancel the current pending email draft."""
        state = _get_session_state(context)
        pending = state.get(PENDING_EMAIL_KEY)
        if not pending:
            return "Não há nenhum email pendente para cancelar."

        state[PENDING_EMAIL_KEY] = None
        await show_card(
            "email",
            {"status": "cancelled", "to": pending["to_email"], "subject": pending["subject"]},
        )
        logger.info("Rascunho de email cancelado.")
        return "Rascunho de email cancelado com sucesso."

    return [check_email_address, draft_email, confirm_email_send, cancel_pending_email]
