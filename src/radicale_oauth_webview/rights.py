"""Radicale rights backend: ``owner_only``, and no writing with a read-only app password.

Enable with::

    [rights]
    type = radicale_oauth_webview.rights

The auth plugin, radicale_oauth_webview.auth, puts a login with a read-only app password
in the group READ_ONLY_GROUP, and accepts such a password only with this backend. A
login in that group gets no more than the read permissions ``owner_only`` would give it,
so it can't reach anything ``owner_only`` keeps from the user.
"""

from radicale.rights import owner_only

READ_ONLY_GROUP = "rowv-read-only"
# Every other permission is dropped, also ones a later Radicale may add.
_READ_PERMISSIONS = "Rr"


class Rights(owner_only.Rights):
    def authorization(self, user, *args):
        # Radicale 3.9 passes (user_groups, path), older versions only (path), and the
        # auth plugin refuses read-only passwords on those. Arguments that a later
        # version adds after these must not turn the filter off.
        permissions = super().authorization(user, *args)
        if len(args) > 1 and READ_ONLY_GROUP in args[0]:
            return "".join(p for p in permissions if p in _READ_PERMISSIONS)
        return permissions
