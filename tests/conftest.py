"""Test bootstrap. The agent reads agent/agent.json at import."""
import json
from pathlib import Path

_agent_json = Path(__file__).resolve().parents[1] / "agent" / "agent.json"
if not _agent_json.exists():
    _agent_json.write_text(
        json.dumps(
            {
                "id": "test-agent",
                "api_key": "test-key",
                "name": "intake-desk",
            }
        )
    )
