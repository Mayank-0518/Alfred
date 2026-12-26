"""Offline checks of scripts/run_evals.py: it needs live keys, so only its guard rails are tested here."""

import sys

import pytest

from scripts import run_evals


def test_twenty_scripts_in_five_languages():
    assert len(run_evals.SCRIPTS) == 20
    assert len({s.id for s in run_evals.SCRIPTS}) == 20
    kinds = {(s.lang, s.script) for s in run_evals.SCRIPTS}
    assert {("hi-IN", "native"), ("hi-IN", "Latn"), ("en-IN", "Latn"), ("ta-IN", "native"),
            ("kn-IN", "native")} == kinds


def test_refuses_without_keys(monkeypatch):
    settings = run_evals.get_settings()
    monkeypatch.setattr(settings, "sarvam_api_key", "")
    monkeypatch.setattr(settings, "sarvam_agent_id", "")
    monkeypatch.setattr(settings, "calls_enabled", settings.calls_enabled)  # restored after the test
    monkeypatch.setenv("CALLS_ENABLED", "false")
    monkeypatch.setattr(sys, "argv", ["run_evals"])
    with pytest.raises(SystemExit, match="SARVAM_API_KEY"):
        run_evals.main()
    assert settings.calls_enabled is False


async def test_never_calls():
    with pytest.raises(RuntimeError):
        await run_evals.never_call(None, None)


async def test_fake_telegram_captures():
    fake = run_evals.FakeTelegram()
    await fake.send_message(1, "Shall I call?", [[("Book", "bk:1:y"), ("Don't book", "bk:1:n")]])
    await fake.edit_message(1, 1, "Calling")
    assert fake.transcript() == [
        "bot: Shall I call?  [buttons: Book, Don't book]",
        "bot (edited card): Calling",
    ]
