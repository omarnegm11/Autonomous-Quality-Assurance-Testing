"""Bounded inspection of explicitly inventoried, deployment-matched source."""
import hashlib
from pathlib import Path

from .deep_contracts import SourceManifest
from .evaluators import EvidenceUnavailable, save_evidence
from .storage import redact


def artifact(root, relative, limit):
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file() or candidate.stat().st_size > limit:
        raise EvidenceUnavailable("Source artifact is missing, out of scope or too large")
    return candidate.read_bytes()


class SourceVerifier:
    def __init__(self, profile, get_json):
        self.profile = profile
        self.get_json = get_json
        self.root = Path(profile.root).resolve()

    def verify(self):
        raw = artifact(self.root, "source-manifest.json", 32768)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != self.profile.manifest_sha256:
            raise EvidenceUnavailable("Local source manifest differs from the reviewed manifest")
        manifest = SourceManifest.model_validate_json(raw)
        status, deployment = self.get_json(self.profile.version_path)
        if status != 200 or deployment != {"version": manifest.version, "manifest_sha256": digest}:
            raise EvidenceUnavailable("Deployment version and source manifest do not match")
        return manifest, digest

    def inspect(self, rule, board, store, *, binding=None):
        name = self.profile.hints.get(rule)
        if not name:
            return None
        manifest, digest = binding if binding is not None else self.verify()
        entry = manifest.files.get(name)
        if entry is None:
            raise EvidenceUnavailable("Source hint is outside the manifest inventory")
        raw = artifact(self.root, entry.path, 262144)
        if hashlib.sha256(raw).hexdigest() != entry.sha256:
            raise EvidenceUnavailable("Inventoried source file has changed")
        lines = raw.decode("utf-8").splitlines()
        candidates = [i for i, line in enumerate(lines) if entry.literal in line]
        if len(candidates) != 1:
            raise EvidenceUnavailable("Source hint does not identify a unique line")
        index = candidates[0]
        snippet = {"file": entry.path, "line": index + 1, "lines": [{"line": i + 1, "text": lines[i][:800]}
                   for i in range(max(0, index - 1), min(len(lines), index + 2))],
                   "source_digest": entry.sha256, "manifest_sha256": digest, "version": manifest.version}
        snippet = redact(snippet, store.secret_values)
        ref = save_evidence(board, store, "source_evidence", f"source_{rule}", snippet)
        return snippet, ref
