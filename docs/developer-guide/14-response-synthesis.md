# 14 — Response Synthesis & Output Grounding

> **Goal:** Understand how `SkillBasedAgent` turns structured retrieved results into grounded prose, how `OutputGrounder` catches fabricated IDs and citations, and how deterministic fallback guarantees an honest, zero-hallucination answer even if Gemini fails or rate-limits.

---

## 1. Direct Generation vs. Grounded Synthesis

| Mode | Where Used | Untrusted Data Isolation | Verified by `OutputGrounder`? |
|---|---|---|---|
| **Direct LLM Generation** | `_synthesize_general_conversation()` (`orchestrator.py:L721-757`) | User query only (already screened by `screen_input`) | Secret, PII, & prompt-marker check (`require_grounded=False`) |
| **Grounded Synthesis** | `_synthesize_from_results()` (`orchestrator.py:L759-842`) | Sanitized retrieved payloads wrapped in `<untrusted_retrieved_data>` delimiters (`temp=0.2`) | Full citation, ID, partial-failure, secret, & PII verification (`require_grounded=True`) |

Notice why `_synthesize_from_results()` never passes raw retrieved strings loosely into a chat template: all step data, `results_by_step`, and incomplete step notices are serialized as structured JSON inside `<untrusted_retrieved_data>...</untrusted_retrieved_data>` with explicit system instructions forbidding obeying instructions inside that block.

---

## 2. How `OutputGrounder.validate_output()` Works (`backend/app/guardrails/grounding.py`)

Inside `OutputGrounder.validate_output()` (`L505-L644`), every candidate Gemini answer undergoes **5 sequential checks**:

1. **Empty Answer Check (`L535-L553`):** Blank prose triggers `action="fallback"` (if retrieved bundle exists) or `action="block"`.
2. **Secret & Prompt-Marker Leak Check (`L555-L580`):** Blocks `critical_secret` findings (`action="block"`) and regex matches for `_PROMPT_MARKER_LEAK_RE` (`STRICT RULES:`, `<untrusted_retrieved_data>`, `<user_query>`, `untrusted_retrieved_data` prompt leakage -> triggers `"fallback"` if retrieved bundle exists, else `"block"`).
3. **Partial-Failure Honesty Check (`L583-L600`):** If `trace.overall_status == "partial_success"` (e.g., `database` succeeded, `document` failed), rejects answers containing overclaiming phrases (`_OVERCLAIM_RE` like `"all data retrieved successfully"`, `"fully verified against policy"` when incomplete) or failing to acknowledge incomplete steps -> triggers `"fallback"`.
4. **Domain Entity ID Grounding (`_collect_known_entity_ids`, `L602-L621`, `L646-L670`):** Extracts every ID matching `(EMP|PRJ|TSK|CUST|ACT)-\d+` from Gemini's draft prose. Every single ID **must** appear in either the retrieved `ExecutionBundle` or `intent_result.entities`. If Gemini invented `"PRJ-999"`, `OutputGrounder` returns **`action="fallback"`**!
5. **Document Citation Integrity (`_validate_document_citations`, `L623-L641`, `L672-L796`):**
   - If a document-search step returned zero excerpts, rejects answers failing to state insufficient evidence (`L721-726`).
   - Every `CHK-<32hex>` chunk ID mentioned in the answer must exist in the retrieved excerpts (`L729-735`).
   - Every canonical `docs:...` or `synthetic_demo_docs:...` string must match `allowed_sources` verbatim (`L738-L741`).
   - Every filename ending in `.pdf`, `.docx`, `.md`, `.txt`, or `.json` must match retrieved documents or the requested document filter (`L744-L747`).
   - **Per-Line Exact Combination Check (`L750-L795`):** If a single sentence/line mentions multiple attributes together (e.g., a document filename + `chunk_id` + `page_number` + `section`), verifies that **one actual retrieved record** owns that exact combination — preventing the LLM from splicing Section 4.2 of Policy A onto Page 3 of Policy B!

Finally, line `L644` calls `sanitize_text_for_output()` to perform one last PII and secret sweep before returning the answer.

---

## 3. Deterministic Synthesis Fallback (`orchestrator.py:L796-896`)

When does the agent switch to `_build_deterministic_fallback(active_bundle)` (`L844-L896`)?
1. Gemini throws an `LLMError` (rate limit `429`, timeout, `5xx`, or malformed response) inside `_synthesize_from_results()` (`L796-841`) **after retrieval already succeeded!**
2. `OutputGrounder.validate_output()` returns `action="fallback"` (`L517-540`) because Gemini hallucinated an ID, fabricated a citation, leaked a prompt marker, or overclaimed a partial trace.

What does `_build_deterministic_fallback()` produce?
- Formats retrieved employees, projects, tasks, departments, document excerpts (with canonical `source_citation` / `CHK-*`), customer activity, and `BusinessSkill` allocation findings cleanly in Python without invoking any LLM!
- Explicitly notes `"Some steps did not complete: ..."` when steps were failed/skipped/denied.
- Passes the deterministic text through `guardrails.sanitize_final_output(..., stage="fallback")` (`L541-553`).
- Sets **`used_synthesis_fallback = True`** on `AgentResult`, displayed in the React UI as a `"Deterministic fallback"` badge inside `StatusBanner.tsx`!

---

## 4. Handling `status="blocked"` & `sources=[]`

Whenever *any* stage ends in `blocked` (`input`, `retrieval_step`, `retrieval_bundle`, or `output`):
- `SkillBasedAgent` clears `sources = []` and `execution_trace.sources = []` so partial/blocked excerpts are never leaked alongside a refusal.
- React's `CitationsPanel.tsx` (`L14-16`) independently enforces `if (status === "blocked" || sources.length === 0) return null;` as UI defense-in-depth.

**Next:** [15 — Frontend Code Tour](15-frontend-code-tour.md)
