"""Tests for corrections applied to a finished transcript."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock

import pytest

from bot import transcript_corrections as corrections
from bot.handlers import transcript_prompt_handlers as handlers
from bot.services import transcription_service as service
from bot.session_store import PendingTranscriptPrompt
from bot.transcript_corrections import Edit, apply_edits
from bot.transcription_providers import ChatReply
from tests.telegram_callbacks_support import _attach_runtime, _make_context, _make_update


def _reply(edits, note="", finish_reason="stop"):
    return ChatReply(text=json.dumps({"edits": edits, "note": note}), finish_reason=finish_reason, cost=0.01)


# --- applying edits -----------------------------------------------------------


def test_global_edit_changes_whole_words_only():
    text, applied, rejected = apply_edits("Akme i Akmeizm. Akme!", [Edit("Akme", "Acme", True)])

    assert text == "Acme i Akmeizm. Acme!"
    assert applied[0].count == 2
    assert rejected == ()


def test_single_edit_is_rejected_when_the_place_is_ambiguous_or_missing():
    edits = [Edit("tak", "nie", False), Edit("brak", "x", False)]

    text, applied, rejected = apply_edits("tak, tak", edits)

    assert text == "tak, tak"
    assert applied == ()
    assert rejected == tuple(edits)


def test_edits_do_not_feed_each_other_and_specific_ones_win():
    text, _applied, _rejected = apply_edits(
        "Jan zna Ewę. Jan milczy.",
        [Edit("Jan", "Ewa", True), Edit("Ewę", "Jana", True), Edit("Jan milczy", "Jan mówi", False)],
    )

    assert text == "Ewa zna Jana. Jan mówi."


def test_deletion_leaves_clean_spacing():
    text, _applied, _rejected = apply_edits(
        "No yyy tak, yyy. Yyy dobrze", [Edit("yyy", "", True), Edit("Yyy", "", True)],
    )

    assert text == "No tak,. dobrze"


def test_space_in_find_does_not_reach_over_a_line_break():
    text, applied, _rejected = apply_edits("Ala ma\n\nkota", [Edit("ma kota", "x", True)])

    assert (text, applied) == ("Ala ma\n\nkota", ())


# --- model call -----------------------------------------------------------------


def test_correction_uses_sonnet_and_keeps_the_rest_word_for_word(monkeypatch):
    chat = Mock(return_value=_reply([{"find": "Akme", "replace": "Acme", "all": True}], "Nazwa pewna."))
    monkeypatch.setattr(corrections, "chat_completion", chat)

    result = corrections.correct_transcript("Akme rośnie, yyy, szybko.", "popraw nazwę", api_key="key")

    assert chat.call_args.kwargs["model"] == "anthropic/claude-sonnet-5.6"
    assert result.text == "Acme rośnie, yyy, szybko."
    summary = corrections.format_changes(result)
    assert "• Akme → Acme" in summary
    assert "Uwagi: Nazwa pewna." in summary


def test_cut_off_reply_is_reported_instead_of_half_applied(monkeypatch):
    monkeypatch.setattr(corrections, "chat_completion", Mock(return_value=_reply([], finish_reason="length")))

    with pytest.raises(corrections.CorrectionTooLarge):
        corrections.correct_transcript("tekst", "popraw", api_key="key")


@pytest.mark.parametrize("raw", ["not json", "[]", '{"edits": 1}'])
def test_unusable_reply_returns_none(monkeypatch, raw):
    monkeypatch.setattr(corrections, "chat_completion", Mock(return_value=ChatReply(raw, "stop", None)))

    assert corrections.correct_transcript("tekst", "popraw", api_key="key") is None


# --- saved file -----------------------------------------------------------------


def test_artifact_holds_the_complete_transcript_and_keeps_the_source(monkeypatch, tmp_path):
    source = tmp_path / "talk_transcript.md"
    source.write_text("# Talk\n\nAnna: Akme.\n\nJan: Tak.", encoding="utf-8")
    monkeypatch.setattr(corrections, "chat_completion", Mock(return_value=_reply(
        [{"find": "Akme", "replace": "Acme", "all": True}])))

    with ThreadPoolExecutor(1) as executor:
        result = asyncio.run(service.generate_corrected_transcript_artifact(
            transcript_path=str(source), prompt="popraw", sanitized_title="Talk",
            output_dir=str(tmp_path), executor=executor, api_key="key", artifact_id="ab12",
        ))

    assert result.corrected_path == str(tmp_path / "Talk_corrected_ab12.md")
    assert (tmp_path / "Talk_corrected_ab12.md").read_text(encoding="utf-8") == "# Talk\n\nAnna: Acme.\n\nJan: Tak."
    assert "Akme" in source.read_text(encoding="utf-8")


# --- Telegram flow ----------------------------------------------------------------


def _start(tmp_path):
    transcript = tmp_path / "talk_transcript.md"
    transcript.write_text("# Talk\n\nAkme rośnie.", encoding="utf-8")
    context = _make_context()
    runtime = _attach_runtime(context)
    runtime.config["OPENROUTER_API_KEY"] = "test-key"
    token = handlers.register_transcript_context(
        context, chat_id=10, requester_id=20, transcript_path=str(transcript), title="Talk",
    )
    return context, runtime, token


def _send_text(context, text):
    update = Mock()
    update.effective_chat.id = 10
    update.effective_user.id = 20
    update.message.text = text
    status = Mock()
    status.edit_text = AsyncMock()
    update.message.reply_text = AsyncMock(return_value=status)

    async def scenario():
        tasks = []
        context.application.create_task = lambda job, update=None: tasks.append(asyncio.ensure_future(job))
        assert await handlers.handle_pending_transcript_prompt(update, context)
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    return status


def _last_buttons(context):
    markup = context.bot.send_message.await_args.kwargs["reply_markup"]
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def _press_fix(context, token):
    update = _make_update(f"tr_fix_{token}", chat_id=10)
    update.effective_user.id = 20
    asyncio.run(handlers.handle_transcript_prompt_callback(update, context, f"tr_fix_{token}"))
    return update


def test_each_correction_sends_a_whole_file_and_builds_on_the_previous_one(tmp_path, monkeypatch):
    context, runtime, token = _start(tmp_path)
    monkeypatch.setattr(handlers, "check_rate_limit", lambda _user_id: True)
    sent = []

    async def keep_document(**kwargs):
        sent.append(kwargs["document"].read().decode("utf-8"))

    context.bot.send_document = AsyncMock(side_effect=keep_document)
    replies = [
        _reply([{"find": "Akme", "replace": "Acme", "all": True}]),
        _reply([{"find": "rośnie", "replace": "maleje", "all": False}]),
    ]
    monkeypatch.setattr(corrections, "chat_completion", Mock(side_effect=replies))

    _press_fix(context, token)
    assert runtime.session_store.get_field(10, "pending_transcript_prompt").kind == handlers.CORRECTION_KIND
    _send_text(context, "Acme, nie Akme")
    new_token = _last_buttons(context)[1].removeprefix("tr_fix_")
    assert new_token != token
    _press_fix(context, new_token)
    _send_text(context, "maleje, nie rośnie")

    assert sent == ["# Talk\n\nAcme rośnie.", "# Talk\n\nAcme maleje."]


def test_correction_without_changes_sends_no_file_and_offers_a_retry(tmp_path, monkeypatch):
    context, _runtime, token = _start(tmp_path)
    monkeypatch.setattr(handlers, "check_rate_limit", lambda _user_id: True)
    monkeypatch.setattr(corrections, "chat_completion", Mock(return_value=_reply([], "Brak błędów.")))

    _press_fix(context, token)
    _send_text(context, "popraw nazwy")

    context.bot.send_document.assert_not_awaited()
    assert f"tr_fix_{token}" in _last_buttons(context)


def test_too_many_changes_are_explained(tmp_path, monkeypatch):
    context, _runtime, token = _start(tmp_path)
    monkeypatch.setattr(handlers, "check_rate_limit", lambda _user_id: True)
    monkeypatch.setattr(corrections, "chat_completion", Mock(return_value=_reply([], finish_reason="length")))

    _press_fix(context, token)
    status = _send_text(context, "przepisz wszystko")

    assert "Podziel polecenie" in status.edit_text.await_args.args[0]


def test_cancelling_a_correction_clears_the_wait(tmp_path):
    context, runtime, token = _start(tmp_path)
    runtime.session_store.set_field(
        10, "pending_transcript_prompt", PendingTranscriptPrompt(token, 20, handlers.CORRECTION_KIND),
    )
    update = _make_update(f"tr_fix_cancel_{token}", chat_id=10)
    update.effective_user.id = 20

    asyncio.run(handlers.handle_transcript_prompt_callback(update, context, f"tr_fix_cancel_{token}"))

    assert runtime.session_store.get_field(10, "pending_transcript_prompt") is None
    assert "Anulowano poprawianie" in update.callback_query.edit_message_text.await_args.args[0]
