from copy import deepcopy

from flask import request
from flask_restful import Resource, abort
from loguru import logger

from . import auth
from ..monitor_templates import MonitorTemplateError, normalize_template_config


def _payload():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        abort(400, message="Request body must be a JSON object.")
    return payload


def _serialize_template(template):
    """Return the grouped template plus its configuration fields at top level.

    The internal store keeps configuration under ``config``; the flattened shape
    matches the Watch/Tag API style and lets callers read ``notification_urls``,
    ``include_filters`` and ``headers`` directly.
    """
    result = deepcopy(template)
    config = deepcopy(result.get("config") or {})
    result.update(config)
    result["config"] = config
    return result


def _template_config_from_payload(payload):
    """Accept ``{"config": {...}}`` and flat template-field payloads."""
    raw_config = payload.get("config")
    if raw_config is None:
        from ..monitor_templates import MONITOR_TEMPLATE_FIELD_SET
        raw_config = {key: value for key, value in payload.items()
                      if key in MONITOR_TEMPLATE_FIELD_SET}
    if raw_config is None:
        return {}
    try:
        return normalize_template_config(raw_config)
    except MonitorTemplateError as e:
        abort(400, message=str(e))


def _validate_template_config(config):
    """Run the same boundary checks as watch creation for a template snapshot."""
    from wtforms import ValidationError
    from .Notifications import validate_notification_urls
    from .Watch import validate_jinja2_templates
    from ..notification import valid_notification_formats

    notification_format = config.get("notification_format")
    if notification_format is not None and notification_format not in valid_notification_formats:
        abort(400, message=f"notification_format must be one of: {', '.join(valid_notification_formats)}")

    try:
        validate_notification_urls(config.get("notification_urls", []))
    except ValidationError as e:
        abort(400, message=str(e))

    jinja_error = validate_jinja2_templates(config)
    if jinja_error:
        abort(400, message=jinja_error)


class MonitorTemplates(Resource):
    def __init__(self, **kwargs):
        self.datastore = kwargs["datastore"]

    @auth.check_token
    def get(self):
        """List monitor templates as a UUID-keyed map, like /api/v1/tags."""
        return {
            template["uuid"]: _serialize_template(template)
            for template in self.datastore.list_monitor_templates()
        }, 200

    @auth.check_token
    def post(self):
        """Create a reusable monitor template."""
        payload = _payload()
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip():
            abort(400, message="name is required.")

        config = _template_config_from_payload(payload)
        _validate_template_config(config)

        try:
            template = self.datastore.add_monitor_template(
                name=name,
                config=config,
                description=payload.get("description", ""),
            )
        except MonitorTemplateError as e:
            abort(400, message=str(e))
        return _serialize_template(template), 201


class MonitorTemplate(Resource):
    def __init__(self, **kwargs):
        self.datastore = kwargs["datastore"]

    @auth.check_token
    def get(self, uuid):
        template = self.datastore.get_monitor_template(uuid)
        if not template:
            abort(404, message=f"No monitor template exists with UUID {uuid}")
        return _serialize_template(template), 200

    @auth.check_token
    def put(self, uuid):
        """Update a template. Existing watches are intentionally not changed."""
        existing = self.datastore.get_monitor_template(uuid)
        if not existing:
            abort(404, message=f"No monitor template exists with UUID {uuid}")

        payload = _payload()
        if "name" in payload and (not isinstance(payload["name"], str) or not payload["name"].strip()):
            abort(400, message="name must not be empty.")

        config = _template_config_from_payload(payload)
        if config:
            merged_config = deepcopy(existing.get("config", {}))
            merged_config.update(config)
            config = normalize_template_config(merged_config)
            _validate_template_config(config)
            payload["config"] = config
        elif "config" in payload:
            # An explicit empty config clears the stored snapshot.
            payload["config"] = {}

        try:
            template = self.datastore.update_monitor_template(uuid, payload)
        except MonitorTemplateError as e:
            abort(400, message=str(e))
        except KeyError:
            abort(404, message=f"No monitor template exists with UUID {uuid}")
        return _serialize_template(template), 200

    @auth.check_token
    def delete(self, uuid):
        if not self.datastore.delete_monitor_template(uuid):
            abort(404, message=f"No monitor template exists with UUID {uuid}")
        return "OK", 204


class MonitorTemplateWatch(Resource):
    """Create one watch from a template, with the request body acting as overrides."""

    def __init__(self, **kwargs):
        self.datastore = kwargs["datastore"]

    @auth.check_token
    def post(self, uuid):
        from .operations import ApiError, create_watch

        if not self.datastore.get_monitor_template(uuid):
            abort(404, message=f"No monitor template exists with UUID {uuid}")

        payload = _payload()
        payload["monitor_template_uuid"] = uuid
        try:
            new_uuid = create_watch(self.datastore, payload)
        except ApiError as e:
            return e.message, e.status
        except Exception as e:  # pragma: no cover - defensive API boundary
            logger.exception("Failed to create watch from monitor template")
            abort(400, message=str(e))
        return {"uuid": new_uuid}, 201
