import sys
import os
import json
import time
import uuid
import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import urllib.parse

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

script_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.abspath(os.path.join(script_dir, ".."))
if sys.path and os.path.abspath(sys.path[0]) == script_dir:
    sys.path.pop(0)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from sre_agent.memory_store import HindsightMemoryClient
from sre_agent.reasoning_engine import GroqLLMClient
from sre_agent.responder import IncidentResponseAgent
from sre_agent.telemetry_loader import IncidentDataset

DATASET = IncidentDataset()
HINDSIGHT = HindsightMemoryClient()
LLM = GroqLLMClient()
AGENT = IncidentResponseAgent(hindsight_client=HINDSIGHT, llm_client=LLM)


class DemoServerHandler(BaseHTTPRequestHandler):

    def _set_headers(self, content_type="application/json", status=200, content_length=None):
        self.send_response(status)
        if content_type.startswith("text/") or content_type == "application/json":
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        else:
            self.send_header("Content-Type", content_type)
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _send_bytes(self, payload: bytes, content_type="application/json", status=200):
        self._set_headers(content_type=content_type, status=status, content_length=len(payload))
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        self._set_headers(status=200, content_length=0)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html" or path == "/dashboard.html":
            html_path = os.path.join(script_dir, "dashboard.html")
            if os.path.exists(html_path):
                with open(html_path, "r", encoding="utf-8") as f:
                    content = f.read()
                self._send_bytes(content.encode("utf-8"), content_type="text/html", status=200)
            else:
                self._send_bytes(b"dashboard.html not found", content_type="text/plain", status=404)

        elif path == "/favicon.ico":
            self._set_headers(content_type="image/x-icon", status=204, content_length=0)

        elif path == "/api/incidents":
            incidents = DATASET.get_all()
            self._send_bytes(json.dumps(incidents).encode("utf-8"), status=200)

        elif path == "/api/demo_sequence":
            sequence = DATASET.get_demo_sequence()
            self._send_bytes(json.dumps(sequence).encode("utf-8"), status=200)

        elif path == "/api/health":
            health = {
                "status": "ok",
                "bank_id": HINDSIGHT.bank_id,
                "hindsight_base_url": HINDSIGHT.base_url,
                "primary_model": LLM.model,
                "fallback_model": LLM.FALLBACK_MODEL,
            }
            self._send_bytes(json.dumps(health).encode("utf-8"), status=200)

        elif path == "/api/memories":
            qs = urllib.parse.parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            try:
                limit = max(1, min(int((qs.get("limit") or ["12"])[0]), 30))
            except ValueError:
                limit = 12
            try:
                memories = AGENT.search_memories(query=q, limit=limit)
                self._send_bytes(json.dumps({
                    "bank_id": HINDSIGHT.bank_id,
                    "query": q,
                    "count": len(memories),
                    "memories": memories,
                }).encode("utf-8"), status=200)
            except Exception as e:
                self._send_bytes(json.dumps({"error": str(e)}).encode("utf-8"), status=500)

        elif path == "/api/stats":
            stats = AGENT.get_stats()
            self._send_bytes(json.dumps(stats).encode("utf-8"), status=200)

        elif path == "/api/analytics":
            analytics = AGENT.get_analytics()
            self._send_bytes(json.dumps(analytics).encode("utf-8"), status=200)

        else:
            self._send_bytes(json.dumps({"error": "Not found"}).encode("utf-8"), status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"

        if path == "/api/handle_incident":
            try:
                incident_data = json.loads(body)
                if not isinstance(incident_data, dict):
                    self._set_headers(status=400)
                    self.wfile.write(json.dumps({"error": "Payload must be a JSON object"}).encode("utf-8"))
                    return

                service = str(incident_data.get("service") or "").strip()
                error_sig = str(incident_data.get("error_signature") or "").strip()
                symptom = str(incident_data.get("symptom") or incident_data.get("symptoms") or "").strip()

                if not service or not error_sig or not symptom:
                    self._set_headers(status=400)
                    self.wfile.write(json.dumps({
                        "error": "Validation failed: 'service', 'error_signature', and 'symptoms' (or 'symptom') are required fields."
                    }).encode("utf-8"))
                    return

                # Auto-generate unique collision-free ID if not provided
                if not incident_data.get("incident_id"):
                    ts_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
                    rand_tag = uuid.uuid4().hex[:6].upper()
                    incident_data["incident_id"] = f"USER-{ts_tag}-{rand_tag}"

                # Ensure normalized fields
                incident_data["service"] = service
                incident_data["error_signature"] = error_sig
                incident_data["symptom"] = symptom
                incident_data["symptoms"] = symptom

                # Auto-generate timestamp if missing
                if not incident_data.get("timestamp"):
                    incident_data["timestamp"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

                AGENT.wait_for_pending_retains()
                result = AGENT.handle_incident(incident_data, retain_async=True)
                self._send_bytes(json.dumps(result).encode("utf-8"), status=200)
            except Exception as e:
                self._send_bytes(json.dumps({"error": str(e)}).encode("utf-8"), status=500)

        elif path == "/api/retain_fix":
            try:
                data = json.loads(body)
                if not isinstance(data, dict):
                    self._send_bytes(json.dumps({"error": "Payload must be a JSON object"}).encode("utf-8"), status=400)
                    return

                service = str(data.get("service") or "").strip()
                error_sig = str(data.get("error_signature") or "").strip()
                verified_fix = str(data.get("verified_fix") or "").strip()
                if not service or not error_sig or not verified_fix:
                    self._send_bytes(json.dumps({
                        "error": "Validation failed: 'service', 'error_signature', and 'verified_fix' are required."
                    }).encode("utf-8"), status=400)
                    return

                incident_id = str(data.get("incident_id") or "").strip()
                if not incident_id:
                    ts_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
                    incident_id = f"VERIFIED-{ts_tag}-{uuid.uuid4().hex[:6].upper()}"

                res = AGENT.verify_and_retain_fix(
                    incident_id=incident_id,
                    service=service,
                    error_signature=error_sig,
                    symptom=str(data.get("symptom") or "").strip(),
                    root_cause=str(data.get("root_cause") or "").strip(),
                    verified_fix=verified_fix,
                )
                self._send_bytes(json.dumps(res).encode("utf-8"), status=200)
            except Exception as e:
                self._send_bytes(json.dumps({"error": str(e)}).encode("utf-8"), status=500)

        elif path == "/api/seed_bank":
            try:
                core_ids = ["INC-0001", "INC-0002", "INC-0003", "INC-0004", "INC-0005"]
                seed_items = [inc for inc in DATASET.get_all() if inc.get("incident_id") in core_ids]
                res = AGENT.seed_core_memories(seed_items)
                self._send_bytes(json.dumps(res).encode("utf-8"), status=200)
            except Exception as e:
                self._send_bytes(json.dumps({"error": str(e)}).encode("utf-8"), status=500)

        elif path == "/api/reset":
            AGENT.reset_stats()
            self._send_bytes(json.dumps({"status": "counters_reset"}).encode("utf-8"), status=200)

        else:
            self._send_bytes(json.dumps({"error": "Endpoint not found"}).encode("utf-8"), status=404)


def run_server(port=8080):
    server_address = ("", port)
    httpd = ThreadingHTTPServer(server_address, DemoServerHandler)
    print(f"Server started on http://localhost:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
        httpd.server_close()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    run_server(port)
