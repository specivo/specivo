"""The project setting ``speech``: defaults all off, languages checked, a broken stored value reads as off."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from specivo.schemas.speech_jobs import SpeechProjectSettings
from specivo.services.speech.meeting_jobs import remote_allowed

pytestmark = pytest.mark.unit


def test_the_defaults_send_nothing() -> None:
    settings = SpeechProjectSettings.from_project_settings({})
    assert (settings.enabled, settings.allow_remote_vendors, settings.auto_transcribe) == (False, False, False)
    assert settings.language == "auto" and settings.playback_copy == "keep_original"


@pytest.mark.parametrize("language", ["en", "th", "auto", ["en", "th"], "pt-BR"])
def test_languages_that_are_accepted(language: str | list[str]) -> None:
    assert SpeechProjectSettings(language=language).language == language


@pytest.mark.parametrize("language", ["English", ["en"], ["en", "en"], ["en", "th", "de"], "e"])
def test_languages_that_are_refused(language: str | list[str]) -> None:
    with pytest.raises(ValidationError):
        SpeechProjectSettings(language=language)


def test_an_unknown_field_is_refused_and_a_broken_stored_value_reads_as_off() -> None:
    with pytest.raises(ValidationError):
        SpeechProjectSettings.model_validate({"enabled": True, "send_title": True})
    assert SpeechProjectSettings.from_project_settings({"speech": {"enabled": "maybe"}}).enabled is False


def test_remote_vendors_are_read_from_the_features_or_the_models() -> None:
    assert not remote_allowed(None)
    assert not remote_allowed({"features": {"remote_engines": False}, "models": [{"location": "local"}]})
    assert remote_allowed({"features": {"remote_engines": True}})
    assert remote_allowed({"models": [{"location": "remote"}]})
