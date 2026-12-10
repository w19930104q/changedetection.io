import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor


TEMPLATE_CONFIG = {
    "notification_urls": ["json://example.invalid/monitor-template"],
    "notification_title": "Template alert {{ watch_url }}",
    "notification_body": "Template change for {{ watch_url }}",
    "notification_format": "html",
    "notification_muted": False,
    "notification_screenshot": True,
    "filter_failure_notification_send": True,
    "include_filters": ["#main-content", ".price"],
    "subtractive_selectors": [".advertisement"],
    "ignore_text": ["Cookie notice"],
    "trigger_text": ["In stock"],
    "text_should_not_be_present": ["Out of stock"],
    "extract_text": [r"price:\s*([0-9.]+)"],
    "extract_lines_containing": ["Price"],
    "trim_text_whitespace": True,
    "sort_text_alphabetically": False,
    "remove_duplicate_lines": True,
    "check_unique_lines": False,
    "strip_ignored_lines": True,
    "filter_text_added": True,
    "filter_text_removed": False,
    "filter_text_replaced": True,
    "headers": {
        "X-Template": "snapshot-value",
        "Authorization": "Bearer template-token",
        "Accept": "application/json",
    },
}


def _assert_template_config_matches(watch, expected=TEMPLATE_CONFIG):
    assert watch["notification_urls"] == expected["notification_urls"]
    assert watch["notification_title"] == expected["notification_title"]
    assert watch["notification_body"] == expected["notification_body"]
    assert watch["notification_format"] == expected["notification_format"]
    assert watch["notification_screenshot"] is True
    assert watch["filter_failure_notification_send"] is True
    assert watch["include_filters"] == expected["include_filters"]
    assert watch["subtractive_selectors"] == expected["subtractive_selectors"]
    assert watch["ignore_text"] == expected["ignore_text"]
    assert watch["trigger_text"] == expected["trigger_text"]
    assert watch["text_should_not_be_present"] == expected["text_should_not_be_present"]
    assert watch["extract_text"] == expected["extract_text"]
    assert watch["extract_lines_containing"] == expected["extract_lines_containing"]
    assert watch["trim_text_whitespace"] is True
    assert watch["remove_duplicate_lines"] is True
    assert watch["strip_ignored_lines"] is True
    assert watch["filter_text_added"] is True
    assert watch["filter_text_removed"] is False
    assert watch["filter_text_replaced"] is True
    assert watch["headers"] == expected["headers"]


def test_template_snapshot_is_independent_and_concurrent_creates_are_isolated(
    client, live_server, datastore_path
):
    datastore = live_server.app.config["DATASTORE"]

    template = datastore.add_monitor_template("Shared production template", TEMPLATE_CONFIG)
    template_uuid = template["uuid"]

    # The value returned by the store is a copy; mutating it cannot change storage.
    template["config"]["headers"]["X-Mutated-Response"] = "no"
    stored_template = datastore.get_monitor_template(template_uuid)
    assert "X-Mutated-Response" not in stored_template["config"]["headers"]

    barrier = threading.Barrier(2)
    errors = []
    created = {}

    def create_for_user(user):
        try:
            barrier.wait(timeout=5)
            extras = datastore.apply_monitor_template(template_uuid)
            assert extras is not None
            watch_uuid = datastore.add_watch(
                url=f"https://monitor-template.example/{user}",
                # Keep these concurrency fixtures paused so the scheduler does not fetch
                # the reserved .example URLs while the assertion runs.
                extras={**extras, "paused": True},
                save_immediately=True,
            )
            created[user] = watch_uuid
            return watch_uuid
        except Exception as exc:  # pragma: no cover - reported by the test assertions
            errors.append(exc)
            raise

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(create_for_user, user) for user in ("alice", "bob")]
        watch_uuids = [future.result(timeout=30) for future in futures]

    assert not errors
    assert len(set(watch_uuids)) == 2
    assert set(created.values()) == set(watch_uuids)

    alice = datastore.data["watching"][created["alice"]]
    bob = datastore.data["watching"][created["bob"]]
    _assert_template_config_matches(alice)
    _assert_template_config_matches(bob)

    # Each concurrent user gets its own mutable nested configuration.
    alice.update({
        "notification_urls": TEMPLATE_CONFIG["notification_urls"] + ["json://alice.example/hooks"],
        "include_filters": TEMPLATE_CONFIG["include_filters"] + ["#alice-only"],
        "headers": {**TEMPLATE_CONFIG["headers"], "X-User": "alice"},
    })
    alice.commit()

    assert bob["notification_urls"] == TEMPLATE_CONFIG["notification_urls"]
    assert bob["include_filters"] == TEMPLATE_CONFIG["include_filters"]
    assert bob["headers"] == TEMPLATE_CONFIG["headers"]
    assert "X-User" not in bob["headers"]

    # Editing the template after both watches exist must not propagate to either watch.
    updated_config = dict(TEMPLATE_CONFIG)
    updated_config.update({
        "notification_urls": ["json://updated-template.example/hook"],
        "headers": {"X-Template": "edited-after-creation", "X-New": "template-only"},
        "include_filters": ["#new-template-filter"],
    })
    updated_template = datastore.update_monitor_template(template_uuid, {"config": updated_config})
    assert updated_template["config"]["headers"]["X-Template"] == "edited-after-creation"

    assert alice["notification_urls"][-1] == "json://alice.example/hooks"
    assert alice["headers"]["X-Template"] == "snapshot-value"
    assert alice["headers"]["X-User"] == "alice"
    assert bob["notification_urls"] == TEMPLATE_CONFIG["notification_urls"]
    assert bob["include_filters"] == TEMPLATE_CONFIG["include_filters"]
    assert bob["headers"]["X-Template"] == "snapshot-value"
    assert "X-New" not in bob["headers"]

    # The independent copies were also persisted in each watch's own watch.json.
    for user, watch_uuid in created.items():
        watch_file = os.path.join(datastore_path, watch_uuid, "watch.json")
        assert os.path.isfile(watch_file)
        with open(watch_file, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        assert persisted["headers"]["X-Template"] == "snapshot-value"
        expected_filters = list(TEMPLATE_CONFIG["include_filters"])
        if user == "alice":
            assert persisted["headers"]["X-User"] == "alice"
            assert "#alice-only" in persisted["include_filters"]
            expected_filters.append("#alice-only")
        else:
            assert "X-User" not in persisted["headers"]
        assert persisted["include_filters"] == expected_filters

    template_file = os.path.join(datastore_path, "monitor-templates.json")
    assert os.path.isfile(template_file)
    with open(template_file, "r", encoding="utf-8") as f:
        persisted_templates = json.load(f)
    assert persisted_templates["templates"][template_uuid]["config"]["headers"]["X-Template"] == \
        "edited-after-creation"


def test_monitor_template_api_create_apply_and_edit_isolation(client, live_server):
    datastore = live_server.app.config["DATASTORE"]
    api_key = datastore.data["settings"]["application"]["api_access_token"]
    headers = {"x-api-key": api_key, "content-type": "application/json"}

    response = client.post(
        "/api/v1/monitor-templates",
        data=json.dumps({"name": "API template", "config": TEMPLATE_CONFIG}),
        headers=headers,
    )
    assert response.status_code == 201, response.data
    template_uuid = response.json["uuid"]

    response = client.get("/api/v1/monitor-templates", headers=headers)
    assert response.status_code == 200
    assert template_uuid in response.json
    assert response.json[template_uuid]["config"]["headers"] == TEMPLATE_CONFIG["headers"]

    # The domain-neutral /api/v1/templates alias exposes the same resource.
    response = client.get("/api/v1/templates", headers=headers)
    assert response.status_code == 200
    assert template_uuid in response.json

    response = client.get(f"/api/v1/monitor-templates/{template_uuid}", headers=headers)
    assert response.status_code == 200
    assert response.json["notification_urls"] == TEMPLATE_CONFIG["notification_urls"]
    assert response.json["include_filters"] == TEMPLATE_CONFIG["include_filters"]
    assert response.json["headers"] == TEMPLATE_CONFIG["headers"]
    assert response.json["config"]["headers"] == TEMPLATE_CONFIG["headers"]

    response = client.post(
        "/api/v1/watch",
        data=json.dumps({
            "url": "https://api-template-example.com/page",
            "monitor_template_uuid": template_uuid,
            "paused": True,
        }),
        headers=headers,
    )
    assert response.status_code == 201, response.data
    watch_uuid = response.json["uuid"]

    response = client.get(f"/api/v1/watch/{watch_uuid}", headers=headers)
    assert response.status_code == 200, response.data
    watch = response.json
    _assert_template_config_matches(watch)
    assert watch["paused"] is True

    # Updating the template through the API changes only the template.
    response = client.put(
        f"/api/v1/monitor-templates/{template_uuid}",
        data=json.dumps({
            "name": "API template edited",
            "config": {
                "notification_urls": ["json://later-template.example/hook"],
                "headers": {"X-Template": "later"},
            },
        }),
        headers=headers,
    )
    assert response.status_code == 200, response.data
    assert response.json["name"] == "API template edited"

    response = client.get(f"/api/v1/watch/{watch_uuid}", headers=headers)
    assert response.status_code == 200
    assert response.json["notification_urls"] == TEMPLATE_CONFIG["notification_urls"]
    assert response.json["headers"] == TEMPLATE_CONFIG["headers"]
    assert response.json["include_filters"] == TEMPLATE_CONFIG["include_filters"]

    # The dedicated template-to-watch alias applies the same snapshot semantics.
    response = client.post(
        f"/api/v1/monitor-templates/{template_uuid}/apply",
        data=json.dumps({"url": "https://dedicated-template-watch.example/", "paused": True}),
        headers=headers,
    )
    assert response.status_code == 201, response.data
    dedicated_uuid = response.json["uuid"]
    dedicated_watch = datastore.data["watching"][dedicated_uuid]
    # The PUT replaced the template config with a partial update normalized onto the
    # existing snapshot by the API resource, so the dedicated watch has the edited values.
    assert dedicated_watch["notification_urls"] == ["json://later-template.example/hook"]
    assert dedicated_watch["headers"]["X-Template"] == "later"


def test_monitor_template_api_rejects_invalid_notification_url(client, live_server):
    datastore = live_server.app.config["DATASTORE"]
    api_key = datastore.data["settings"]["application"]["api_access_token"]

    response = client.post(
        "/api/v1/monitor-templates",
        data=json.dumps({
            "name": "Bad template",
            "config": {"notification_urls": ["not-an-apprise-url"]},
        }),
        headers={"x-api-key": api_key, "content-type": "application/json"},
    )
    assert response.status_code == 400
    assert datastore.list_monitor_templates() == []


def test_quick_add_form_applies_selected_template_and_edit_page_can_save_template(
    client, live_server
):
    datastore = live_server.app.config["DATASTORE"]
    template = datastore.add_monitor_template("Form template", TEMPLATE_CONFIG)
    template_uuid = template["uuid"]

    response = client.post(
        "/form/add/quickwatch",
        data={
            "url": "https://form-template-example.com/page",
            "monitor_template_uuid": template_uuid,
            "edit_and_watch_submit_button": "Edit first",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200

    watches = list(datastore.data["watching"].values())
    assert len(watches) == 1
    watch = watches[0]
    assert watch["url"] == "https://form-template-example.com/page"
    assert watch["paused"] is True
    _assert_template_config_matches(watch)

    # The edit page's save-as-template action snapshots the current watch configuration.
    response = client.post(
        f"/monitor-templates/from-watch/{watch['uuid']}",
        data={"name": "Saved from configured watch"},
        follow_redirects=False,
    )
    assert response.status_code == 302

    templates = datastore.list_monitor_templates()
    saved = next(item for item in templates if item["name"] == "Saved from configured watch")
    _assert_template_config_matches(saved["config"])

    # The management page renders the template and the watch-list selector includes it.
    response = client.get("/monitor-templates/")
    assert response.status_code == 200
    assert "Saved from configured watch".encode() in response.data

    response = client.get("/")
    assert response.status_code == 200
    assert template_uuid.encode() in response.data
    assert b"Form template" in response.data


def test_monitor_template_management_form_crud(client, live_server):
    datastore = live_server.app.config["DATASTORE"]

    response = client.post(
        "/monitor-templates/new",
        data={
            "name": "UI form template",
            "description": "Created from the management form",
            "notification_urls": "json://ui-template.example/hook\n",
            "notification_title": "UI title {{ watch_url }}",
            "notification_body": "UI body",
            "notification_format": "html",
            "notification_screenshot": "on",
            "include_filters": "#main\n.price",
            "ignore_text": "Cookie",
            "headers": "X-UI-Header: yes\nAccept: application/json",
            "trim_text_whitespace": "on",
            "filter_text_added": "on",
            "strip_ignored_lines": "true",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.data

    templates = datastore.list_monitor_templates()
    template = next(item for item in templates if item["name"] == "UI form template")
    template_uuid = template["uuid"]
    config = template["config"]

    assert config["notification_urls"] == ["json://ui-template.example/hook"]
    assert config["notification_title"] == "UI title {{ watch_url }}"
    assert config["notification_format"] == "html"
    assert config["notification_screenshot"] is True
    assert config["include_filters"] == ["#main", ".price"]
    assert config["ignore_text"] == ["Cookie"]
    assert config["headers"] == {"X-UI-Header": "yes", "Accept": "application/json"}
    assert config["trim_text_whitespace"] is True
    assert config["filter_text_added"] is True
    assert config["strip_ignored_lines"] is True
    assert config["notification_muted"] is False

    response = client.post(
        f"/monitor-templates/{template_uuid}/edit",
        data={
            "name": "UI form template edited",
            "description": "Updated",
            "notification_urls": "json://ui-template-edited.example/hook",
            "notification_title": "Edited title",
            "notification_body": "Edited body",
            "notification_format": "markdown",
            "notification_muted": "on",
            "headers": "X-UI-Header: changed",
            "strip_ignored_lines": "false",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.data

    updated = datastore.get_monitor_template(template_uuid)
    assert updated["name"] == "UI form template edited"
    assert updated["config"]["notification_urls"] == ["json://ui-template-edited.example/hook"]
    assert updated["config"]["notification_format"] == "markdown"
    assert updated["config"]["notification_muted"] is True
    assert updated["config"]["headers"] == {"X-UI-Header": "changed"}
    assert updated["config"]["strip_ignored_lines"] is False

    response = client.post(
        f"/monitor-templates/{template_uuid}/delete",
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert datastore.get_monitor_template(template_uuid) is None
