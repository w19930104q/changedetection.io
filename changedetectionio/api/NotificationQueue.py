from flask_restful import Resource

from . import auth, validate_openapi_request
from ..permissions import current_user_id, visible_watch_uuids


def _safe(entries):
    """What is fit for a monitoring tool: when, which service, which watch. Never a notification URL or body."""
    return [{key: entry.get(key) for key in ('id', 'age', 'queued_at', 'state_at', 'type', 'index', 'watch_uuid', 'attempts', 'sending')}
            for entry in entries]


def _visible_entries(datastore, entries):
    allowed = visible_watch_uuids(datastore, current_user_id())
    return [entry for entry in entries if entry.get('watch_uuid') in allowed]


class _NotificationList(Resource):
    def __init__(self, **kwargs):
        # datastore is a black box dependency
        self.datastore = kwargs['datastore']

    @staticmethod
    def _handler():
        from changedetectionio import notification_delivery
        return notification_delivery.get_handler()


class NotificationQueueList(_NotificationList):
    @auth.check_token
    @validate_openapi_request('listQueuedNotifications')
    def get(self):
        """Notifications waiting to be sent, or for their next attempt."""
        handler = self._handler()
        entries = _visible_entries(self.datastore, handler.list_queued() if handler else [])
        return _safe(entries), 200


class NotificationFailedList(_NotificationList):
    @auth.check_token
    @validate_openapi_request('listFailedNotifications')
    def get(self):
        """Notifications that could not be sent after every attempt."""
        handler = self._handler()
        entries = _visible_entries(self.datastore, handler.list_failed() if handler else [])
        return _safe(entries), 200
