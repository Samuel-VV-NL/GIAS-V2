# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""User accounts (epic #28): which account owns which workspace. Framework-neutral: no UI imports."""

from core.accounts.store import claim, owned_workspaces, owner_of, touch, workspace_of

__all__ = ["claim", "owned_workspaces", "owner_of", "touch", "workspace_of"]
