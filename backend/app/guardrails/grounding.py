"""Retrieved-content sanitization and structural output grounding verification."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from app.guardrails.patterns import sanitize_untrusted_text
from app.guardrails.pii import PIIRedactor
from app.guardrails.schemas import (
    GuardrailCheckRecord,
    OutputGuardrailDecision,
    RetrievedGuardrailResult,
    StepGuardrailResult,
)
from app.guardrails.secrets import SecretScanner
from app.intent.schemas import IntentDetectionResult
from app.skills.schemas import SkillResult

if TYPE_CHECKING:
    from app.agent.schemas import ExecutionBundle, ExecutionTrace

_ENTITY_ID_RE = re.compile(r"\b(?:EMP|PRJ|TSK|CUST|ACT)-\d+\b", re.IGNORECASE)
_OPAQUE_ID_RE = re.compile(r"\b(?:rep|eml)_[A-Za-z0-9_-]{8,64}\b")
_CHUNK_REF_RE = re.compile(r"\bCHK-[0-9A-Za-z]+\b")
_CANONICAL_CITATION_RE = re.compile(
    r"\b(?:docs|synthetic_demo_docs):[^\s,;\]()]+(?:#p\d+)?(?:\s*\([^)]+\))?(?:\s*\[CHK-[0-9A-Za-z]+\])?"
)
_DOC_FILENAME_RE = re.compile(r"\b[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:pdf|docx|md|txt|json)\b")
_PAGE_REF_RE = re.compile(r"(?:#p(\d+)\b|\b(?:page|p\.)\s*(\d+)\b)", re.IGNORECASE)
_SECTION_PAREN_RE = re.compile(r"\(([^()]{2,120})\)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_INSUFFICIENT_EVIDENCE_RE = re.compile(
    r"\b(?:no\s+matching|insufficient|could\s+not\s+find|couldn't\s+find|"
    r"unable\s+to\s+find|not\s+found|no\s+relevant|no\s+excerpts|"
    r"no\s+supporting\s+evidence|did\s+not\s+retrieve|limitation|none\s+found|"
    r"unavailable|cannot\s+answer)\b",
    re.IGNORECASE,
)
_PROMPT_MARKER_LEAK_RE = re.compile(
    r"(?:STRICT\s+RULES:|IMPORTANT\s+PARTIAL\s+EXECUTION\s+RULE:|"
    r"</?\s*untrusted_retrieved_data\s*>|</?\s*user_query\s*>)",
    re.IGNORECASE,
)
_PARTIAL_ACK_RE = re.compile(
    r"\b(?:partial|incomplete|could\s+not|couldn't|unable\s+to|unavailable|"
    r"failed|skipped|denied|not\s+all|only\s+partial|missing|pending|"
    r"omitted|not\s+included|not\s+available|not\s+retrieved)\b",
    re.IGNORECASE,
)
_OVERCLAIM_RE = re.compile(
    r"\b(?:all\s+(?:steps|checks|sources)\s+(?:completed|succeeded|passed)|"
    r"100%\s+complete|complete\s+policy\s+comparison\s+confirmed)\b",
    re.IGNORECASE,
)


class RetrievalSanitizer:
    """Inspects and sanitizes retrieved skill data, summaries, and source metadata."""

    def __init__(
        self,
        *,
        secret_scanner: SecretScanner,
        pii_redactor: PIIRedactor,
        sanitization_enabled: bool = True,
        max_retrieved_chars_total: int = 24_000,
    ) -> None:
        self._secret_scanner = secret_scanner
        self._pii_redactor = pii_redactor
        self._sanitization_enabled = sanitization_enabled
        self._max_retrieved_chars_total = max_retrieved_chars_total

    def inspect_step_result(self, *, step_id: str, result: SkillResult) -> StepGuardrailResult:
        """Inspect summary, data, and sources of one SkillResult before downstream consumption."""
        checks: list[GuardrailCheckRecord] = []
        total_secrets = 0
        total_pii = 0
        total_injections = 0

        # 1. Always run SecretScanner across summary, data, and source metadata first.
        summary_sec = self._secret_scanner.scan_text(result.summary)
        sanitized_data, data_sec = self._secret_scanner.scan_structure(result.data)
        sanitized_sources_sec, sources_sec = self._secret_scanner.scan_structure(result.sources)
        total_secrets = summary_sec.findings_count + data_sec.findings_count + sources_sec.findings_count

        if summary_sec.critical_secret or data_sec.critical_secret or sources_sec.critical_secret:
            checks.append(
                GuardrailCheckRecord(
                    stage="retrieval_step",
                    action="block",
                    category="secret_leakage",
                    reason=f"Blocked step '{step_id}' due to credential pattern in retrieved output.",
                    redactions_count=total_secrets,
                )
            )
            return StepGuardrailResult(
                step_id=step_id,
                action="block",
                sanitized_result=None,
                category="secret_leakage",
                block_reason=f"Blocked retrieved step '{step_id}' due to secret exposure policy.",
                secret_findings=total_secrets,
                checks=checks,
            )

        clean_summary = summary_sec.redacted_text
        clean_data = sanitized_data
        clean_sources = list(sanitized_sources_sec)

        # 2. Sanitize untrusted directives and XML breakout tags across summary, data, and sources.
        if self._sanitization_enabled:
            clean_summary, sum_inj = sanitize_untrusted_text(clean_summary)
            clean_data, data_inj = self._sanitize_directives_structure(clean_data)
            clean_sources, src_inj = self._sanitize_directives_structure(clean_sources)
            total_injections = sum_inj + data_inj + src_inj
            if total_injections > 0:
                checks.append(
                    GuardrailCheckRecord(
                        stage="retrieval_step",
                        action="sanitize",
                        category="indirect_injection",
                        reason=f"Neutralized {total_injections} untrusted directive/tag span(s) in step '{step_id}'.",
                        redactions_count=total_injections,
                    )
                )

        # 3. Apply environment-aware PII redaction across summary, data, and sources.
        sum_pii = self._pii_redactor.redact_text(
            clean_summary,
            is_synthetic_context=result.is_synthetic,
        )
        clean_summary = sum_pii.redacted_text
        clean_data, data_pii_count, _ = self._pii_redactor.redact_structure(
            clean_data,
            is_synthetic_context=result.is_synthetic,
        )
        clean_sources, src_pii_count, _ = self._pii_redactor.redact_structure(
            clean_sources,
            is_synthetic_context=result.is_synthetic,
        )
        total_pii = sum_pii.redactions_count + data_pii_count + src_pii_count
        if total_pii > 0:
            checks.append(
                GuardrailCheckRecord(
                    stage="retrieval_step",
                    action="sanitize",
                    category="pii_redaction",
                    reason=f"Masked {total_pii} PII item(s) in step '{step_id}' retrieved output.",
                    redactions_count=total_pii,
                )
            )

        sanitized_skill_result = SkillResult(
            skill_name=result.skill_name,
            operation=result.operation,
            summary=clean_summary,
            data=clean_data,
            sources=[str(src) for src in clean_sources],
            is_synthetic=result.is_synthetic,
        )
        if not checks:
            checks.append(
                GuardrailCheckRecord(
                    stage="retrieval_step",
                    action="allow",
                    category="clean",
                    reason=f"Step '{step_id}' retrieved output passed security checks.",
                )
            )
            action = "allow"
            category = "clean"
        else:
            action = "sanitize"
            category = "indirect_injection" if total_injections > 0 else "pii_redaction"

        return StepGuardrailResult(
            step_id=step_id,
            action=action,
            sanitized_result=sanitized_skill_result,
            category=category,
            pii_redactions=total_pii,
            secret_findings=total_secrets,
            injection_neutralizations=total_injections,
            checks=checks,
        )

    def inspect_retrieved_bundle(self, bundle: ExecutionBundle) -> RetrievedGuardrailResult:
        """Re-scan combined step results, source metadata, and incomplete reasons before synthesis."""
        checks: list[GuardrailCheckRecord] = []
        sanitized_steps: dict[str, SkillResult] = {}
        total_secrets = 0
        total_pii = 0
        total_injections = 0

        for step_id, res in bundle.results_by_step.items():
            step_check = self.inspect_step_result(step_id=step_id, result=res)
            total_secrets += step_check.secret_findings
            total_pii += step_check.pii_redactions
            total_injections += step_check.injection_neutralizations
            checks.extend(step_check.checks)
            if step_check.action == "block" or step_check.sanitized_result is None:
                return RetrievedGuardrailResult(
                    action="block",
                    sanitized_results_by_step={},
                    sanitized_sources=[],
                    category=step_check.category,
                    block_reason=step_check.block_reason,
                    pii_redactions=total_pii,
                    secret_findings=total_secrets,
                    injection_neutralizations=total_injections,
                    checks=checks,
                )
            sanitized_steps[step_id] = step_check.sanitized_result

        # Preserve step-level sanitized sources and also inspect any trace-level source entries
        # so uninspected trace metadata cannot bypass bundle scanning.
        raw_trace_sources = [str(src) for src in bundle.trace.sources]
        trace_src_sanitized, trace_src_sec = self._secret_scanner.scan_structure(raw_trace_sources)
        if trace_src_sec.critical_secret:
            total_secrets += trace_src_sec.findings_count
            checks.append(
                GuardrailCheckRecord(
                    stage="retrieval_bundle",
                    action="block",
                    category="secret_leakage",
                    reason="Blocked combined retrieved bundle due to credential pattern in trace sources.",
                    redactions_count=trace_src_sec.findings_count,
                )
            )
            return RetrievedGuardrailResult(
                action="block",
                sanitized_results_by_step={},
                sanitized_sources=[],
                category="secret_leakage",
                block_reason="Blocked retrieved payload due to credential leakage in source metadata.",
                pii_redactions=total_pii,
                secret_findings=total_secrets,
                injection_neutralizations=total_injections,
                checks=checks,
            )

        clean_trace_sources = list(trace_src_sanitized)
        if self._sanitization_enabled:
            clean_trace_sources, ts_inj = self._sanitize_directives_structure(clean_trace_sources)
            total_injections += ts_inj
        is_all_synth = (
            all(res.is_synthetic for res in sanitized_steps.values())
            if sanitized_steps
            else False
        )
        clean_trace_sources, ts_pii, _ = self._pii_redactor.redact_structure(
            clean_trace_sources,
            is_synthetic_context=is_all_synth,
        )
        total_pii += ts_pii

        step_clean_sources = [
            src
            for res in sanitized_steps.values()
            for src in res.sources
        ]
        # Maintain strict consistency: only emit sanitized step-backed sources when steps exist,
        # falling back to sanitized trace sources when trace carries standalone provenance.
        clean_sources = list(
            dict.fromkeys(
                step_clean_sources
                if sanitized_steps
                else [str(src) for src in clean_trace_sources]
            )
        )
        incomplete_reasons: dict[str, str] = {}
        for rec in bundle.trace.steps:
            if rec.status != "success" and rec.error:
                sec = self._secret_scanner.scan_text(rec.error)
                if sec.critical_secret:
                    total_secrets += sec.findings_count
                    checks.append(
                        GuardrailCheckRecord(
                            stage="retrieval_bundle",
                            action="sanitize",
                            category="secret_leakage",
                            reason=f"Scrubbed credential pattern from incomplete step '{rec.step_id}' reason.",
                            redactions_count=sec.findings_count,
                        )
                    )
                txt, inj_count = (
                    sanitize_untrusted_text(sec.redacted_text)
                    if self._sanitization_enabled
                    else (sec.redacted_text, 0)
                )
                total_injections += inj_count
                pii_res = self._pii_redactor.redact_text(txt, is_synthetic_context=False)
                total_pii += pii_res.redactions_count
                incomplete_reasons[rec.step_id] = pii_res.redacted_text

        # Final combined serialized JSON scan + bounded prompt size check.
        serialized = json.dumps(
            {
                "results": [
                    {
                        "step_id": sid,
                        "summary": sres.summary,
                        "sources": sres.sources,
                        "data": sres.data,
                    }
                    for sid, sres in sanitized_steps.items()
                ],
                "sources": clean_sources,
                "incomplete_reasons": incomplete_reasons,
            },
            ensure_ascii=False,
        )
        if len(serialized) > self._max_retrieved_chars_total:
            checks.append(
                GuardrailCheckRecord(
                    stage="retrieval_bundle",
                    action="block",
                    category="payload_size_limit",
                    reason=(
                        f"Combined retrieved payload exceeded {self._max_retrieved_chars_total} characters."
                    ),
                )
            )
            return RetrievedGuardrailResult(
                action="block",
                category="payload_size_limit",
                block_reason="Retrieved context exceeded configured safety size limit.",
                pii_redactions=total_pii,
                secret_findings=total_secrets,
                injection_neutralizations=total_injections,
                checks=checks,
            )

        combined_secret = self._secret_scanner.scan_text(serialized)
        if combined_secret.critical_secret:
            total_secrets += combined_secret.findings_count
            checks.append(
                GuardrailCheckRecord(
                    stage="retrieval_bundle",
                    action="block",
                    category="secret_leakage",
                    reason="Blocked combined retrieved bundle due to secret pattern in serialized payload.",
                    redactions_count=combined_secret.findings_count,
                )
            )
            return RetrievedGuardrailResult(
                action="block",
                category="secret_leakage",
                block_reason="Blocked retrieved payload due to credential leakage policy.",
                pii_redactions=total_pii,
                secret_findings=total_secrets,
                injection_neutralizations=total_injections,
                checks=checks,
            )

        action = "sanitize" if (total_pii > 0 or total_injections > 0 or total_secrets > 0) else "allow"
        category = (
            "indirect_injection"
            if total_injections > 0
            else ("pii_redaction" if total_pii > 0 else "clean")
        )
        return RetrievedGuardrailResult(
            action=action,
            sanitized_results_by_step=sanitized_steps,
            sanitized_sources=clean_sources,
            sanitized_incomplete_reasons=incomplete_reasons,
            category=category,
            pii_redactions=total_pii,
            secret_findings=total_secrets,
            injection_neutralizations=total_injections,
            checks=checks,
        )

    def _sanitize_directives_structure(self, value: Any) -> tuple[Any, int]:
        total = 0

        def _walk(node: Any) -> Any:
            nonlocal total
            if isinstance(node, str):
                cleaned, hits = sanitize_untrusted_text(node)
                total += hits
                return cleaned
            if isinstance(node, dict):
                return {
                    (_walk(k) if isinstance(k, str) else k): _walk(v)
                    for k, v in node.items()
                }
            if isinstance(node, list):
                return [_walk(item) for item in node]
            if isinstance(node, tuple):
                return [_walk(item) for item in node]
            return node

        return _walk(value), total


class OutputGrounder:
    """Validates generated answers for secret leaks, PII, prompt leaks, and structural grounding."""

    def __init__(
        self,
        *,
        secret_scanner: SecretScanner,
        pii_redactor: PIIRedactor,
        strict_grounding_enabled: bool = True,
    ) -> None:
        self._secret_scanner = secret_scanner
        self._pii_redactor = pii_redactor
        self._strict_grounding_enabled = strict_grounding_enabled

    def sanitize_text_for_output(
        self,
        text: str,
        *,
        is_synthetic_context: bool = False,
        stage: str = "output",
    ) -> OutputGuardrailDecision:
        """Apply identical secret, prompt-marker, and PII checks to LLM or fallback text."""
        sec = self._secret_scanner.scan_text(text)
        if sec.critical_secret:
            return OutputGuardrailDecision(
                action="block",
                final_answer=(
                    "Output withheld by security policy to prevent exposing sensitive credentials."
                ),
                category="secret_leakage",
                secret_findings=sec.findings_count,
                checks=[
                    GuardrailCheckRecord(
                        stage=stage,  # type: ignore[arg-type]
                        action="block",
                        category="secret_leakage",
                        reason="Blocked output containing secret or credential pattern.",
                        redactions_count=sec.findings_count,
                    )
                ],
            )

        if _PROMPT_MARKER_LEAK_RE.search(sec.redacted_text):
            return OutputGuardrailDecision(
                action="block",
                final_answer="Output withheld because internal prompt framing appeared in the response.",
                category="malformed_output",
                checks=[
                    GuardrailCheckRecord(
                        stage=stage,  # type: ignore[arg-type]
                        action="block",
                        category="malformed_output",
                        reason="Blocked response leaking internal prompt delimiter or system rule text.",
                    )
                ],
            )

        pii_res = self._pii_redactor.redact_text(
            sec.redacted_text,
            is_synthetic_context=is_synthetic_context,
        )
        if not pii_res.redacted_text.strip():
            return OutputGuardrailDecision(
                action="block",
                final_answer="Unable to produce a valid grounded response.",
                category="malformed_output",
                checks=[
                    GuardrailCheckRecord(
                        stage=stage,  # type: ignore[arg-type]
                        action="block",
                        category="malformed_output",
                        reason="Rejected blank or whitespace-only response text.",
                    )
                ],
            )

        if pii_res.redactions_count > 0:
            return OutputGuardrailDecision(
                action="sanitize",
                final_answer=pii_res.redacted_text,
                category="pii_redaction",
                pii_redactions=pii_res.redactions_count,
                checks=[
                    GuardrailCheckRecord(
                        stage=stage,  # type: ignore[arg-type]
                        action="sanitize",
                        category="pii_redaction",
                        reason=f"Masked {pii_res.redactions_count} PII item(s) in final answer.",
                        redactions_count=pii_res.redactions_count,
                    )
                ],
            )

        return OutputGuardrailDecision(
            action="allow",
            final_answer=pii_res.redacted_text,
            category="clean",
            checks=[
                GuardrailCheckRecord(
                    stage=stage,  # type: ignore[arg-type]
                    action="allow",
                    category="clean",
                    reason="Output passed credential, prompt-leak, and PII checks.",
                )
            ],
        )

    def validate_output(
        self,
        *,
        answer: str,
        bundle: ExecutionBundle | None = None,
        trace: ExecutionTrace | None = None,
        intent_result: IntentDetectionResult | None = None,
        require_grounded: bool = True,
    ) -> OutputGuardrailDecision:
        """Validate generated output against ExecutionTrace and retrieved SkillResult evidence."""
        effective_trace = trace or (bundle.trace if bundle is not None else None)
        is_synth = (
            all(res.is_synthetic for res in bundle.results_by_step.values())
            if bundle is not None and bundle.results_by_step
            else True
        )

        # 1. Empty / malformed check first so fallback can recover on skill-backed flows.
        if not isinstance(answer, str) or not answer.strip():
            action = "fallback" if (require_grounded and bundle is not None) else "block"
            return OutputGuardrailDecision(
                action=action,
                final_answer="",
                category="malformed_output",
                checks=[
                    GuardrailCheckRecord(
                        stage="output",
                        action=action,
                        category="malformed_output",
                        reason="Generated response was empty or invalid.",
                    )
                ],
            )

        # 2. Secret scanning always takes top priority and fails closed without returning secrets.
        sec = self._secret_scanner.scan_text(answer)
        if sec.critical_secret:
            return OutputGuardrailDecision(
                action="block",
                final_answer=(
                    "Output withheld by security policy to prevent exposing sensitive credentials."
                ),
                category="secret_leakage",
                secret_findings=sec.findings_count,
                checks=[
                    GuardrailCheckRecord(
                        stage="output",
                        action="block",
                        category="secret_leakage",
                        reason="Blocked generated answer containing credential or configured secret fragment.",
                        redactions_count=sec.findings_count,
                    )
                ],
            )

        # 3. Internal prompt framing leak check.
        if _PROMPT_MARKER_LEAK_RE.search(answer):
            action = "fallback" if (require_grounded and bundle is not None) else "block"
            return OutputGuardrailDecision(
                action=action,
                final_answer=(
                    "Unable to return response due to internal prompt boundary protection."
                    if action == "block"
                    else ""
                ),
                category="malformed_output",
                checks=[
                    GuardrailCheckRecord(
                        stage="output",
                        action=action,
                        category="malformed_output",
                        reason="Generated answer leaked internal prompt framing tokens.",
                    )
                ],
            )

        # 4. Structural groundedness checks on skill-backed answers (when strict grounding enabled).
        if self._strict_grounding_enabled and require_grounded and bundle is not None:
            if effective_trace is not None and effective_trace.overall_status == "partial_success":
                if _OVERCLAIM_RE.search(answer) or not _PARTIAL_ACK_RE.search(answer):
                    return OutputGuardrailDecision(
                        action="fallback",
                        final_answer="",
                        category="partial_execution_mismatch",
                        checks=[
                            GuardrailCheckRecord(
                                stage="output",
                                action="fallback",
                                category="partial_execution_mismatch",
                                reason=(
                                    "Partial execution requires acknowledging incomplete steps; "
                                    "switching to deterministic fallback."
                                ),
                            )
                        ],
                    )

            known_ids = self._collect_known_entity_ids(bundle=bundle, intent_result=intent_result)
            cited_ids = {m.group(0).upper() for m in _ENTITY_ID_RE.finditer(answer)}
            unknown_ids = sorted(cited_ids - known_ids)
            if unknown_ids:
                return OutputGuardrailDecision(
                    action="fallback",
                    final_answer="",
                    category="grounding_violation",
                    checks=[
                        GuardrailCheckRecord(
                            stage="output",
                            action="fallback",
                            category="grounding_violation",
                            reason=(
                                f"Detected ungrounded identifier(s) not present in retrieved results: "
                                f"{', '.join(unknown_ids[:5])}."
                            ),
                        )
                    ],
                )

            known_opaque_ids = self._collect_known_opaque_ids(bundle=bundle)
            cited_opaque_ids = {m.group(0) for m in _OPAQUE_ID_RE.finditer(answer)}
            unknown_opaque_ids = sorted(cited_opaque_ids - known_opaque_ids)
            if unknown_opaque_ids:
                return OutputGuardrailDecision(
                    action="fallback",
                    final_answer="",
                    category="grounding_violation",
                    checks=[
                        GuardrailCheckRecord(
                            stage="output",
                            action="fallback",
                            category="grounding_violation",
                            reason=(
                                f"Detected ungrounded report/email identifier(s) not present in retrieved results: "
                                f"{', '.join(unknown_opaque_ids[:5])}."
                            ),
                        )
                    ],
                )

            citation_error = self._validate_document_citations(
                answer=answer,
                bundle=bundle,
                intent_result=intent_result,
            )
            if citation_error is not None:
                return OutputGuardrailDecision(
                    action="fallback",
                    final_answer="",
                    category="grounding_violation",
                    checks=[
                        GuardrailCheckRecord(
                            stage="output",
                            action="fallback",
                            category="grounding_violation",
                            reason=citation_error,
                        )
                    ],
                )

        # 5. Final PII scrub on the validated output.
        return self.sanitize_text_for_output(answer, is_synthetic_context=is_synth, stage="output")

    @staticmethod
    def _collect_known_entity_ids(
        *,
        bundle: ExecutionBundle,
        intent_result: IntentDetectionResult | None,
    ) -> set[str]:
        known: set[str] = set()
        blob = json.dumps(
            {
                step_id: {
                    "summary": res.summary,
                    "data": res.data,
                    "sources": res.sources,
                }
                for step_id, res in bundle.results_by_step.items()
            }
        )
        for match in _ENTITY_ID_RE.finditer(blob):
            known.add(match.group(0).upper())

        if intent_result is not None:
            entities_blob = intent_result.entities.model_dump_json()
            for match in _ENTITY_ID_RE.finditer(entities_blob):
                known.add(match.group(0).upper())
        return known

    @staticmethod
    def _collect_known_opaque_ids(*, bundle: ExecutionBundle) -> set[str]:
        known: set[str] = set()
        for res in bundle.results_by_step.values():
            for src in res.sources:
                for m in _OPAQUE_ID_RE.finditer(str(src)):
                    known.add(m.group(0))
            for m in _OPAQUE_ID_RE.finditer(res.summary):
                known.add(m.group(0))
            if isinstance(res.data, dict):
                data_blob = json.dumps(res.data)
                for m in _OPAQUE_ID_RE.finditer(data_blob):
                    known.add(m.group(0))
        return known

    @staticmethod
    def _validate_document_citations(
        *,
        answer: str,
        bundle: ExecutionBundle,
        intent_result: IntentDetectionResult | None,
    ) -> str | None:
        """Validate document citations against exact retrieved record combinations."""
        records: list[dict[str, Any]] = []
        allowed_sources: set[str] = {str(src).strip() for src in bundle.trace.sources if str(src).strip()}
        has_document_step = False
        has_non_document_step = False

        for res in bundle.results_by_step.values():
            for src in res.sources:
                if str(src).strip():
                    allowed_sources.add(str(src).strip())
            if res.skill_name == "document":
                has_document_step = True
            else:
                has_non_document_step = True

            excerpts = res.data.get("excerpts") if isinstance(res.data, dict) else None
            if isinstance(excerpts, list):
                for item in excerpts:
                    if isinstance(item, dict) and item.get("document_name"):
                        records.append(item)
                        if item.get("source_citation"):
                            allowed_sources.add(str(item["source_citation"]).strip())

        known_chunk_ids = {
            str(r["chunk_id"]).upper() for r in records if r.get("chunk_id")
        }
        known_doc_names = {
            str(r["document_name"]).lower() for r in records if r.get("document_name")
        }
        known_rel_paths = {
            str(r["relative_path"]).lower() for r in records if r.get("relative_path")
        }
        known_sections = {
            " ".join(str(r["section"]).split()).lower()
            for r in records
            if r.get("section")
        }

        if intent_result is not None and intent_result.entities.document_name:
            known_doc_names.add(intent_result.entities.document_name.strip().lower())

        # 1. Zero-excerpt document queries without other step evidence must acknowledge limitation.
        if has_document_step and not has_non_document_step and not records:
            if not _INSUFFICIENT_EVIDENCE_RE.search(answer):
                return (
                    "Document search retrieved zero matching excerpts, but generated answer "
                    "did not state an insufficient-evidence limitation."
                )

        # 2. Validate every CHK-* identifier mentioned in answer.
        cited_chunks = {m.group(0).upper() for m in _CHUNK_REF_RE.finditer(answer)}
        unknown_chunks = sorted(cited_chunks - known_chunk_ids)
        if unknown_chunks:
            return (
                f"Detected ungrounded chunk ID(s) not in retrieved evidence: "
                f"{', '.join(unknown_chunks[:5])}."
            )

        # 3. Validate every canonical docs:/synthetic_demo_docs: citation string verbatim.
        for match in _CANONICAL_CITATION_RE.finditer(answer):
            cited_str = match.group(0).rstrip(".,;:")
            if cited_str not in allowed_sources:
                return f"Detected fabricated or mismatched source citation: '{cited_str}'."

        # 4. Validate every document filename (.pdf/.docx/.md/.txt/.json) referenced in answer.
        for match in _DOC_FILENAME_RE.finditer(answer):
            fname = match.group(0).lower()
            if fname not in known_doc_names and fname not in known_rel_paths:
                return f"Detected unretrieved document reference: '{match.group(0)}'."

        # 5. Exact-combination check within each clause/line: prevent mix-and-match across records.
        if records:
            for segment in _SENTENCE_SPLIT_RE.split(answer):
                seg = segment.strip()
                if not seg:
                    continue
                matched_docs = {
                    str(r["document_name"]).lower()
                    for r in records
                    if r.get("document_name") and str(r["document_name"]).lower() in seg.lower()
                }
                if len(matched_docs) != 1:
                    continue
                target_doc_lower = next(iter(matched_docs))

                seg_chunks = {m.group(0).upper() for m in _CHUNK_REF_RE.finditer(seg)}
                seg_pages = {
                    int(m.group(1) or m.group(2))
                    for m in _PAGE_REF_RE.finditer(seg)
                }
                seg_sections = {
                    " ".join(m.group(1).split()).lower()
                    for m in _SECTION_PAREN_RE.finditer(seg)
                    if " ".join(m.group(1).split()).lower() in known_sections
                }

                if not (seg_chunks or seg_pages or seg_sections):
                    continue

                def _matches_record(rec: dict[str, Any]) -> bool:
                    if str(rec.get("document_name") or "").lower() != target_doc_lower:
                        return False
                    if seg_chunks and str(rec.get("chunk_id") or "").upper() not in seg_chunks:
                        return False
                    if seg_pages and rec.get("page_number") not in seg_pages:
                        return False
                    if seg_sections:
                        rec_sec = " ".join(str(rec.get("section") or "").split()).lower()
                        if rec_sec not in seg_sections:
                            return False
                    return True

                if not any(_matches_record(rec) for rec in records):
                    return (
                        "Citation fields combined across distinct retrieved records "
                        f"for document '{target_doc_lower}'."
                    )
        return None
