"""Follow-up actions for completed transcripts: corrections, custom prompts and speaker naming."""

from __future__ import annotations

import logging
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.downloader_validation import sanitize_filename
from bot.handlers.common_ui import escape_md, safe_edit_message, send_long_message
from bot.runtime import get_config_value_for, record_download_for
from bot.security_throttling import RATE_LIMIT_MESSAGE, check_rate_limit
from bot.services.transcription_service import (
    MISSING_AI_KEY_ADMIN_TEXT,
    generate_corrected_transcript_artifact,
    generate_custom_analysis_artifact,
    generate_speaker_labels_artifact,
    load_transcript_result,
)
from bot.session_context import (
    clear_session_context_value,
    get_session_context_value,
    set_session_context_value,
)
from bot.session_store import PendingTranscriptPrompt, TranscriptContext
from bot.speakers import has_multiple_speakers, load_speaker_parts, speaker_input_too_long
from bot.transcript_corrections import CorrectionTooLarge
from bot.transcription_limits import (
    CUSTOM_PROMPT_MAX_CHARS,
    SPEAKER_HINTS_MAX_CHARS,
    is_custom_analysis_input_too_long,
)

# PendingTranscriptPrompt.kind of a chat waiting for meeting participants.
SPEAKER_HINTS_KIND = "speakers"
# The same for a chat waiting for the changes to make in the transcript.
CORRECTION_KIND = "correction"

TRANSCRIPT_CONTEXT_TTL = timedelta(hours=24)
# Each speaker naming and each correction registers its new file too, so a few
# rounds must not push the original transcript (and its retry buttons) out.
MAX_TRANSCRIPT_CONTEXTS = 15

_CONTEXTS_FIELD = "transcript_contexts"
_CONTEXTS_LEGACY_KEY = "transcript_contexts"
_PENDING_FIELD = "pending_transcript_prompt"
_PENDING_LEGACY_KEY = "pending_transcript_prompt"
_executor = ThreadPoolExecutor(max_workers=2)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _context_is_current(item: TranscriptContext, now: datetime) -> bool:
    created_at = item.created_at
    if not isinstance(created_at, datetime):
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return now - created_at <= TRANSCRIPT_CONTEXT_TTL and os.path.exists(item.transcript_path)


def _get_contexts(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> dict[str, TranscriptContext]:
    stored = get_session_context_value(
        context,
        chat_id,
        _CONTEXTS_FIELD,
        legacy_key=_CONTEXTS_LEGACY_KEY,
        default={},
    )
    return dict(stored) if isinstance(stored, dict) else {}


def _store_contexts(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    contexts: dict[str, TranscriptContext],
) -> None:
    if contexts:
        set_session_context_value(
            context,
            chat_id,
            _CONTEXTS_FIELD,
            contexts,
            legacy_key=_CONTEXTS_LEGACY_KEY,
        )
        return
    clear_session_context_value(
        context,
        chat_id,
        _CONTEXTS_FIELD,
        legacy_key=_CONTEXTS_LEGACY_KEY,
    )


def _prune_contexts(
    contexts: dict[str, TranscriptContext],
    *,
    now: datetime | None = None,
) -> dict[str, TranscriptContext]:
    current_time = now or _now_utc()
    current = {
        token: item
        for token, item in contexts.items()
        if isinstance(item, TranscriptContext) and _context_is_current(item, current_time)
    }

    def _created_timestamp(pair: tuple[str, TranscriptContext]) -> float:
        created_at = pair[1].created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return created_at.timestamp()

    ordered = sorted(current.items(), key=_created_timestamp, reverse=True)
    return dict(ordered[:MAX_TRANSCRIPT_CONTEXTS])


def register_transcript_context(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    requester_id: int,
    transcript_path: str,
    title: str,
) -> str | None:
    """Register one completed transcript and return its callback-safe token."""

    if not transcript_path or not os.path.exists(transcript_path):
        return None

    contexts = _prune_contexts(_get_contexts(context, chat_id))
    token = secrets.token_urlsafe(6)
    while token in contexts:
        token = secrets.token_urlsafe(6)

    contexts[token] = TranscriptContext(
        transcript_path=str(transcript_path),
        title=title,
        requester_id=requester_id,
        created_at=_now_utc(),
    )
    contexts = _prune_contexts(contexts)
    _store_contexts(context, chat_id, contexts)
    return token


def _transcript_has_speakers(transcript_path: str) -> bool:
    """True when Scribe heard at least two voices in this transcript."""

    return has_multiple_speakers(load_speaker_parts(transcript_path))


def _done_button(token: str) -> InlineKeyboardButton:
    """Button that ends the work on a transcript and any wait for text about it."""

    return InlineKeyboardButton("✅ Zakończ", callback_data=f"tr_done_{token}")


def _prompt_keyboard(token: str, *, repeat: bool = False, speakers: bool = False) -> InlineKeyboardMarkup:
    label = "✍️ Zadaj kolejne polecenie" if repeat else "✍️ Własne polecenie"
    rows = [
        [InlineKeyboardButton(label, callback_data=f"tr_prompt_{token}")],
        [InlineKeyboardButton("✏️ Popraw transkrypcję", callback_data=f"tr_fix_{token}")],
    ]
    if speakers:
        rows.append([
            InlineKeyboardButton("🗣 Rozpoznaj rozmówców", callback_data=f"tr_spk_auto_{token}"),
            InlineKeyboardButton("👥 Podaj uczestników", callback_data=f"tr_spk_hint_{token}"),
        ])
    rows.append([_done_button(token)])
    return InlineKeyboardMarkup(rows)


async def offer_custom_transcript_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    requester_id: int,
    transcript_path: str,
    title: str,
) -> str | None:
    """Register a transcript and send the custom-instruction action button."""

    token = register_transcript_context(
        context,
        chat_id=chat_id,
        requester_id=requester_id,
        transcript_path=transcript_path,
        title=title,
    )
    if token is None:
        return None

    speakers = _transcript_has_speakers(transcript_path)
    text = (
        "Co dalej z tą transkrypcją?\n\n"
        "✏️ Popraw transkrypcję — wprowadzę zmiany i odeślę cały poprawiony plik.\n"
        "✍️ Własne polecenie — odpowiem na pytanie albo przygotuję nowy tekst na jej podstawie."
    )
    if speakers:
        text += (
            "\n\nW nagraniu słychać kilka osób. Mogę spróbować je rozpoznać i podpisać, "
            "także na podstawie listy uczestników, którą podasz."
        )
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=_prompt_keyboard(token, speakers=speakers),
        )
    except Exception as exc:
        logging.warning("Could not send custom transcript prompt button: %s", exc)
    return token


def _find_context(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    token: str,
) -> TranscriptContext | None:
    contexts = _prune_contexts(_get_contexts(context, chat_id))
    _store_contexts(context, chat_id, contexts)
    return contexts.get(token)


def _offer_keyboard(context: ContextTypes.DEFAULT_TYPE, chat_id: int, token: str) -> InlineKeyboardMarkup:
    """Buttons for a transcript, with speaker naming when it is possible."""

    item = _find_context(context, chat_id, token)
    return _prompt_keyboard(token, speakers=item is not None and _transcript_has_speakers(item.transcript_path))


def _get_pending_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> PendingTranscriptPrompt | None:
    pending = get_session_context_value(
        context,
        chat_id,
        _PENDING_FIELD,
        legacy_key=_PENDING_LEGACY_KEY,
    )
    return pending if isinstance(pending, PendingTranscriptPrompt) else None


def _clear_pending_prompt(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    clear_session_context_value(
        context,
        chat_id,
        _PENDING_FIELD,
        legacy_key=_PENDING_LEGACY_KEY,
    )


async def handle_transcript_done_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    data: str,
) -> None:
    """Stop waiting for text about this transcript and remove its buttons.

    The transcript stays registered, so buttons on earlier messages keep working.
    """

    chat_id = update.effective_chat.id
    token = data.removeprefix("tr_done_")
    pending = _get_pending_prompt(context, chat_id)
    if (
        pending is not None
        and pending.transcript_token == token
        and pending.requester_id == update.effective_user.id
    ):
        _clear_pending_prompt(context, chat_id)
    await safe_edit_message(
        update.callback_query, "Zakończono pracę z tą transkrypcją. Możesz wysłać kolejny link lub plik.",
    )


async def handle_transcript_prompt_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    data: str,
) -> None:
    """Start or cancel collection of a custom transcript instruction."""

    query = update.callback_query
    chat_id = update.effective_chat.id
    requester_id = update.effective_user.id

    wants_correction = data.startswith("tr_fix_")
    prefix = "tr_fix_" if wants_correction else "tr_prompt_"
    if data.startswith(f"{prefix}cancel_"):
        token = data.removeprefix(f"{prefix}cancel_")
        pending = _get_pending_prompt(context, chat_id)
        if (
            pending is not None
            and pending.transcript_token == token
            and pending.requester_id == requester_id
        ):
            _clear_pending_prompt(context, chat_id)
            await safe_edit_message(
                query,
                "Anulowano poprawianie transkrypcji." if wants_correction else "Anulowano własne polecenie.",
                reply_markup=_offer_keyboard(context, chat_id, token),
            )
            return
        await safe_edit_message(query, "Ta prośba nie jest już aktywna.")
        return

    token = data.removeprefix(prefix)
    transcript_context = _find_context(context, chat_id, token)
    if transcript_context is None:
        await safe_edit_message(
            query,
            "Kontekst transkrypcji wygasł albo plik został już usunięty.",
        )
        return

    if transcript_context.requester_id != requester_id:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Tylko osoba, która utworzyła tę transkrypcję, może użyć tego przycisku.",
        )
        return

    # Only one text input may be pending per chat; see bot/handlers/trim_callbacks.py.
    clear_session_context_value(context, chat_id, "pending_trim", legacy_key="pending_trim")
    set_session_context_value(
        context,
        chat_id,
        _PENDING_FIELD,
        PendingTranscriptPrompt(
            transcript_token=token,
            requester_id=requester_id,
            kind=CORRECTION_KIND if wants_correction else "analysis",
        ),
        legacy_key=_PENDING_LEGACY_KEY,
    )
    cancel_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Anuluj", callback_data=f"{prefix}cancel_{token}"), _done_button(token)]]
    )
    if wants_correction:
        text = (
            "Napisz, co poprawić. Dostaniesz cały poprawiony plik i listę zmian, "
            "a reszta tekstu zostanie bez zmian.\n\n"
            "Przykład: „Firma nazywa się Acme, nie Akme. Popraw też inne błędnie zapisane nazwy firm”.\n\n"
            f"Maksymalna długość: {CUSTOM_PROMPT_MAX_CHARS} znaków."
        )
        if _transcript_has_speakers(transcript_context.transcript_path):
            text += (
                "\n\nJeśli chcesz podpisać rozmówców, zrób to przed poprawkami: "
                "podpisywanie korzysta z pierwotnego tekstu."
            )
        await safe_edit_message(query, text, reply_markup=cancel_markup)
        return
    await safe_edit_message(
        query,
        "Napisz, co mam zrobić z transkrypcją.\n\n"
        "Przykład: „Wypisz najważniejsze argumenty i oceń ich mocne oraz słabe strony”.\n\n"
        f"Maksymalna długość: {CUSTOM_PROMPT_MAX_CHARS} znaków.",
        reply_markup=cancel_markup,
    )


async def handle_pending_transcript_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """Consume pending text (instruction or participants) before normal URL/text handling."""

    chat_id = update.effective_chat.id
    requester_id = update.effective_user.id
    pending = _get_pending_prompt(context, chat_id)
    if pending is None or pending.requester_id != requester_id:
        return False

    wants_speakers = pending.kind == SPEAKER_HINTS_KIND
    prompt = (update.message.text or "").strip()
    if not prompt:
        await update.message.reply_text(
            "Lista uczestników nie może być pusta. Spróbuj ponownie."
            if wants_speakers
            else "Polecenie nie może być puste. Spróbuj ponownie."
        )
        return True
    max_chars = SPEAKER_HINTS_MAX_CHARS if wants_speakers else CUSTOM_PROMPT_MAX_CHARS
    if len(prompt) > max_chars:
        await update.message.reply_text(
            f"Lista uczestników jest za długa ({len(prompt)} znaków). "
            f"Maksymalna długość to {max_chars} znaków."
            if wants_speakers
            else f"Polecenie jest za długie ({len(prompt)} znaków). "
            f"Maksymalna długość to {max_chars} znaków."
        )
        return True
    if not check_rate_limit(requester_id):
        await update.message.reply_text(RATE_LIMIT_MESSAGE)
        return True

    _clear_pending_prompt(context, chat_id)
    transcript_context = _find_context(context, chat_id, pending.transcript_token)
    if transcript_context is None:
        await update.message.reply_text(
            "Kontekst transkrypcji wygasł albo plik został już usunięty."
        )
        return True

    api_key = get_config_value_for(context, "OPENROUTER_API_KEY", "")
    if not api_key:
        await update.message.reply_text(MISSING_AI_KEY_ADMIN_TEXT)
        return True

    if wants_speakers:
        status_message = await update.message.reply_text(
            "Rozpoznaję rozmówców na podstawie Twojej listy...\n"
            "To może potrwać do minuty."
        )

        async def edit_status(text, reply_markup):
            await status_message.edit_text(text, reply_markup=reply_markup)

        job = _run_speaker_labels(
            context,
            chat_id=chat_id,
            requester_id=requester_id,
            token=pending.transcript_token,
            transcript_context=transcript_context,
            hints=prompt,
            api_key=api_key,
            edit_status=edit_status,
        )
        await _schedule_job(
            context, update, job,
            status_message=status_message,
            failure_text="Nie udało się uruchomić rozpoznawania rozmówców. Spróbuj ponownie.",
            failure_markup=_prompt_keyboard(pending.transcript_token, speakers=True),
        )
        return True

    try:
        transcript_result = load_transcript_result(transcript_context.transcript_path)
    except OSError as exc:
        logging.error("Cannot load transcript for custom analysis: %s", exc)
        await update.message.reply_text(
            "Nie udało się odczytać transkrypcji. Plik mógł zostać już usunięty."
        )
        return True

    is_correction = pending.kind == CORRECTION_KIND
    transcript_text = transcript_result.display_text
    if is_custom_analysis_input_too_long(transcript_text, prompt):
        await update.message.reply_text(
            "Transkrypcja wraz z poleceniem jest zbyt długa dla analizy AI."
        )
        return True

    status_message = await update.message.reply_text(
        "Poprawiam transkrypcję...\nTo może potrwać kilka minut."
        if is_correction
        else "Wykonuję polecenie na transkrypcji...\nTo może potrwać kilka minut."
    )
    repeat_markup = _prompt_keyboard(
        pending.transcript_token,
        repeat=True,
        speakers=_transcript_has_speakers(transcript_context.transcript_path),
    )
    if is_correction:
        job = _run_correction(
            context,
            chat_id=chat_id,
            requester_id=requester_id,
            prompt=prompt,
            transcript_context=transcript_context,
            api_key=api_key,
            status_message=status_message,
            repeat_markup=repeat_markup,
        )
    else:
        job = _run_custom_analysis(
            context,
            chat_id=chat_id,
            requester_id=requester_id,
            prompt=prompt,
            transcript_context=transcript_context,
            transcript_text=transcript_text,
            api_key=api_key,
            status_message=status_message,
            repeat_markup=repeat_markup,
        )
    await _schedule_job(
        context, update, job,
        status_message=status_message,
        failure_text=(
            "Nie udało się uruchomić poprawiania. Spróbuj ponownie."
            if is_correction
            else "Nie udało się uruchomić analizy. Spróbuj ponownie."
        ),
        failure_markup=repeat_markup,
    )
    return True


async def _schedule_job(context, update, job, *, status_message, failure_text, failure_markup) -> None:
    """Run a model job as a PTB task; report on the status message if that fails."""

    try:
        # Non-blocking, like the trim job: the model call can take a minute and
        # must not hold up /stop or other chats. See bot/handlers/trim_callbacks.py.
        context.application.create_task(job, update=update)
    except Exception as exc:
        logging.error("Could not schedule transcript follow-up job: %s", exc)
        job.close()  # never started; closing avoids a "never awaited" warning
        try:
            await status_message.edit_text(failure_text, reply_markup=failure_markup)
        except Exception as edit_exc:
            logging.warning("Follow-up job status update failed: %s", edit_exc)


async def _run_custom_analysis(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    requester_id: int,
    prompt: str,
    transcript_context: TranscriptContext,
    transcript_text: str,
    api_key: str,
    status_message,
    repeat_markup: InlineKeyboardMarkup,
) -> None:
    """Generate the custom analysis and deliver it (runs as a background task)."""

    try:
        result = await generate_custom_analysis_artifact(
            transcript_text=transcript_text,
            prompt=prompt,
            title=transcript_context.title,
            sanitized_title=sanitize_filename(transcript_context.title),
            output_dir=os.path.dirname(transcript_context.transcript_path) or ".",
            executor=_executor,
            artifact_id=secrets.token_hex(4),
            api_key=api_key,
        )
        if result is None:
            await status_message.edit_text(
                "Nie udało się wykonać polecenia. Spróbuj ponownie.",
                reply_markup=repeat_markup,
            )
            return

        await send_long_message(
            context.bot,
            chat_id,
            result.analysis_text,
            header=f"*Własna analiza: {escape_md(transcript_context.title)}*\n\n",
        )
        with open(result.analysis_path, "rb") as file_obj:
            await context.bot.send_document(
                chat_id=chat_id,
                document=file_obj,
                filename=os.path.basename(result.analysis_path),
                caption=f"Własna analiza transkrypcji: {transcript_context.title}"[:200],
                read_timeout=60,
                write_timeout=60,
            )

        record_download_for(
            context,
            requester_id,
            transcript_context.title,
            "",
            "transcription_custom_prompt",
        )
        await status_message.edit_text("Polecenie wykonane, wynik jest poniżej.")
        # Below the answer: on the status message above it the buttons went unnoticed.
        await context.bot.send_message(
            chat_id=chat_id,
            text="Możesz zadać kolejne polecenie albo poprawić transkrypcję.",
            reply_markup=repeat_markup,
        )
    except Exception as exc:
        logging.exception("Custom transcript analysis delivery failed: %s", exc)
        await status_message.edit_text(
            "Wystąpił błąd podczas wykonywania polecenia. Spróbuj ponownie.",
            reply_markup=repeat_markup,
        )


async def _run_correction(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    requester_id: int,
    prompt: str,
    transcript_context: TranscriptContext,
    api_key: str,
    status_message,
    repeat_markup: InlineKeyboardMarkup,
) -> None:
    """Correct the transcript, send it whole and offer the next change on the new file."""

    title = transcript_context.title
    try:
        result = await generate_corrected_transcript_artifact(
            transcript_path=transcript_context.transcript_path,
            prompt=prompt,
            sanitized_title=sanitize_filename(title),
            output_dir=os.path.dirname(transcript_context.transcript_path) or ".",
            executor=_executor,
            artifact_id=secrets.token_hex(4),
            api_key=api_key,
        )
        if result is None:
            await status_message.edit_text(
                "Nie udało się poprawić transkrypcji. Spróbuj ponownie.",
                reply_markup=repeat_markup,
            )
            return

        # Plain text: transcript fragments may contain Markdown characters.
        await send_long_message(
            context.bot, chat_id, result.changes_text, header=f"Poprawki: {title}\n\n", parse_mode=None,
        )
        if result.corrected_path is None:
            await status_message.edit_text("Transkrypcja pozostała bez zmian, szczegóły są poniżej.")
            await context.bot.send_message(
                chat_id=chat_id,
                text="Możesz opisać poprawki inaczej.",
                reply_markup=repeat_markup,
            )
            return

        with open(result.corrected_path, "rb") as file_obj:
            await context.bot.send_document(
                chat_id=chat_id,
                document=file_obj,
                filename=os.path.basename(result.corrected_path),
                caption=f"Cała poprawiona transkrypcja: {title}"[:200],
                read_timeout=60,
                write_timeout=60,
            )
        record_download_for(context, requester_id, title, "", "transcription_correction")
        await status_message.edit_text("Transkrypcja poprawiona, plik jest poniżej.")
        token = register_transcript_context(
            context,
            chat_id=chat_id,
            requester_id=requester_id,
            transcript_path=result.corrected_path,
            title=title,
        )
        await context.bot.send_message(
            chat_id=chat_id,
            text="Kolejne poprawki i polecenia wykonam już na poprawionej wersji.",
            reply_markup=_prompt_keyboard(token, repeat=True) if token else repeat_markup,
        )
    except CorrectionTooLarge:
        await status_message.edit_text(
            "Zmian jest zbyt dużo na jeden raz, więc nic nie poprawiłem. "
            "Podziel polecenie na mniejsze, np. najpierw same nazwy firm.",
            reply_markup=repeat_markup,
        )
    except Exception as exc:
        logging.exception("Transcript correction delivery failed: %s", exc)
        await status_message.edit_text(
            "Wystąpił błąd podczas poprawiania transkrypcji. Spróbuj ponownie.",
            reply_markup=repeat_markup,
        )


async def handle_speaker_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    data: str,
) -> None:
    """Name speakers now (tr_spk_auto_), ask for participants (tr_spk_hint_) or cancel that."""

    query = update.callback_query
    chat_id = update.effective_chat.id
    requester_id = update.effective_user.id

    if data.startswith("tr_spk_cancel_"):
        token = data.removeprefix("tr_spk_cancel_")
        pending = _get_pending_prompt(context, chat_id)
        if (
            pending is not None
            and pending.kind == SPEAKER_HINTS_KIND
            and pending.transcript_token == token
            and pending.requester_id == requester_id
        ):
            _clear_pending_prompt(context, chat_id)
            await safe_edit_message(
                query,
                "Anulowano podawanie uczestników.",
                reply_markup=_prompt_keyboard(token, speakers=True),
            )
            return
        await safe_edit_message(query, "Ta prośba nie jest już aktywna.")
        return

    if data.startswith("tr_spk_hint_"):
        token, ask_for_hints = data.removeprefix("tr_spk_hint_"), True
    elif data.startswith("tr_spk_auto_"):
        token, ask_for_hints = data.removeprefix("tr_spk_auto_"), False
    else:
        await safe_edit_message(query, "Nieobsługiwana opcja.")
        return

    transcript_context = _find_context(context, chat_id, token)
    if transcript_context is None:
        await safe_edit_message(query, "Kontekst transkrypcji wygasł albo plik został już usunięty.")
        return
    if transcript_context.requester_id != requester_id:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Tylko osoba, która utworzyła tę transkrypcję, może użyć tego przycisku.",
        )
        return

    if ask_for_hints:
        # Only one text input may be pending per chat; see bot/handlers/trim_callbacks.py.
        clear_session_context_value(context, chat_id, "pending_trim", legacy_key="pending_trim")
        set_session_context_value(
            context,
            chat_id,
            _PENDING_FIELD,
            PendingTranscriptPrompt(transcript_token=token, requester_id=requester_id, kind=SPEAKER_HINTS_KIND),
            legacy_key=_PENDING_LEGACY_KEY,
        )
        await safe_edit_message(
            query,
            "Napisz, kto bierze udział w nagraniu: imiona i najlepiej role.\n\n"
            "Przykład: „Karolina – gość, Anna – prowadząca”.\n\n"
            "Dopasuję osoby tylko tam, gdzie wynika to z rozmowy, a resztę opiszę neutralnie.\n\n"
            f"Maksymalna długość: {SPEAKER_HINTS_MAX_CHARS} znaków.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Anuluj", callback_data=f"tr_spk_cancel_{token}"), _done_button(token)]]
            ),
        )
        return

    api_key = get_config_value_for(context, "OPENROUTER_API_KEY", "")
    if not api_key:
        await safe_edit_message(query, MISSING_AI_KEY_ADMIN_TEXT)
        return

    # A participant list still awaited from another button would otherwise
    # swallow the user's next message (e.g. a link).
    pending = _get_pending_prompt(context, chat_id)
    if pending is not None and pending.kind == SPEAKER_HINTS_KIND and pending.requester_id == requester_id:
        _clear_pending_prompt(context, chat_id)

    await safe_edit_message(query, "Rozpoznaję rozmówców...\nTo może potrwać do minuty.")

    async def edit_status(text, reply_markup):
        await safe_edit_message(query, text, reply_markup=reply_markup)

    # Awaited here: tr_spk_auto_ is a work callback, so the per-chat busy guard
    # and rate limit in bot/telegram_callbacks.py already cover it.
    await _run_speaker_labels(
        context,
        chat_id=chat_id,
        requester_id=requester_id,
        token=token,
        transcript_context=transcript_context,
        hints="",
        api_key=api_key,
        edit_status=edit_status,
    )


async def _run_speaker_labels(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    requester_id: int,
    token: str,
    transcript_context: TranscriptContext,
    hints: str,
    api_key: str,
    edit_status,
) -> None:
    """Name speakers with Sonnet, send the result and offer prompts on the labelled file."""

    retry_markup = _prompt_keyboard(token, speakers=True)
    try:
        parts = load_speaker_parts(transcript_context.transcript_path)
        if not has_multiple_speakers(parts):
            await edit_status("Brak danych o rozmówcach dla tej transkrypcji.", None)
            return
        if speaker_input_too_long(parts):
            await edit_status("Transkrypcja jest zbyt długa, żeby rozpoznać rozmówców.", retry_markup)
            return

        result = await generate_speaker_labels_artifact(
            transcript_path=transcript_context.transcript_path,
            title=transcript_context.title,
            sanitized_title=sanitize_filename(transcript_context.title),
            hints=hints,
            output_dir=os.path.dirname(transcript_context.transcript_path) or ".",
            executor=_executor,
            api_key=api_key,
            artifact_id=secrets.token_hex(4),
        )
        if result is None:
            await edit_status("Nie udało się rozpoznać rozmówców. Spróbuj ponownie.", retry_markup)
            return

        # Plain text: names and evidence come from the model and may contain Markdown characters.
        await send_long_message(
            context.bot,
            chat_id,
            result.summary_text,
            header=f"Rozmówcy: {transcript_context.title}\n\n",
            parse_mode=None,
        )
        with open(result.labeled_path, "rb") as file_obj:
            await context.bot.send_document(
                chat_id=chat_id,
                document=file_obj,
                filename=os.path.basename(result.labeled_path),
                caption=f"Transkrypcja z rozmówcami: {transcript_context.title}"[:200],
                read_timeout=60,
                write_timeout=60,
            )
        record_download_for(
            context,
            requester_id,
            transcript_context.title,
            "",
            "transcription_speakers",
        )
        await edit_status(
            "Rozmówcy zostali podpisani. Jeśli coś się nie zgadza, podaj uczestników i spróbuj ponownie.",
            retry_markup,
        )
        await offer_custom_transcript_prompt(
            context,
            chat_id=chat_id,
            requester_id=requester_id,
            transcript_path=result.labeled_path,
            title=f"{transcript_context.title} (z rozmówcami)",
        )
    except Exception as exc:
        logging.exception("Speaker naming delivery failed: %s", exc)
        try:
            await edit_status("Wystąpił błąd podczas rozpoznawania rozmówców. Spróbuj ponownie.", retry_markup)
        except Exception as edit_exc:
            logging.warning("Speaker naming status update failed: %s", edit_exc)
