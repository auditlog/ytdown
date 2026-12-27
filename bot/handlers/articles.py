"""Owner-only article links, saved HTML uploads and document delivery."""

import asyncio
import logging
import secrets
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.article_documents import write_docx, write_pdf
from bot.articles import HTML_LIMIT, fetch_medium, parse_article
from bot.config import DOWNLOAD_PATH
from bot.downloader_validation import sanitize_filename
from bot.jobs import JobDescriptor, job_registry
from bot.media.store import MediaError
from bot.runtime import get_authorized_user_ids_for, get_config_value_for
from bot.security_limits import TELEGRAM_UPLOAD_LIMIT_MB
from bot.security_policy import wyborcza_article_url
from bot.security_throttling import RATE_LIMIT_MESSAGE, check_rate_limit
from bot.session_context import (
    clear_session_context_value,
    get_session_context_value,
    set_session_context_value,
)
from bot.wyborcza import fetch_wyborcza

FIELD = "pending_article"
DENIED = "Eksport artykułów jest dostępny dla zalogowanego właściciela w prywatnym czacie."
FORMATS = {"docx": ("docx",), "pdf": ("pdf",), "both": ("docx", "pdf")}


def _owner(update, context):
    owner = str(get_config_value_for(context, "ADMIN_CHAT_ID", "")).strip()
    user_id = update.effective_user.id
    return (
        user_id > 0
        and owner == str(user_id)
        and update.effective_chat.type == "private"
        and update.effective_chat.id == user_id
        and user_id in get_authorized_user_ids_for(context)
    )


async def offer_article(update, context, *, url=None, file_id=None):
    if not _owner(update, context):
        await update.effective_message.reply_text(DENIED)
        return
    token = secrets.token_hex(6)
    pending = {"token": token, "url": url, "file_id": file_id, "expires": time.monotonic() + 900}
    set_session_context_value(context, update.effective_chat.id, FIELD, pending, legacy_key=FIELD)
    keyboard = [
        [
            InlineKeyboardButton(label, callback_data=f"article_{fmt}_{token}")
            for fmt, label in (("docx", "DOCX"), ("pdf", "PDF"), ("both", "DOCX + PDF"))
        ]
    ]
    prompt = (
        "Wybierz format artykułu." if url else "Wybierz format dla treści zapisanej w pliku HTML."
    )
    await update.effective_message.reply_text(prompt, reply_markup=InlineKeyboardMarkup(keyboard))


async def handle_html_upload(update, context):
    from bot.handlers.command_access import handle_pin
    from bot.services.auth_service import store_pending_action
    from bot.session_context import get_auth_state

    if await handle_pin(update, context):
        return
    doc = update.message.document
    if not doc.file_size or doc.file_size > HTML_LIMIT:
        await update.message.reply_text("Wyślij pojedynczy plik HTML o rozmiarze do 5 MiB.")
        return
    if update.effective_user.id not in get_authorized_user_ids_for(context):
        store_pending_action(
            get_auth_state(context, update.effective_chat.id),
            kind="article_html",
            payload=doc.file_id,
        )
        await update.message.reply_text("Podaj kod PIN, aby otworzyć artykuł.")
        return
    if not check_rate_limit(update.effective_user.id):
        await update.message.reply_text(RATE_LIMIT_MESSAGE)
        return
    await offer_article(update, context, file_id=doc.file_id)


async def export_article(update, context, data):
    msg = update.callback_query.message
    if not _owner(update, context):
        await msg.reply_text(DENIED)
        return
    chat_id = update.effective_chat.id
    pending = get_session_context_value(context, chat_id, FIELD, legacy_key=FIELD)
    _, fmt, token = data.split("_", 2) if data.count("_") == 2 else ("", "", "")
    if (
        fmt not in FORMATS
        or not pending
        or token != pending["token"]
        or time.monotonic() >= pending["expires"]
    ):
        await msg.reply_text("Ten wybór wygasł. Wyślij link lub plik ponownie.")
        return
    clear_session_context_value(context, chat_id, FIELD, legacy_key=FIELD)
    cancellation = job_registry.register(
        chat_id, JobDescriptor("", chat_id, "article", "Eksport artykułu", datetime.now())
    )
    delivered = []
    try:
        await update.callback_query.edit_message_text("Przygotowuję artykuł…")
        if pending["url"]:
            if wyborcza_article_url(pending["url"]):
                reader, setting = fetch_wyborcza, "ARTICLE_WYBORCZA_COOKIES_FILE"
            else:
                reader, setting = fetch_medium, "ARTICLE_MEDIUM_COOKIES_FILE"
            article = await asyncio.to_thread(
                reader, pending["url"], get_config_value_for(context, setting), cancellation
            )
        else:
            file = await context.bot.get_file(pending["file_id"])
            if not file.file_size or file.file_size > HTML_LIMIT:
                raise MediaError("Plik HTML przekracza limit lub ma nieznany rozmiar.")
            raw = bytes(await file.download_as_bytearray())
            article = await asyncio.to_thread(parse_article, raw)
        base = Path(DOWNLOAD_PATH) / str(chat_id)
        base.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=base, prefix="article_") as tmp:
            for ext in FORMATS[fmt]:
                if cancellation.event.is_set():
                    raise MediaError("Przerwano eksport artykułu.")
                path = Path(tmp) / ("article." + ext)
                writer = write_docx if ext == "docx" else write_pdf
                await asyncio.to_thread(writer, article, path, cancellation)
                if path.stat().st_size > TELEGRAM_UPLOAD_LIMIT_MB * 1024**2:
                    raise MediaError(f"Plik {ext.upper()} przekracza limit wysyłki.")
                if not _owner(update, context):
                    raise MediaError(DENIED)
                if cancellation.event.is_set():
                    raise MediaError("Przerwano eksport artykułu.")
                filename = (
                    sanitize_filename(article.title).encode("utf-8")[:180].decode("utf-8", "ignore")
                )
                with path.open("rb") as document:
                    await context.bot.send_document(
                        chat_id=chat_id,
                        document=document,
                        filename=f"{filename}.{ext}",
                        write_timeout=120,
                    )
                delivered.append(ext.upper())
        await update.callback_query.edit_message_text("Wysłano " + " i ".join(delivered) + ".")
    except Exception as exc:
        error = "Nie udało się ukończyć eksportu artykułu."
        if isinstance(exc, MediaError):
            error = str(exc)
        else:
            logging.warning("Article export failed: %s", type(exc).__name__)
        if delivered:
            error += " Wysłano już " + " i ".join(delivered) + "."
        await msg.reply_text(error)
    finally:
        job_registry.unregister(cancellation.job_id)
