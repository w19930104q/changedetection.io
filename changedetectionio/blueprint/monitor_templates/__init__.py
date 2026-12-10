from flask import Blueprint, render_template, request, redirect, url_for, flash
from flask_babel import gettext
from loguru import logger
from wtforms import ValidationError

from changedetectionio.auth_decorator import login_optionally_required
from changedetectionio.monitor_templates import MonitorTemplateError, normalize_template_config
from changedetectionio.notification import valid_notification_formats
from changedetectionio.validate_url import is_safe_valid_url


LIST_FORM_FIELDS = (
    "notification_urls",
    "include_filters",
    "subtractive_selectors",
    "ignore_text",
    "trigger_text",
    "text_should_not_be_present",
    "extract_text",
    "extract_lines_containing",
)

CHECKBOX_FORM_FIELDS = (
    "notification_muted",
    "notification_screenshot",
    "filter_failure_notification_send",
    "trim_text_whitespace",
    "sort_text_alphabetically",
    "remove_duplicate_lines",
    "check_unique_lines",
    "filter_text_added",
    "filter_text_removed",
    "filter_text_replaced",
)


def _lines(form, field_name):
    return [line.strip() for line in form.get(field_name, "").splitlines() if line.strip()]


def _is_checked(form, field_name):
    return (form.get(field_name) or "").strip().lower() in {"1", "true", "yes", "on", "y"}


def config_from_form(form):
    """Parse the management page's plain textareas/checkboxes into template config."""
    raw_config = {field: _lines(form, field) for field in LIST_FORM_FIELDS}
    raw_config["headers"] = form.get("headers", "")
    for field in CHECKBOX_FORM_FIELDS:
        raw_config[field] = _is_checked(form, field)

    strip_value = (form.get("strip_ignored_lines") or "").strip().lower()
    raw_config["strip_ignored_lines"] = {
        "true": True,
        "false": False,
    }.get(strip_value)

    raw_config["notification_title"] = form.get("notification_title", "")
    raw_config["notification_body"] = form.get("notification_body", "")
    raw_config["notification_format"] = form.get("notification_format", "System default")
    return normalize_template_config(raw_config)


def validate_template_config(config):
    """Validate Apprise URLs and Jinja syntax in a template config."""
    from changedetectionio.notification import valid_notification_formats
    from changedetectionio.api.Notifications import validate_notification_urls
    from changedetectionio.api.Watch import validate_jinja2_templates

    notification_format = config.get("notification_format")
    if notification_format is not None and notification_format not in valid_notification_formats:
        return f"Invalid notification format: {notification_format}"

    try:
        validate_notification_urls(config.get("notification_urls", []))
    except ValidationError as e:
        return str(e)

    return validate_jinja2_templates(config)


def form_values_from_template(template=None, submitted=None):
    """Build the textarea/select values used by the template editor."""
    submitted = submitted or {}
    config = (template or {}).get("config", {}) if template else {}

    values = {
        "name": submitted.get("name") if "name" in submitted else (template or {}).get("name", ""),
        "description": submitted.get("description") if "description" in submitted else (template or {}).get("description", ""),
        "notification_title": submitted.get("notification_title", "") if submitted else config.get("notification_title") or "",
        "notification_body": submitted.get("notification_body", "") if submitted else config.get("notification_body") or "",
        "notification_format": submitted.get("notification_format", "") if submitted else config.get("notification_format", "System default"),
        "headers": submitted.get("headers", "") if submitted else "\n".join(
            f"{key}: {value}" for key, value in (config.get("headers") or {}).items()
        ),
        "strip_ignored_lines": submitted.get("strip_ignored_lines", "") if submitted else (
            "" if config.get("strip_ignored_lines") is None else str(bool(config.get("strip_ignored_lines"))).lower()
        ),
    }

    for field in LIST_FORM_FIELDS:
        if field in submitted:
            values[field] = submitted.get(field, "")
        else:
            values[field] = "\n".join(config.get(field) or [])

    for field in CHECKBOX_FORM_FIELDS:
        if field in submitted:
            values[field] = _is_checked(submitted, field)
        else:
            values[field] = bool(config.get(field))

    return values


def construct_blueprint(datastore, update_q=None, queuedWatchMetaData=None):
    monitor_templates_blueprint = Blueprint(
        "monitor_templates", __name__, template_folder="templates"
    )

    def _queue_if_available(new_uuid):
        if update_q is None or queuedWatchMetaData is None:
            return
        try:
            from changedetectionio import worker_pool
            worker_pool.queue_item_async_safe(
                update_q,
                queuedWatchMetaData.PrioritizedItem(priority=1, item={"uuid": new_uuid}),
            )
        except Exception as e:
            logger.debug(f"Could not queue watch created from template: {e}")

    @monitor_templates_blueprint.route("/", methods=["GET"])
    @login_optionally_required
    def index():
        templates = datastore.list_monitor_templates()
        return render_template(
            "monitor_templates/index.html",
            extra_title=f" - {gettext('Monitor templates')}",
            templates=templates,
            notification_formats=valid_notification_formats,
        )

    @monitor_templates_blueprint.route("/new", methods=["GET", "POST"])
    @login_optionally_required
    def new_template():
        if request.method == "GET":
            values = form_values_from_template()
            return render_template(
                "monitor_templates/form.html",
                extra_title=f" - {gettext('New monitor template')}",
                template=None,
                values=values,
                errors={},
                notification_formats=valid_notification_formats,
            )

        try:
            config = config_from_form(request.form)
            validation_error = validate_template_config(config)
            if validation_error:
                raise MonitorTemplateError(validation_error)
            template = datastore.add_monitor_template(
                name=request.form.get("name", ""),
                description=request.form.get("description", ""),
                config=config,
            )
        except MonitorTemplateError as e:
            flash(str(e), "error")
            values = form_values_from_template(submitted=request.form)
            return render_template(
                "monitor_templates/form.html",
                extra_title=f" - {gettext('New monitor template')}",
                template=None,
                values=values,
                errors={"form": str(e)},
                notification_formats=valid_notification_formats,
            ), 400

        flash(gettext("Monitor template saved. New monitors can use it; existing monitors are unchanged."))
        return redirect(url_for("monitor_templates.index"))

    @monitor_templates_blueprint.route("/<uuid_str:template_id>/edit", methods=["GET", "POST"])
    @login_optionally_required
    def edit_template(template_id):
        template = datastore.get_monitor_template(template_id)
        if not template:
            flash(gettext("Monitor template not found."), "error")
            return redirect(url_for("monitor_templates.index"))

        if request.method == "GET":
            values = form_values_from_template(template=template)
            return render_template(
                "monitor_templates/form.html",
                extra_title=f" - {gettext('Edit monitor template')}",
                template=template,
                values=values,
                errors={},
                notification_formats=valid_notification_formats,
            )

        try:
            config = config_from_form(request.form)
            validation_error = validate_template_config(config)
            if validation_error:
                raise MonitorTemplateError(validation_error)
            template = datastore.update_monitor_template(template_id, {
                "name": request.form.get("name", ""),
                "description": request.form.get("description", ""),
                "config": config,
            })
        except MonitorTemplateError as e:
            flash(str(e), "error")
            values = form_values_from_template(template=template, submitted=request.form)
            return render_template(
                "monitor_templates/form.html",
                extra_title=f" - {gettext('Edit monitor template')}",
                template=template,
                values=values,
                errors={"form": str(e)},
                notification_formats=valid_notification_formats,
            ), 400

        flash(gettext("Monitor template updated. Watches already created from it keep their own configuration."))
        return redirect(url_for("monitor_templates.index"))

    @monitor_templates_blueprint.route("/<uuid_str:template_id>/delete", methods=["POST"])
    @login_optionally_required
    def delete_template(template_id):
        if datastore.delete_monitor_template(template_id):
            flash(gettext("Monitor template deleted."))
        else:
            flash(gettext("Monitor template not found."), "error")
        return redirect(url_for("monitor_templates.index"))

    @monitor_templates_blueprint.route("/from-watch/<uuid_str:watch_uuid>", methods=["POST"])
    @login_optionally_required
    def save_from_watch(watch_uuid):
        template = datastore.save_monitor_template_from_watch(
            watch_uuid,
            name=request.form.get("name", "").strip(),
            description=request.form.get("description", "").strip(),
        )
        if not template:
            flash(gettext("Watch not found."), "error")
            return redirect(url_for("watchlist.index"))
        flash(gettext("Saved the watch's notification, filter and header settings as a monitor template."))
        return redirect(url_for("monitor_templates.index"))

    @monitor_templates_blueprint.route("/<uuid_str:template_id>/create-watch", methods=["POST"])
    @monitor_templates_blueprint.route("/<uuid_str:template_id>/apply", methods=["POST"])
    @login_optionally_required
    def create_watch_from_template(template_id):
        template = datastore.get_monitor_template(template_id)
        if not template:
            flash(gettext("Monitor template not found."), "error")
            return redirect(url_for("monitor_templates.index"))

        url = (request.form.get("url") or "").strip()
        if not is_safe_valid_url(url):
            flash(gettext("Watch protocol is not permitted or invalid URL format"), "error")
            return redirect(url_for("monitor_templates.index"))

        title = request.form.get("title", "").strip()
        new_uuid = datastore.add_watch_from_monitor_template(
            template_id,
            url=url,
            tag=request.form.get("tags", "").strip(),
            extras={"title": title} if title else None,
        )
        if not new_uuid:
            return redirect(url_for("monitor_templates.index"))

        _queue_if_available(new_uuid)
        flash(gettext("Watch created from monitor template with an independent copy of its settings."))
        return redirect(url_for("ui.ui_edit.edit_page", uuid=new_uuid))

    return monitor_templates_blueprint
