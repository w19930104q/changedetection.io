from changedetectionio import permissions
from changedetectionio.store import ChangeDetectionStore


def make_store(tmp_path):
    return ChangeDetectionStore(str(tmp_path), include_default_watches=False, version_tag="test")


def test_owner_share_revoke_and_persistence(tmp_path):
    datastore = make_store(tmp_path)
    alice = permissions.create_user(datastore, "alice@example.com", "password-123", permissions.ADMIN_ROLE)
    bob = permissions.create_user(datastore, "bob@example.com", "password-123")

    watch_uuid = datastore.add_watch("https://example.com/a", owner_id=alice["id"])
    other_uuid = datastore.add_watch("https://example.com/b", owner_id=bob["id"])

    assert permissions.can_read_watch(datastore, watch_uuid, alice["id"])
    assert permissions.can_write_watch(datastore, watch_uuid, alice["id"])
    assert not permissions.can_read_watch(datastore, other_uuid, alice["id"])
    assert not permissions.can_write_watch(datastore, watch_uuid, bob["id"])

    permissions.share_watch(datastore, watch_uuid, bob["id"], actor_id=alice["id"], now=1)
    assert permissions.can_read_watch(datastore, watch_uuid, bob["id"])
    assert not permissions.can_write_watch(datastore, watch_uuid, bob["id"])

    permissions.revoke_watch_share(datastore, watch_uuid, bob["id"], actor_id=alice["id"], now=2)
    assert not permissions.can_read_watch(datastore, watch_uuid, bob["id"])

    # A later share must supersede the earlier revocation after reload.
    permissions.share_watch(datastore, watch_uuid, bob["id"], actor_id=alice["id"], now=3)
    reloaded = make_store(tmp_path)
    assert permissions.can_read_watch(reloaded, watch_uuid, bob["id"])
    assert not permissions.can_write_watch(reloaded, watch_uuid, bob["id"])
    assert reloaded.data["watch_owners"][watch_uuid] == alice["id"]


def test_user_deletion_rules(tmp_path):
    datastore = make_store(tmp_path)
    alice = permissions.create_user(datastore, "alice", "password-123")
    bob = permissions.create_user(datastore, "bob", "password-123")
    carol = permissions.create_user(datastore, "carol", "password-123")
    dave = permissions.create_user(datastore, "dave", "password-123")

    alice_watch = datastore.add_watch("https://example.com/alice", owner_id=alice["id"])
    bob_watch = datastore.add_watch("https://example.com/bob", owner_id=bob["id"])
    carol_watch = datastore.add_watch("https://example.com/carol", owner_id=carol["id"])
    permissions.share_watch(datastore, alice_watch, bob["id"], actor_id=alice["id"])
    permissions.share_watch(datastore, bob_watch, alice["id"], actor_id=bob["id"])
    permissions.share_watch(datastore, bob_watch, carol["id"], actor_id=bob["id"])
    permissions.share_watch(datastore, bob_watch, dave["id"], actor_id=bob["id"])

    deleted = permissions.delete_user(datastore, alice["id"])
    assert deleted == [alice_watch]
    assert alice_watch not in datastore.data["watching"]
    assert not permissions.can_read_watch(datastore, alice_watch, bob["id"])
    assert bob_watch in datastore.data["watching"]

    transferred = permissions.delete_user(datastore, bob["id"], transfer_to=carol["id"])
    assert transferred == []
    assert datastore.data["watch_owners"][bob_watch] == carol["id"]
    assert permissions.can_write_watch(datastore, bob_watch, carol["id"])
    assert permissions.can_read_watch(datastore, bob_watch, dave["id"])
    permissions.revoke_watch_share(datastore, bob_watch, dave["id"], actor_id=carol["id"])
    assert not permissions.can_read_watch(datastore, bob_watch, dave["id"])
    assert carol_watch in datastore.data["watching"]


def test_permission_lookups_stay_index_bounded_at_1000_users(tmp_path):
    datastore = make_store(tmp_path)
    owner = permissions.create_user(datastore, "owner", "password-123")
    watch_uuids = []
    for index in range(1000):
        user = permissions.create_user(datastore, f"user{index:04d}", "password-123")
        watch_uuid = datastore.add_watch(f"https://example.com/{index}", owner_id=owner["id"])
        watch_uuids.append(watch_uuid)
        if index % 10 == 0:
            permissions.share_watch(datastore, watch_uuid, user["id"], actor_id=owner["id"])

    visible = permissions.visible_watch_uuids(datastore, owner["id"])
    assert len(visible) == 1000

    target = watch_uuids[-1]
    datastore.data["watching"].get(target)
    permissions.can_read_watch(datastore, target, owner["id"])

    loops = 20_000
    small_store = make_store(tmp_path / "small")
    small_owner = permissions.create_user(small_store, "small-owner", "password-123")
    small_watch = small_store.add_watch("https://example.com/small", owner_id=small_owner["id"])
    for index in range(10):
        small_user = permissions.create_user(small_store, f"small-user{index:02d}", "password-123")
        permissions.share_watch(small_store, small_watch, small_user["id"], actor_id=small_owner["id"])

    def permission_cost(store, watch_uuid, user_id):
        start = __import__("time").perf_counter_ns()
        for _ in range(loops):
            permissions.can_read_watch(store, watch_uuid, user_id)
        return (__import__("time").perf_counter_ns() - start) / loops

    # Compare growth from 10 accounts to 1,000 accounts, not an unrelated raw dict lookup.
    small_ns = permission_cost(small_store, small_watch, small_owner["id"])
    large_ns = permission_cost(datastore, target, owner["id"])
    assert large_ns <= small_ns * 2
