"""Cached loader and typed query helpers for the shared synthetic workplace dataset."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_DEFAULT_DATASET_PATH = _BACKEND_DIR / "data" / "synthetic" / "dataset.json"
_DEFAULT_POLICIES_DIR = _BACKEND_DIR / "data" / "synthetic" / "policies"


@dataclass(frozen=True, slots=True)
class WorkplaceDataset:
    """In-memory snapshot of the deterministic synthetic enterprise dataset."""

    metadata: dict[str, Any]
    departments: tuple[dict[str, Any], ...]
    employees: tuple[dict[str, Any], ...]
    projects: tuple[dict[str, Any], ...]
    project_assignments: tuple[dict[str, Any], ...]
    tasks: tuple[dict[str, Any], ...]
    timesheets: tuple[dict[str, Any], ...]
    policies: tuple[dict[str, Any], ...]


@lru_cache(maxsize=4)
def load_workplace_dataset(
    dataset_path: str | None = None,
    policies_dir: str | None = None,
) -> WorkplaceDataset | None:
    """Load the shared deterministic synthetic dataset and policies from disk."""
    ds_file = Path(dataset_path) if dataset_path else _DEFAULT_DATASET_PATH
    pol_dir = Path(policies_dir) if policies_dir else _DEFAULT_POLICIES_DIR
    if not ds_file.is_file():
        return None

    raw = json.loads(ds_file.read_text(encoding="utf-8"))
    policies_list: list[dict[str, Any]] = []
    meta_by_name = {
        entry["filename"]: entry for entry in raw.get("policies_meta", ()) if "filename" in entry
    }

    if pol_dir.is_dir():
        for md_path in sorted(pol_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8").strip()
            meta = meta_by_name.get(md_path.name, {})
            policies_list.append(
                {
                    "document_name": md_path.name,
                    "title": meta.get("title", md_path.stem.replace("_", " ")),
                    "policy_topic": meta.get("topic", md_path.stem.lower()),
                    "section": "Full Policy Overview",
                    "excerpt": text[:900],
                    "full_text": text,
                    "relevance_score": 0.94,
                    "is_synthetic": True,
                }
            )

    return WorkplaceDataset(
        metadata=dict(raw.get("metadata", {})),
        departments=tuple(raw.get("departments", ())),
        employees=tuple(raw.get("employees", ())),
        projects=tuple(raw.get("projects", ())),
        project_assignments=tuple(raw.get("project_assignments", ())),
        tasks=tuple(raw.get("tasks", ())),
        timesheets=tuple(raw.get("timesheets", ())),
        policies=tuple(policies_list),
    )


def clear_workplace_dataset_cache() -> None:
    """Clear the cached synthetic dataset (useful after regenerating fixtures)."""
    load_workplace_dataset.cache_clear()
