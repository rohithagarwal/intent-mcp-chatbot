"""Secure download endpoints for generated report artifacts."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.api.dependencies import get_request_execution_context
from app.reports.storage import (
    ArtifactAccessError,
    ArtifactNotFoundError,
    SecureArtifactStore,
)
from app.skills.schemas import ExecutionContext

router = APIRouter(prefix="/api/v1/reports", tags=["Report Artifacts"])


def get_artifact_store(request: Request) -> SecureArtifactStore:
    """Return the lifecycle-managed SecureArtifactStore from application state."""
    store: SecureArtifactStore | None = getattr(request.app.state, "artifact_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Report artifact storage is unavailable.",
        )
    return store


@router.get(
    "/{artifact_id}/download",
    summary="Download Generated Report Artifact",
    description=(
        "Retrieve a generated report binary or text file using its opaque artifact ID. "
        "Requires server-derived report generation permission and validates integrity."
    ),
)
async def download_report_artifact(
    artifact_id: str,
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
    artifact_store: SecureArtifactStore = Depends(get_artifact_store),
) -> Response:
    """Authorize download, enforce non-symlink root containment, and stream verified bytes."""
    if "reports:generate" not in context.granted_permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: 'reports:generate' permission is required to download report artifacts.",
        )

    if context.principal_id and context.authenticated:
        owner_principal = context.principal_id
    elif request.app.state.settings.app_env in {"production", "staging"}:
        raise HTTPException(status_code=401, detail="Authenticated principal is required to download report artifacts.")
    elif context.principal_id is None:
        # Local synthetic/test contexts use a fixed non-user namespace. Staging
        # and production contexts are rejected before artifact access.
        owner_principal = "local-demo"
    else:
        raise HTTPException(status_code=401, detail="Authenticated principal is required to download report artifacts.")

    try:
        meta, raw_bytes = artifact_store.read_artifact_bytes(artifact_id, owner_principal=owner_principal)
    except ArtifactNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested report artifact was not found.",
        ) from exc
    except ArtifactAccessError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Report artifact access denied or integrity check failed.",
        ) from exc

    return Response(
        content=raw_bytes,
        media_type=meta.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{meta.filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "X-Artifact-SHA256": meta.sha256,
        },
    )
