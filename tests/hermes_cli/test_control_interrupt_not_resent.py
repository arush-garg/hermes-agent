"""A turn the gateway stopped (inactivity timeout, restart, /stop elsewhere) reports its reason in
``interrupt_message``. That text is control flow, not user input: the CLI must not send it back as
the next user message ("⚡ Sending after interrupt: 'Execution timed out (inactivity)'")."""

import queue
from unittest.mock import MagicMock

from hermes_cli.cli_chat_turn_mixin import CLIChatTurnMixin


class _Stub(CLIChatTurnMixin):
    def __init__(self):
        self._interrupt_queue = queue.Queue()
        self._pending_input = queue.Queue()
        self._voice_tts = None
        self._voice_continuous = False
        self.agent = MagicMock(max_iterations=500)
        self._chat_print_reasoning_box = lambda turn: None
        self._chat_print_response_panel = lambda turn, response: None
        self._emit_focus_recovery_line = lambda: None
        self._ring_bell = lambda **kwargs: None


def _interrupted_turn(reason):
    turn = MagicMock()
    turn.mute_notification_reply = False
    turn.result = {"interrupted": True, "interrupt_message": reason, "final_response": "partial"}
    turn.use_streaming_tts = False
    return turn


def test_gateway_timeout_reason_is_not_sent_as_a_user_message():
    cli = _Stub()
    cli._chat_render_turn(_interrupted_turn("Execution timed out (inactivity)"), MagicMock(), None)
    assert cli._pending_input.empty()


def test_user_typed_interrupt_is_still_sent():
    cli = _Stub()
    cli._chat_render_turn(_interrupted_turn("Execution timed out (inactivity)"), MagicMock(), "actually do X")
    assert cli._pending_input.get_nowait() == "actually do X"
