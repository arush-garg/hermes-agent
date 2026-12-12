"""``/keep <prompt>`` in the classic CLI on the shared gateway.

The CLI used to set ``_keep_on_fallback_this_turn`` on its local ``GatewayAgent`` proxy, which never
sent it: the gateway restored the primary and the turn ran there. The CLI now remembers the request
itself and hands it to whichever agent runs the turn; ``GatewayAgent`` sends it as
``keep_current_model`` with that one admission.
"""
import queue
from types import SimpleNamespace

import pytest

from hermes_cli.gateway_agent import GatewayAgent
from hermes_cli.gateway_client import GatewayRPCError
from hermes_cli.gateway_connection import GatewayConnection
from tests.hermes_cli.test_gateway_agent import SID, FakeClient, RefusingClient, connect_with, frame


@pytest.fixture
def keep_agent():
    conns = []

    def build(script):
        client = FakeClient(script)
        conn = GatewayConnection(connect=connect_with(client))
        conn.start(5)
        conn.state(SID)
        conns.append(conn)
        return GatewayAgent(connection=conn, session_id=SID), client
    yield build
    for conn in conns:
        conn.close()


def _done():
    return [frame("message.complete", {"text": "ok", "outcome": "completed"})]


def test_keep_rides_its_own_admission_only(keep_agent):
    agent, client = keep_agent(_done() + _done())
    agent._keep_on_fallback_this_turn = True
    agent.run_conversation("kept")
    agent.run_conversation("plain")
    submits = [params for method, params in client.calls if method == "prompt.submit"]
    assert [s.get("keep_current_model") for s in submits] == [True, None]
    assert agent._keep_on_fallback_this_turn is False


def _refused(reason):
    conn = GatewayConnection(connect=connect_with(RefusingClient(GatewayRPCError(reason))))
    conn.start(5)
    try:
        agent = GatewayAgent(connection=conn, session_id=SID)
        agent._keep_on_fallback_this_turn = True
        return agent, agent.run_conversation("q")
    finally:
        conn.close()


def test_an_owner_without_keep_says_so_and_runs_nothing():
    """An owner started before ``keep_current_model`` existed refuses the key as ``invalid_params``;
    nothing ran, and the message names the restart instead of a bare code."""
    _agent, result = _refused("invalid_params")
    assert result["failed"] is True
    assert "predates /keep" in result["error"] and "not sent" in result["error"]


def test_a_busy_refusal_keeps_the_keep_for_the_resend():
    agent, result = _refused("session_busy")
    assert result["failure_reason"] == "session_busy"
    assert agent._keep_on_fallback_this_turn is True


def test_keep_command_marks_the_cli_not_a_possibly_replaced_agent():
    """``/keep`` may run before the first turn builds the agent (or before a route change replaces it):
    the request lives on the CLI until ``chat`` hands it to the agent running that turn."""
    from hermes_cli.cli_commands_session_tools import CLICommandsSessionToolsMixin

    cli = SimpleNamespace(agent=None, _pending_input=queue.Queue(), _keep_next_turn=False)
    CLICommandsSessionToolsMixin._handle_keep_command(cli, "/keep stay on nvidia please")
    assert cli._keep_next_turn is True
    assert cli._pending_input.get_nowait() == "stay on nvidia please"
