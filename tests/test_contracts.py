import json
import pytest
from pydantic import ValidationError
from qa_poc.schemas import Decision
from qa_poc.storage import redact


def test_unknown_role_and_proposal_fields_rejected():
    with pytest.raises(ValidationError):
        Decision(agent="admin", goal_id="x", tool="sql", reason="x")
    with pytest.raises(ValidationError):
        Decision(agent="diagnosis", goal_id="x", tool="search_source", reason="x", command="rm")


def test_secrets_are_redacted_recursively():
    data = redact({"nested": [{"password": "secret", "Cookie": "session"}],
                   "error": "failed postgresql+psycopg://user:pass@localhost/test",
                   "model_tokens": 42, "access_token": "raw", "provider_message": "invalid known-secret"}, ("known-secret",))
    assert "secret" not in json.dumps(data)
    assert "user:pass" not in json.dumps(data)
    assert "known-secret" not in json.dumps(data)
    assert data["model_tokens"] == 42
    assert data["access_token"] == "[REDACTED]"
