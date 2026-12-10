"""Time-window batching for ordinary content-change notifications.

A batch is held on disk beside the durable notification queue. When its window ends it is turned into one
ordinary NotificationContextData and handed to the queue handler, so its delivery, retries, pause behaviour and
activity history use the same mechanisms as every other notification.
"""

import hashlib
import json
import os
import threading
import time

from loguru import logger
from markupsafe import escape

from changedetectionio.notification_service import FormattableTimestamp, NotificationContextData


BATCH_DIR = 'batches'


def _atomic_write_json(path, data):
    temporary_path = f"{path}.tmp"
    with open(temporary_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary_path, path)


class NotificationBatcher:
    def __init__(self, handler):
        self.handler = handler
        self.path = os.path.join(handler.base_path, BATCH_DIR)
        self._lock = threading.RLock()
        self._groups = {}
        self._timer = None

    def start(self):
        self.path = os.path.join(self.handler.base_path, BATCH_DIR)
        os.makedirs(self.path, exist_ok=True)
        with self._lock:
            self._groups = {}
            self._cancel_timer_locked()
            now = time.time()
            for name in os.listdir(self.path):
                if name.endswith('.tmp'):
                    os.remove(os.path.join(self.path, name))
                    continue
                if not name.endswith('.json'):
                    continue
                try:
                    with open(os.path.join(self.path, name), encoding='utf-8') as f:
                        group = json.load(f)
                    group_id = name[: -len('.json')]
                    self._groups[group_id] = group
                except (OSError, ValueError, TypeError) as e:
                    logger.error(
                        f"Could not read notification batch {name}, sending it without batching: {e}"
                    )
                    os.remove(os.path.join(self.path, name))
            self._schedule_locked(now)

    def window_seconds(self):
        try:
            seconds = int(
                self.handler.datastore.data['settings']['application'].get(
                    'notification_batch_window_seconds', 0
                )
                or 0
            )
        except (TypeError, ValueError):
            return 0
        return max(0, seconds)

    def add(self, n_object):
        """Hold an eligible content-change notification. Returns False when the caller should queue it normally."""
        window = self.window_seconds()
        if window <= 0 or n_object.get('notification_batch_kind') != 'content_change':
            return False
        if n_object.get('notification_batch'):
            return False
        if n_object.get('notification_send_immediate') or n_object.get('tokens_rendered'):
            return False

        watch_uuid = n_object.get('uuid')
        watch = self.handler.datastore.data['watching'].get(watch_uuid) if watch_uuid else None
        if not watch or watch.get('notification_send_immediate'):
            return False

        urls = [url for url in (n_object.get('notification_urls') or []) if url]
        if not urls or any('{{' in url or '{%' in url for url in urls):
            return False

        sender = {
            'notification_urls': urls,
            'notification_format': n_object.get('notification_format'),
            'markup_text_links_to_html_links': n_object.get(
                'markup_text_links_to_html_links', False
            ),
        }
        signature = json.dumps(sender, sort_keys=True, separators=(',', ':'))
        group_id = hashlib.sha256(signature.encode('utf-8')).hexdigest()
        now = time.time()
        event = {
            'uuid': str(watch_uuid),
            'title': str(watch.label or watch.get('url') or watch_uuid),
            'url': str(watch.get('url') or ''),
            'open_url': str(watch.open_link_override or watch.get('url') or ''),
            'created_at': now,
            'count': 1,
            'job_id': n_object.get('job_id'),
        }

        try:
            with self._lock:
                group = self._groups.get(group_id)
                if group is None:
                    group = {
                        'created_at': now,
                        'not_before': now + window,
                        'signature': signature,
                        'sender': sender,
                        'events': [],
                    }
                    self._groups[group_id] = group

                existing = next(
                    (item for item in group['events'] if item.get('uuid') == event['uuid']), None
                )
                if existing:
                    existing['count'] = int(existing.get('count', 1) or 1) + 1
                    existing['job_id'] = event['job_id']
                    existing['title'] = event['title']
                    existing['url'] = event['url']
                    existing['open_url'] = event['open_url']
                else:
                    group['events'].append(event)
                _atomic_write_json(os.path.join(self.path, f'{group_id}.json'), group)
                self._schedule_locked(now)
            return True
        except Exception as e:
            logger.error(f"Could not store a notification batch, sending it without batching: {e}")
            with self._lock:
                self._groups.pop(group_id, None)
            return False

    def flush_due(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            due_ids = [
                group_id
                for group_id, group in self._groups.items()
                if group.get('not_before', 0) <= now
            ]
        for group_id in due_ids:
            self._flush_group(group_id)

    def _flush_group(self, group_id):
        with self._lock:
            group = self._groups.get(group_id)
            path = os.path.join(self.path, f'{group_id}.json')
            if not group:
                return

            try:
                # Hold the batch lock while the digest is queued so a change arriving at the window boundary
                # starts a fresh group instead of being removed with the group being flushed.
                summary = self._build_summary(group)
                self.handler.put(summary)
                self._groups.pop(group_id, None)
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            except Exception as e:
                logger.error(
                    f"Could not send notification batch {group_id}, it will be tried again: {e}"
                )
                if group_id in self._groups:
                    self._groups[group_id]['not_before'] = time.time() + 1
                    self._schedule_locked(time.time())

    def _build_summary(self, group):
        events = group.get('events') or []
        if not events:
            raise ValueError('Notification batch has no events')
        sender = group.get('sender') or {}
        style = sender.get('notification_format') or 'text'
        change_count = sum(int(event.get('count', 1) or 1) for event in events)
        page_count = len(events)
        lines = self._page_lines(events, style)
        body = f"{page_count} page(s) changed ({change_count} change events):\n\n" + "\n".join(
            lines
        )
        if style.startswith('html'):
            body = (
                f"{escape(str(page_count))} page(s) changed "
                f"({escape(str(change_count))} change events):\n\n<ul>\n"
                + "\n".join(lines)
                + "\n</ul>"
            )

        summary = NotificationContextData()
        summary.update(sender)
        summary.update(
            {
                'uuid': None,
                'watch_uuid': None,
                'watch_url': events[0].get('url') if events else '',
                'watch_open_url': events[0].get('open_url') if events else '',
                'notification_title': f"{page_count} page(s) changed",
                'notification_body': body,
                'notification_format': style,
                'notification_batch': True,
                'notification_changed_page_count': page_count,
                'notification_change_count': change_count,
                'notification_changed_unique_page_count': page_count,
                'notification_changed_pages': list(events),
                'change_datetime': FormattableTimestamp(time.time()),
                'job_id': next(
                    (event.get('job_id') for event in reversed(events) if event.get('job_id')), None
                ),
            }
        )
        return summary

    @staticmethod
    def _page_lines(events, style):
        if style.startswith('html'):
            return [
                '<li><a href="{url}">{title}</a></li>'.format(
                    url=escape(event.get('open_url') or event.get('url') or ''),
                    title=escape(event.get('title') or event.get('url') or ''),
                )
                for event in events
            ]
        if style.startswith('markdown'):
            return [
                '- [{title}]({url})'.format(
                    title=NotificationBatcher._markdown_text(
                        event.get('title') or event.get('url') or ''
                    ),
                    url=NotificationBatcher._markdown_text(
                        event.get('open_url') or event.get('url') or ''
                    ),
                )
                for event in events
            ]
        return [
            '- {title} ({url})'.format(
                title=NotificationBatcher._markdown_text(
                    event.get('title') or event.get('url') or ''
                ),
                url=NotificationBatcher._markdown_text(
                    event.get('open_url') or event.get('url') or ''
                ),
            )
            for event in events
        ]

    @staticmethod
    def _markdown_text(value):
        return (
            str(value)
            .replace('\\', '\\\\')
            .replace('[', '\\[')
            .replace(']', '\\]')
            .replace('(', '\\(')
            .replace(')', '\\)')
        )

    def _schedule_locked(self, now):
        self._cancel_timer_locked()
        due = [
            group.get('not_before') for group in self._groups.values() if group.get('not_before')
        ]
        if not due:
            return
        next_due = min(due)
        delay = max(0.1, next_due - now)
        self._timer = threading.Timer(delay, self._timer_callback)
        self._timer.daemon = True
        self._timer.name = 'NotificationBatcher'
        self._timer.start()

    def _timer_callback(self):
        self.flush_due()
        with self._lock:
            self._timer = None
            self._schedule_locked(time.time())

    def _cancel_timer_locked(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def close(self):
        with self._lock:
            self._cancel_timer_locked()
