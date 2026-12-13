"""Multi-workspace registry and lifecycle management (Phase 1)."""

from casegraph.workspaces.manager import (
    InvalidWorkspaceInputError,
    WorkspaceArchivedError,
    WorkspaceConflictError,
    WorkspaceHandle,
    WorkspaceManager,
    WorkspaceMeta,
    WorkspaceNotFoundError,
    slugify_name,
    validate_slug,
    validate_workspace_id,
)

__all__ = [
    "InvalidWorkspaceInputError",
    "WorkspaceArchivedError",
    "WorkspaceConflictError",
    "WorkspaceHandle",
    "WorkspaceManager",
    "WorkspaceMeta",
    "WorkspaceNotFoundError",
    "slugify_name",
    "validate_slug",
    "validate_workspace_id",
]
