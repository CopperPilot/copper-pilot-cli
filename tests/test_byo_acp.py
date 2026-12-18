"""Exercise a real stdio process, including config options and session reuse."""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from copper_pilot_cli.agents import AgentSelection, Provider, selection_from_state
from copper_pilot_cli.agents.acp_driver import AcpSession, acp_models, acp_status
from copper_pilot_cli.agents.session import TurnContext
from copper_pilot_cli.copper_protocol import CopperMode, EventKind
from copper_pilot_cli.copper_tools import LocalToolBroker


async def test_local_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = tmp_path / "test peer.py"
    peer.write_text("""
import sys,json
def send(**fields): print(json.dumps(dict(jsonrpc="2.0",**fields)),flush=True)
turn=0
for line in sys.stdin:
    msg=json.loads(line)
    assert msg['jsonrpc']=='2.0'
    method=msg['method']
    p=msg['params']
    result={}
    if method=='initialize': result={'protocolVersion':1}
    if method=='session/new':
        tools=p['mcpServers']
        result={'sessionId':'s','configOptions':[{'id':'model','options':[
            {'value':'org/m:1','name':'One'}]}]}
    if method=='session/set_config_option': model=p['value']
    if method=='session/prompt':
        assert model=='org/m:1' and tools[0]['name']=='copperpilot'
        assert 'private-guide' not in str(p)
        turn+=1
        send(method='session/update',params={'sessionId':'s','update':{
            'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':str(turn)}}})
        result={'stopReason':'end_turn'}
    send(id=msg['id'],result=result)
""")
    monkeypatch.setenv("COPPER_PILOT_ACP_COMMAND", json.dumps([sys.executable, str(peer)]))
    models = await acp_models(Provider.ACP)
    selection = AgentSelection(provider=Provider.ACP, model=models[0].id)
    assert selection_from_state("acp", selection.options()) == selection
    broker = LocalToolBroker(tmp_path)
    proxy = AsyncMock(guide="private-guide")
    session = AcpSession(selection, workspace=tmp_path, proxy=proxy, broker=lambda: broker)
    try:
        for turn in ("1", "2"):
            ctx = TurnContext(tmp_path, broker, CopperMode.AGENT, "thread", turn)
            events = [e async for e in session.run_turn("hi", ctx)]
            assert [e.data for e in events if e.kind == EventKind.TEXT] == [turn]
        proxy.start.assert_awaited_once()
    finally:
        await session.aclose()


def test_invalid_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPPER_PILOT_ACP_COMMAND", "oops")
    assert not acp_status(Provider.ACP).installed
