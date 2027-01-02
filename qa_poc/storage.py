import json
import re
import time
from uuid import uuid4
from pathlib import Path
from .contracts import SpecialistDecisionTrace
from .schemas import Blackboard, now


EVIDENCE_DIRECTORIES = ("screenshots", "api_evidence", "db_evidence", "source_evidence", "browser_evidence")
SPECIALIST_DECISIONS_FILE = "specialist_decisions.jsonl"

def redact(value, secret_values=()):
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if re.search(r"password|(?:^|_)token$|cookie|authorization|api_key|database_url", k, re.I)
                    else redact(v, secret_values)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secret_values) for v in value]
    if isinstance(value, str):
        for secret in secret_values:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return re.sub(r"postgres(?:ql)?(?:\+psycopg)?://\S+", "[DATABASE_URL]", value)
    return value


class FileStore:
    def __init__(self, runs_dir: Path, board: Blackboard, *, secret_values=()):
        self.board = board
        self.secret_values = secret_values
        self.specialist_decisions = []
        self.folder = runs_dir / board.run_id
        self.folder.mkdir(parents=True)
        for name in EVIDENCE_DIRECTORIES:
            (self.folder / name).mkdir()

    def connect(self):
        """The workspace artifact directory was opened during initialization."""

    def close(self):
        """The file store has no persistent connection."""

    def write(self, name, data):
        (self.folder / name).write_text(json.dumps(redact(data, self.secret_values), indent=2, default=str), encoding="utf-8")
        return name

    def append(self, name, data):
        with (self.folder / name).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(redact({"timestamp": now(), **data}, self.secret_values), default=str) + "\n")

    def record_decision(self, decision: SpecialistDecisionTrace):
        self.append(SPECIALIST_DECISIONS_FILE, decision.model_dump(mode="json"))
        self.specialist_decisions.append(decision)

    def save(self):
        path = self.folder / "shared_state.json"
        temporary = path.with_name(f".shared_state.{uuid4().hex}.tmp")
        try:
            self.write(temporary.name, self.board.model_dump(mode="json"))
            for attempt in range(5):
                try:
                    temporary.replace(path)
                    break
                except PermissionError as exc:
                    # Windows readers can briefly deny replacement while polling state.
                    if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 4:
                        raise
                    time.sleep(0.01 * (2 ** attempt))
        finally:
            temporary.unlink(missing_ok=True)
