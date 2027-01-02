"""Hosted model test double. Browser and worker integration stay real."""
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


@contextmanager
def model_server(choose=None):
    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tool = request["tools"][0]["function"]["name"]
            arguments = {"action": "check"}
            if tool == "WorkflowDraft":
                arguments = {"steps": [{"id": "title", "goal": "Check library title",
                    "expected": "Community Library", "actions": ["check"]}]}
            elif choose is not None:
                arguments = choose(json.loads(request["messages"][-1]["content"]))
            if tool == "ModelBrowserAction":
                bases = {"check": "compare_observed_result", "navigate": "fresh_observation", "reload": "fresh_observation",
                         "fill": "reviewed_input", "select": "reviewed_input", "wait": "wait_for_condition"}
                arguments.setdefault("selection_basis", bases.get(arguments["action"], "observed_control"))
            response = {"id": "fixture-result", "object": "chat.completion", "created": 1, "model": "fixture",
                        "choices": [{"index": 0, "finish_reason": "tool_calls",
                                     "message": {"role": "assistant", "content": None, "tool_calls": [
                                         {"id": "fixture-call", "type": "function", "function":
                                             {"name": tool, "arguments": json.dumps(arguments)}}]}}]}
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)
