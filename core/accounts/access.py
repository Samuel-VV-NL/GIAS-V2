# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Which workspace a visitor may open (#91).

The workspace id in the link (gias_cid) used to be the only key: whoever had
the link had the workspace. Now an owned workspace opens only for its owner;
a guest workspace still opens for anyone with its link, as before accounts.
Who the visitor is comes from the frontend (the sign-in proxy's user, or None
for a guest); this module only decides.
"""

import uuid

from core.accounts import store
from core.utils.session_context import CLIENT_TOKEN_RE


def open_workspace(token: str | None, user: str | None) -> str:
    """The workspace this visitor opens for the link token `token`.

    Guest: the token's workspace if it is a valid guest one, else a fresh id.
    Signed-in user: the token's workspace if they own it, else their personal
    workspace. On first sign-in that is the guest workspace they were in (#92),
    so searches and usage from before sign-in count for the account; a user
    who already has a workspace goes to it and the guest one stays a guest's.
    """
    valid = token if isinstance(token, str) and CLIENT_TOKEN_RE.fullmatch(token) else None
    owner = store.owner_of(valid) if valid else None
    if user is None:
        return valid if valid and owner is None else uuid.uuid4().hex
    if valid and owner == user:
        workspace = valid
    elif valid and owner is None and store.workspace_of(user) is None:
        # None only if another account claimed it a moment ago.
        workspace = store.claim(user, valid) or store.claim(user, uuid.uuid4().hex)
    else:
        # A fresh id is never owned, so claim() returns it, or the personal
        # workspace another tab of this user created a moment ago.
        workspace = store.workspace_of(user) or store.claim(user, uuid.uuid4().hex)
    store.touch(workspace)
    return workspace
