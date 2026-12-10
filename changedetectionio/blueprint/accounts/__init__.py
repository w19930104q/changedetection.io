from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_babel import gettext

from changedetectionio import permissions
from changedetectionio.auth_decorator import login_optionally_required


def construct_admin_blueprint(datastore):  # noqa: C901 - Flask view functions keep route handlers readable locally
    blueprint = Blueprint("accounts", __name__, template_folder="templates")

    def require_admin():
        if not permissions.is_admin(datastore):
            abort(403)

    @blueprint.before_request
    @login_optionally_required
    def before_request():
        if not permissions.multi_user_enabled(datastore) or not permissions.is_admin(datastore):
            abort(403)

    @blueprint.get("/admin/users")
    def users():
        users = []
        for user_id, user in sorted(datastore.data.get("users", {}).items()):
            users.append({
                "id": user_id,
                "role": user.get("role"),
                "active": user.get("active", True),
                "owned_count": len(datastore.data.get("user_watch_index", {}).get(user_id, set())),
                "shared_count": len(datastore.data.get("shared_watch_index", {}).get(user_id, set())),
            })
        return render_template("admin_users.html", users=users, extra_title=" - " + gettext("Users"))

    @blueprint.post("/admin/users")
    def create_user():
        require_admin()
        user_id = request.form.get("user_id", "")
        password = request.form.get("password", "")
        role = request.form.get("role", permissions.USER_ROLE)
        try:
            user = permissions.create_user(datastore, user_id, password, role)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash(gettext("User created. API key (shown once): %s") % user["api_key_plaintext_once"], "notice")
        return redirect(url_for("accounts.users"))

    @blueprint.post("/admin/users/<user_id>/delete")
    def delete_user(user_id):
        require_admin()
        transfer_to = permissions.normalize_user_id(request.form.get("transfer_to")) or None
        try:
            deleted = permissions.delete_user(datastore, user_id, transfer_to=transfer_to)
        except (KeyError, ValueError) as exc:
            flash(str(exc), "error")
        else:
            if transfer_to:
                flash(gettext("User deleted; watches transferred to %s.") % transfer_to)
            else:
                flash(gettext("User deleted; %s owned watches and their shares were hard deleted.") % len(deleted))
        return redirect(url_for("accounts.users"))

    @blueprint.post("/admin/users/<user_id>/reset-api-key")
    def reset_api_key(user_id):
        require_admin()
        try:
            api_key = permissions.reset_api_key(datastore, user_id)
        except KeyError as exc:
            flash(str(exc), "error")
        else:
            flash(gettext("New API key (shown once): %s") % api_key, "notice")
        return redirect(url_for("accounts.users"))

    return blueprint


def construct_share_blueprint(datastore):
    blueprint = Blueprint("shares", __name__)

    @blueprint.post("/shares/<uuid_str:uuid>")
    @login_optionally_required
    def share_watch(uuid):
        if not permissions.can_write_watch(datastore, uuid):
            abort(403)
        recipient = permissions.normalize_user_id(request.form.get("recipient_id"))
        try:
            permissions.share_watch(datastore, uuid, recipient)
        except (PermissionError, ValueError) as exc:
            flash(str(exc), "error")
        else:
            flash(gettext("Read-only access shared with %s.") % recipient)
        return redirect(request.referrer or url_for("watchlist.index"))

    @blueprint.post("/shares/<uuid_str:uuid>/revoke")
    @login_optionally_required
    def revoke_share(uuid):
        if not permissions.can_write_watch(datastore, uuid):
            abort(403)
        recipient = permissions.normalize_user_id(request.form.get("recipient_id"))
        try:
            permissions.revoke_watch_share(datastore, uuid, recipient)
        except (PermissionError, ValueError) as exc:
            flash(str(exc), "error")
        else:
            flash(gettext("Share for %s revoked.") % recipient)
        return redirect(request.referrer or url_for("watchlist.index"))

    return blueprint
