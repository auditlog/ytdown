"""Failures of the subtitle workflow."""


class SubtitleError(Exception):
    """A user-facing failure; the message is shown in Telegram (Polish)."""


class SubtitleCancelled(Exception):
    """The user stopped the job or the bot is shutting down."""


class BudgetExceeded(SubtitleError):
    """The shared monthly spending limit does not cover the next paid call."""
