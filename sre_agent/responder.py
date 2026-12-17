import os
import sys
import time
import re
import uuid
import datetime
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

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


class IncidentResponseAgent:
    """
    Core Incident Response Agent leveraging Hindsight Memory and Groq LLM.
    Implements the dual-path architecture:
      - Fast Path: Instant resolution when pattern is recognized from Hindsight memory.
      - Slow Path: First-principles LLM diagnosis when novel, automatically retained to memory.
    """

    # Design Decision: Reranker/Final score threshold to consider a memory match strong
    # Scores >= 0.60 indicate high confidence match (Fast Path)
    # Scores between 0.30 and 0.60 indicate partial match / pattern adaptation
    # Scores < 0.30 indicate completely novel incident (Slow Path)
    STRONG_MATCH_THRESHOLD = 0.60
    PARTIAL_MATCH_THRESHOLD = 0.30

    def __init__(
        self,
        hindsight_client: Optional[HindsightMemoryClient] = None,
        llm_client: Optional[GroqLLMClient] = None,
    ):
        self.hindsight = hindsight_client or HindsightMemoryClient()
        self.llm = llm_client or GroqLLMClient()
        self.instantly_resolved_count = 0
        self.pattern_adapted_count = 0
        self.slow_diagnosed_count = 0
        self.verified_fixes_count = 0
        self.total_latency_seconds = 0.0
        self.estimated_mttr_saved_minutes = 0
        self.severity_counts = {"SEV-1": 0, "SEV-2": 0, "SEV-3": 0}
        self.service_counts: Dict[str, int] = {}
        self._retain_executor = ThreadPoolExecutor(max_workers=2)
        self._retain_lock = threading.Lock()
        self._pending_retains = []

    @staticmethod
    def classify_severity(error_signature: str, symptom: str) -> str:
        """Classify operational severity (SEV-1 / SEV-2 / SEV-3) from telemetry."""
        text = f"{error_signature} {symptom}".lower()
        sev1_markers = ("oomkilled", "exit code 137", "crashloopbackoff", "evicted", "diskfull", "504", "global", "500 spike")
        sev2_markers = ("timeout", "exhausted", "rebalance", "lag", "503", "unreachable", "stalled", "deadlock")
        if any(m in text for m in sev1_markers):
            return "SEV-1"
        if any(m in text for m in sev2_markers):
            return "SEV-2"
        return "SEV-3"

    def get_stats(self) -> Dict[str, Any]:
        """Return live agent resolution counters and MTTR telemetry."""
        total_runs = self.instantly_resolved_count + self.pattern_adapted_count + self.slow_diagnosed_count
        avg_latency = round(self.total_latency_seconds / total_runs, 2) if total_runs > 0 else 0.0
        return {
            "instantly_resolved_count": self.instantly_resolved_count,
            "pattern_adapted_count": self.pattern_adapted_count,
            "slow_diagnosed_count": self.slow_diagnosed_count,
            "verified_fixes_count": self.verified_fixes_count,
            "total_incidents_handled": total_runs,
            "avg_latency_seconds": avg_latency,
            "estimated_mttr_saved_minutes": self.estimated_mttr_saved_minutes,
            "bank_id": self.hindsight.bank_id,
        }

    def reset_stats(self) -> None:
        """Reset in-memory session telemetry counters."""
        self.instantly_resolved_count = 0
        self.pattern_adapted_count = 0
        self.slow_diagnosed_count = 0
        self.verified_fixes_count = 0
        self.total_latency_seconds = 0.0
        self.estimated_mttr_saved_minutes = 0
        self.severity_counts = {"SEV-1": 0, "SEV-2": 0, "SEV-3": 0}
        self.service_counts = {}

    def _record_metrics(self, service: str, severity: str, elapsed: float, mttr_saved: int) -> None:
        """Update cumulative latency, MTTR savings, severity, and per-service breakdowns."""
        self.total_latency_seconds += elapsed
        self.estimated_mttr_saved_minutes += mttr_saved
        self.severity_counts[severity] = self.severity_counts.get(severity, 0) + 1
        self.service_counts[service] = self.service_counts.get(service, 0) + 1

    def get_analytics(self) -> Dict[str, Any]:
        """Return aggregated path, severity, and per-service incident analytics."""
        stats = self.get_stats()
        total = stats["total_incidents_handled"]
        top_services = sorted(
            [{"service": k, "count": v} for k, v in self.service_counts.items()],
            key=lambda x: x["count"],
            reverse=True,
        )[:8]
        return {
            **stats,
            "path_distribution": {
                "fast_path": self.instantly_resolved_count,
                "pattern_adapted_path": self.pattern_adapted_count,
                "slow_path": self.slow_diagnosed_count,
                "fast_path_pct": round((self.instantly_resolved_count / total) * 100, 1) if total else 0.0,
            },
            "severity_breakdown": dict(self.severity_counts),
            "top_services": top_services,
        }

    def seed_core_memories(self, incidents: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Concurrently retain a baseline set of seed incidents into Hindsight memory."""
        started = time.time()
        seeded_ids = []
        with ThreadPoolExecutor(max_workers=min(5, max(1, len(incidents)))) as pool:
            futures = {}
            for inc in incidents:
                inc_id = inc.get("incident_id", "SEED")
                svc = inc.get("service", "unknown")
                family = inc.get("failure_family", "seed")
                fut = pool.submit(
                    self.hindsight.retain_incident,
                    incident=inc,
                    tags=[svc, inc_id, family, "seed_baseline"],
                    context=f"seed_baseline | service: {svc} | family: {family}",
                )
                futures[fut] = inc_id
            for fut, inc_id in futures.items():
                fut.result()
                seeded_ids.append(inc_id)
        return {
            "status": "seeded",
            "seeded_count": len(seeded_ids),
            "incident_ids": sorted(seeded_ids),
            "elapsed_seconds": round(time.time() - started, 2),
            "bank_id": self.hindsight.bank_id,
        }

    def search_memories(self, query: str, limit: int = 15) -> List[Dict[str, Any]]:
        """Query the Hindsight memory bank and return structured matches for inspection."""
        self.wait_for_pending_retains()
        effective_query = (query or "").strip() or "production incident root cause fix service"
        raw_recall = self.hindsight.recall(query=effective_query, max_tokens=1536)
        matches = self.hindsight.recall_incident_matches(query=effective_query, response=raw_recall)
        return matches[:limit]

    def verify_and_retain_fix(
        self,
        incident_id: str,
        service: str,
        error_signature: str,
        symptom: str,
        root_cause: str,
        verified_fix: str,
    ) -> Dict[str, Any]:
        """Retain an operator-verified remediation into Hindsight memory."""
        timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "incident_id": incident_id,
            "service": service,
            "error_signature": error_signature,
            "symptom": symptom,
            "root_cause": root_cause,
            "fix_applied": verified_fix,
            "timestamp": timestamp,
        }
        retain_res = self.hindsight.retain_incident(
            incident=payload,
            tags=[service, incident_id, "verified_fix"],
            context=f"operator_verified | service: {service} | incident_id: {incident_id}",
        )
        self.verified_fixes_count += 1
        return {
            "status": "retained",
            "incident_id": incident_id,
            "service": service,
            "timestamp": timestamp,
            "verified_fixes_count": self.verified_fixes_count,
            "success": getattr(retain_res, "success", True),
        }

    def wait_for_pending_retains(self, timeout: float = 10.0) -> None:
        """Wait for any in-flight background retain calls before querying memory."""
        with self._retain_lock:
            pending = [f for f in self._pending_retains if not f.done()]
            self._pending_retains = pending
        for fut in pending:
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass

    def _schedule_retain(self, incident: Dict[str, Any], tags: List[str], context: str, retain_async: bool) -> Any:
        """Retain incident synchronously or in background executor while tracking pending futures."""
        if not retain_async:
            return self.hindsight.retain_incident(incident=incident, tags=tags, context=context)

        fut = self._retain_executor.submit(self.hindsight.retain_incident, incident=incident, tags=tags, context=context)
        with self._retain_lock:
            self._pending_retains = [f for f in self._pending_retains if not f.done()]
            self._pending_retains.append(fut)
        return None

    def evaluate_memory_matches(
        self,
        matches: List[Dict[str, Any]],
        incoming_service: str,
    ) -> Tuple[str, Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Evaluate recall matches to classify into:
          - 'strong_match': Identical service and high similarity
          - 'partial_match': Cross-service or variant sharing the same failure pattern
          - 'no_match': Novel failure pattern with low similarity
        """
        if not matches:
            return "no_match", None, []

        top_match = matches[0]
        scores = top_match.get("scores", {})
        reranker_score = scores.get("reranker")
        final_score = scores.get("final")
        semantic_score = scores.get("semantic", 0.0) or 0.0
        tags = top_match.get("tags", []) or []
        match_text = top_match.get("text", "").lower()

        # Check if matched memory belongs to the same service
        is_same_service = incoming_service.lower() in [t.lower() for t in tags] or incoming_service.lower() in match_text

        effective_score = reranker_score if reranker_score is not None else final_score
        if effective_score is None:
            effective_score = semantic_score

        # Case 1: Exact / strong match on same service
        if is_same_service and effective_score >= self.STRONG_MATCH_THRESHOLD:
            return "strong_match", top_match, matches

        # Case 2: Cross-service pattern or structural variant
        # If semantic similarity is high (>= 0.70) or reranker indicates failure pattern match
        if (not is_same_service and (semantic_score >= 0.68 or effective_score >= self.PARTIAL_MATCH_THRESHOLD)) or \
           (is_same_service and self.PARTIAL_MATCH_THRESHOLD <= effective_score < self.STRONG_MATCH_THRESHOLD):
            return "partial_match", top_match, matches

        # Case 3: Very high overall similarity even across services (fallback strong match if score is extremely high)
        if effective_score >= 0.85:
            return "strong_match", top_match, matches

        return "no_match", None, []

    def _extract_from_recalled_memory(
        self,
        incident: Dict[str, Any],
        top_match: Optional[Dict[str, Any]],
        prompt_string: str,
        matches: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """
        Attempt to resolve a recurring incident directly from structured Hindsight memory
        without invoking Groq LLM unnecessarily.
        """
        if not top_match and not matches:
            return None

        combined_text = prompt_string + "\n" + "\n".join(m.get("text", "") for m in matches[:3])

        rc_patterns = [
            r"(?:Root cause was determined as:\s*|Root Cause:\s*)([^\.\n]+(?:\.[^\.\n]+)?)",
            r"(?:root cause.*?:\s*)([^\.\n]+(?:\.[^\.\n]+)?)",
        ]
        fix_patterns = [
            r"(?:The effective fix applied was:\s*|Fix Applied:\s*|proven_fix:\s*|recommended_fix:\s*)([^\.\n]+(?:\.[^\.\n]+)?)",
            r"(?:fix applied.*?:\s*)([^\.\n]+(?:\.[^\.\n]+)?)",
        ]

        root_cause = None
        for pat in rc_patterns:
            m = re.search(pat, combined_text, re.IGNORECASE)
            if m:
                root_cause = m.group(1).strip()
                break

        fix = None
        for pat in fix_patterns:
            m = re.search(pat, combined_text, re.IGNORECASE)
            if m:
                fix = m.group(1).strip()
                break

        if root_cause and fix:
            tags = top_match.get("tags", []) if top_match else []
            ref_id = next((t for t in tags if t.startswith("INC-") or t.startswith("USER-")), None)
            if not ref_id and tags:
                ref_id = tags[0]
            if not ref_id:
                ref_id = "Organizational Incident Memory"

            service = incident.get("service", "unknown-service")
            error_sig = incident.get("error_signature", "")
            return {
                "source": "memory",
                "path": "fast_path",
                "confidence": "high",
                "referenced_incident": ref_id,
                "headline": f"Seen this before in {service}: {error_sig[:50]}",
                "root_cause": root_cause,
                "proven_fix": fix,
                "prevention_advice": "Maintain configured resource limits, connection thresholds, and automated health checks.",
                "raw_llm_narrative": f"Incident pattern recognized from shared memory ({ref_id}). The root cause was identified as: '{root_cause}'. Verified remediation applied: '{fix}'.",
            }
        return None

    def handle_incident(self, incident: Dict[str, Any], retain_async: bool = False) -> Dict[str, Any]:
        """
        Process an incoming incident record through Hindsight memory and LLM.
        Supports both predefined synthetic incidents and operator-submitted incidents.
        """
        start_time = time.time()

        # Normalize incident fields
        incident_id = incident.get("incident_id")
        if not incident_id:
            ts_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
            rand_tag = uuid.uuid4().hex[:6].upper()
            incident_id = f"USER-{ts_str}-{rand_tag}"
            incident["incident_id"] = incident_id

        service = incident.get("service", "unknown-service")
        error_sig = incident.get("error_signature", "")
        symptom = incident.get("symptom") or incident.get("symptoms", "")
        incident["symptom"] = symptom
        incident["symptoms"] = symptom

        timestamp = incident.get("timestamp")
        if not timestamp:
            timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            incident["timestamp"] = timestamp

        query = f"{service} {error_sig} {symptom}".strip()
        severity = self.classify_severity(error_sig, symptom)

        # Step A: Check Hindsight Memory Bank (Primary Service-Aware Query)
        raw_recall = self.hindsight.recall(query=query)
        matches = self.hindsight.recall_incident_matches(query=query, response=raw_recall)
        prompt_string = raw_recall.to_prompt_string()

        match_classification, top_match, relevant_matches = self.evaluate_memory_matches(matches, service)

        # Cross-service fallback recall: only run if primary recall returned candidates that didn't meet threshold
        if match_classification == "no_match" and matches:
            family_query = f"{error_sig} {symptom}".strip()
            if family_query and family_query != query:
                fb_raw_recall = self.hindsight.recall(query=family_query)
                fb_matches = self.hindsight.recall_incident_matches(query=family_query, response=fb_raw_recall)
                fb_classification, fb_top_match, fb_relevant = self.evaluate_memory_matches(fb_matches, service)
                if fb_classification != "no_match":
                    match_classification = fb_classification
                    top_match = fb_top_match
                    relevant_matches = fb_relevant
                    prompt_string = fb_raw_recall.to_prompt_string()

        # 1. FAST PATH: Strong Match in Memory (Exact recurrence)
        if match_classification == "strong_match":
            self.instantly_resolved_count += 1
            # Attempt instant resolution directly from recalled Hindsight memory first
            diagnosis = self._extract_from_recalled_memory(incident, top_match, prompt_string, relevant_matches)
            if not diagnosis:
                diagnosis = self.llm.synthesize_from_memory(
                    incident=incident,
                    recalled_memories_prompt=prompt_string,
                    recalled_records=relevant_matches,
                )
            elapsed = time.time() - start_time
            self._record_metrics(service, severity, elapsed, 45)
            return {
                "incident_id": incident_id,
                "service": service,
                "severity": severity,
                "error_signature": error_sig,
                "symptom": symptom,
                "timestamp": timestamp,
                "path_taken": "fast_path",
                "tag": "🧠 Recalled from memory",
                "elapsed_seconds": round(elapsed, 3),
                "match_classification": match_classification,
                "top_score": top_match.get("scores") if top_match else None,
                "referenced_memory": top_match.get("tags") if top_match else [],
                "diagnosis": diagnosis,
                "instantly_resolved_counter": self.instantly_resolved_count,
                "pattern_adapted_counter": self.pattern_adapted_count,
                "slow_diagnosed_counter": self.slow_diagnosed_count,
            }

        # 2. PATTERN ADAPTATION PATH: Partial Match across services / variants
        elif match_classification == "partial_match":
            self.pattern_adapted_count += 1
            diagnosis = self.llm.adapt_pattern_from_memory(
                incident=incident,
                recalled_memories_prompt=prompt_string,
                recalled_records=relevant_matches,
            )

            # Auto-retain adapted fix to Hindsight memory for this new service
            retain_payload = {
                "incident_id": incident_id,
                "service": service,
                "symptom": symptom,
                "error_signature": error_sig,
                "root_cause": diagnosis.get("pattern_explanation", ""),
                "fix_applied": diagnosis.get("adapted_fix", ""),
                "timestamp": timestamp,
            }
            retain_res = self._schedule_retain(
                incident=retain_payload,
                tags=[service, "pattern_adapted", incident_id] if incident_id else [service, "pattern_adapted"],
                context=f"service: {service} | pattern_adapted_from: {top_match.get('tags') if top_match else 'memory'}",
                retain_async=retain_async,
            )

            elapsed = time.time() - start_time
            self._record_metrics(service, severity, elapsed, 30)
            return {
                "incident_id": incident_id,
                "service": service,
                "severity": severity,
                "error_signature": error_sig,
                "symptom": symptom,
                "timestamp": timestamp,
                "path_taken": "pattern_adapted_path",
                "tag": "🧬 Pattern adapted from memory",
                "elapsed_seconds": round(elapsed, 3),
                "match_classification": match_classification,
                "top_score": top_match.get("scores") if top_match else None,
                "referenced_memory": top_match.get("tags") if top_match else [],
                "diagnosis": diagnosis,
                "retained_to_memory": True,
                "retain_response": {
                    "success": getattr(retain_res, "success", True),
                    "items_count": getattr(retain_res, "items_count", 1),
                },
                "instantly_resolved_counter": self.instantly_resolved_count,
                "pattern_adapted_counter": self.pattern_adapted_count,
                "slow_diagnosed_counter": self.slow_diagnosed_count,
            }

        # 3. SLOW PATH: No Match Found (Reason from scratch & Retain to memory)
        else:
            self.slow_diagnosed_count += 1
            diagnosis = self.llm.reason_from_scratch(incident)

            # Auto-retain the resolution to Hindsight memory so it remembers for next time
            retain_payload = {
                "incident_id": incident_id,
                "service": service,
                "symptom": symptom,
                "error_signature": error_sig,
                "root_cause": diagnosis.get("root_cause", ""),
                "fix_applied": diagnosis.get("recommended_fix", ""),
                "timestamp": timestamp,
            }

            retain_res = self._schedule_retain(
                incident=retain_payload,
                tags=[service, incident_id] if incident_id else [service],
                context=f"service: {service} | error: {error_sig}",
                retain_async=retain_async,
            )

            elapsed = time.time() - start_time
            self._record_metrics(service, severity, elapsed, 15)
            return {
                "incident_id": incident_id,
                "service": service,
                "severity": severity,
                "error_signature": error_sig,
                "symptom": symptom,
                "timestamp": timestamp,
                "path_taken": "slow_path",
                "tag": "🔍 New diagnosis",
                "elapsed_seconds": round(elapsed, 3),
                "match_classification": match_classification,
                "top_score": top_match.get("scores") if top_match else None,
                "referenced_memory": [],
                "diagnosis": diagnosis,
                "retained_to_memory": True,
                "retain_response": {
                    "success": getattr(retain_res, "success", True),
                    "items_count": getattr(retain_res, "items_count", 1),
                },
                "instantly_resolved_counter": self.instantly_resolved_count,
                "pattern_adapted_counter": self.pattern_adapted_count,
                "slow_diagnosed_counter": self.slow_diagnosed_count,
            }

