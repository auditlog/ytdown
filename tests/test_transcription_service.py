"""Unit tests for bot.services.transcription_service."""

from pathlib import Path

from bot.services import transcription_service as ts


def test_load_transcript_result_strips_markdown_header(tmp_path):
    transcript = tmp_path / "sample_transcript.md"
    transcript.write_text("# Title\n\nLine one\nLine two\n", encoding="utf-8")

    result = ts.load_transcript_result(str(transcript))

    assert result.transcript_path == str(transcript)
    assert result.transcript_text.startswith("# Title")
    assert result.display_text == "Line one\nLine two\n"


def test_transcript_too_long_for_summary_delegates(monkeypatch):
    monkeypatch.setattr(ts, "is_text_too_long_for_summary", lambda text: text == "long")
    assert ts.transcript_too_long_for_summary("long") is True
    assert ts.transcript_too_long_for_summary("short") is False


async def _noop_status(_: str) -> None:
    return None


def test_run_transcription_with_progress_returns_transcript_path(monkeypatch, tmp_path):
    source = tmp_path / "audio.mp3"
    source.write_bytes(b"x")

    monkeypatch.setattr(
        ts,
        "transcribe_mp3_file",
        lambda source_path, output_dir, progress_callback, language=None, cancellation=None, known_people=(): (
            progress_callback("step 1"),
            str(tmp_path / "audio_transcript.md"),
        )[1],
    )

    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    result = asyncio.run(
        ts.run_transcription_with_progress(
            source_path=str(source),
            output_dir=str(tmp_path),
            executor=ThreadPoolExecutor(max_workers=1),
            status_callback=_noop_status,
        )
    )

    assert result == str(tmp_path / "audio_transcript.md")


def test_generate_summary_artifact_creates_markdown_file(monkeypatch, tmp_path):
    monkeypatch.setattr(ts, "generate_summary", lambda text, summary_type, api_key=None: "summary body")
    monkeypatch.setattr(ts, "get_api_key", lambda: "test-key")

    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    result = asyncio.run(
        ts.generate_summary_artifact(
            transcript_text="hello",
            summary_type=2,
            title="Sample",
            sanitized_title="Sample",
            output_dir=str(tmp_path),
            executor=ThreadPoolExecutor(max_workers=1),
        )
    )

    assert result is not None
    assert result.summary_text == "summary body"
    assert result.summary_type_name == "Szczegółowe podsumowanie"
    assert Path(result.summary_path).exists()
    assert "summary body" in Path(result.summary_path).read_text(encoding="utf-8")


def test_generate_custom_analysis_artifact_creates_markdown_file(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ts,
        "generate_custom_analysis",
        lambda text, prompt, api_key=None: f"result for {prompt}",
    )
    monkeypatch.setattr(ts, "get_api_key", lambda: "test-key")

    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    result = asyncio.run(
        ts.generate_custom_analysis_artifact(
            transcript_text="hello",
            prompt="list decisions",
            title="Sample",
            sanitized_title="Sample",
            output_dir=str(tmp_path),
            executor=ThreadPoolExecutor(max_workers=1),
            artifact_id="abc123",
        )
    )

    assert result is not None
    assert result.analysis_text == "result for list decisions"
    assert Path(result.analysis_path).name == "Sample_custom_analysis_abc123.md"
    assert "result for list decisions" in Path(result.analysis_path).read_text(encoding="utf-8")


def test_cleanup_transcription_artifacts_removes_source_and_chunks(tmp_path):
    source = tmp_path / "source.mp3"
    chunk = tmp_path / "Sample_part1_transcript.txt"
    keep = tmp_path / "Sample_transcript.md"
    source.write_bytes(b"x")
    chunk.write_text("chunk", encoding="utf-8")
    keep.write_text("keep", encoding="utf-8")

    ts.cleanup_transcription_artifacts(
        source_media_path=str(source),
        output_dir=str(tmp_path),
        transcript_prefix="Sample",
    )

    assert not source.exists()
    assert not chunk.exists()
    assert keep.exists()


def test_run_transcription_with_progress_survives_a_failed_status_edit(monkeypatch, tmp_path):
    import asyncio
    import time as time_module
    from concurrent.futures import ThreadPoolExecutor

    from telegram.error import RetryAfter

    source = tmp_path / "audio.mp3"
    source.write_bytes(b"x")

    def slow_pipeline(source_path, output_dir, progress_callback, language=None, cancellation=None, known_people=()):
        progress_callback("Transkrypcja części 1/2")
        time_module.sleep(2.5)  # long enough for the status loop to try an edit
        return str(tmp_path / "audio_transcript.md")

    monkeypatch.setattr(ts, "transcribe_mp3_file", slow_pipeline)

    async def flood_controlled(_text):
        raise RetryAfter(30)

    result = asyncio.run(ts.run_transcription_with_progress(
        source_path=str(source), output_dir=str(tmp_path),
        executor=ThreadPoolExecutor(max_workers=1), status_callback=flood_controlled,
    ))

    assert result == str(tmp_path / "audio_transcript.md")


def test_generate_speaker_labels_artifact_writes_named_transcript(monkeypatch, tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from bot import speakers
    from bot.transcription_providers import SpeakerTurn

    transcript = tmp_path / "talk_transcript.md"
    transcript.write_text("# Talk\n\nPytanie? Odpowiedź.", encoding="utf-8")
    speakers.save_speaker_parts(str(transcript), [speakers.SpeakerPart(part=1, turns=(
        SpeakerTurn(0, 0.0, 1.0, "Jak się czujesz, Karolino?"),
        SpeakerTurn(1, 1.0, 2.0, "Dobrze."),
    ))])
    identification = speakers.SpeakerIdentification(people=(
        speakers.IdentifiedPerson(("P1:S0",), None, "prowadząca", "medium", "Zadaje pytania."),
        speakers.IdentifiedPerson(("P1:S1",), "Karolina", None, "high", "Ktoś mówi do niej po imieniu."),
    ), unmatched_hints=())
    calls = {}

    def fake_identify(parts, hints, *, api_key, known_people=()):
        calls.update(parts=parts, hints=hints, api_key=api_key)
        return identification

    monkeypatch.setattr(ts, "identify_speakers", fake_identify)

    result = asyncio.run(ts.generate_speaker_labels_artifact(
        transcript_path=str(transcript),
        title="Talk",
        sanitized_title="Talk",
        hints="Karolina",
        output_dir=str(tmp_path),
        executor=ThreadPoolExecutor(max_workers=1),
        api_key="test-key",
        artifact_id="ab12",
    ))

    assert calls["hints"] == "Karolina"
    assert calls["api_key"] == "test-key"
    assert result.labeled_path == str(tmp_path / "Talk_speakers_ab12.md")
    content = Path(result.labeled_path).read_text(encoding="utf-8")
    assert content.startswith("# Talk – transkrypcja z rozmówcami\n")
    assert "Prowadząca: Jak się czujesz, Karolino?\n\nKarolina: Dobrze." in content
    assert "• Karolina (pewność: wysoka)" in result.summary_text


def test_generate_speaker_labels_artifact_returns_none_without_speaker_data(monkeypatch, tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    transcript = tmp_path / "talk_transcript.md"
    transcript.write_text("# Talk\n\nTekst.", encoding="utf-8")
    monkeypatch.setattr(ts, "identify_speakers", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))

    result = asyncio.run(ts.generate_speaker_labels_artifact(
        transcript_path=str(transcript), title="Talk", sanitized_title="Talk", hints="",
        output_dir=str(tmp_path), executor=ThreadPoolExecutor(max_workers=1), api_key="test-key",
    ))

    assert result is None


def test_names_from_the_description_reach_scribe_and_the_speaker_step(monkeypatch, tmp_path):
    """The names go to Scribe as key terms and to Sonnet as a suggestion."""

    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from bot import speakers, transcription_pipeline
    from bot.transcription_providers import SpeakerTurn, TranscribedPart

    source = tmp_path / "talk.mp3"
    source.write_bytes(b"x")
    seen = {}

    def fake_scribe(_path, _key, language=None, keyterms=()):
        seen["keyterms"] = keyterms
        return TranscribedPart(text="Dzień dobry.", turns=(SpeakerTurn(0, 0.0, 1.0, "Dzień dobry."),))

    def pipeline(*args, **kwargs):
        return transcription_pipeline.transcribe_mp3_file(
            *args, **kwargs, get_api_key_fn=lambda: "key", transcribe_audio_fn=fake_scribe,
        )

    monkeypatch.setattr(ts, "transcribe_mp3_file", pipeline)

    def fake_identify(_parts, _hints, **kwargs):
        seen["known_people"] = kwargs["known_people"]
        return speakers.SpeakerIdentification(people=(), unmatched_hints=())

    monkeypatch.setattr(ts, "identify_speakers", fake_identify)

    async def scenario():
        with ThreadPoolExecutor(1) as executor:
            transcript = await ts.run_transcription_with_progress(
                source_path=str(source), output_dir=str(tmp_path), executor=executor,
                status_callback=_noop_status, known_people=("Anna Nowak",),
            )
            await ts.generate_speaker_labels_artifact(
                transcript_path=transcript, title="Talk", sanitized_title="Talk", hints="",
                output_dir=str(tmp_path), executor=executor, api_key="key",
            )

    asyncio.run(scenario())

    assert seen == {"keyterms": ("Anna Nowak",), "known_people": ("Anna Nowak",)}
