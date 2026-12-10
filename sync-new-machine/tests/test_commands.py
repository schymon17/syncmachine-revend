from __future__ import annotations

from revend_sync import catalog, commands

from .fake_api import MACHINE_ID
from .mysql_support import insert_item, requires_mysql
from .test_machine_db import config_for


def seed_pool(db, codes, in_command="0"):
    db.executemany("INSERT INTO printer_barcode (barcode) VALUES (%s)", [[c] for c in codes])
    db.execute("INSERT INTO command (printer_barcode) VALUES (%s)", [in_command])


@requires_mysql
def test_the_pool_is_reported_without_commands(machine, api, client, store):
    db, _ = machine
    seed_pool(db, ["9939176205029", "9939152660071"])

    assert commands.poll(client, db, config_for(api.base, db), store) == 0

    report = api.got("agent/commands")[0]
    assert report["machineId"] == MACHINE_ID
    assert report["couponPool"]["count"] == 2
    assert sorted(report["couponPool"]["sample"]) == ["9939152660071", "9939176205029"]
    assert db.query("SELECT COUNT(*) AS n FROM printer_barcode")[0]["n"] == 2


@requires_mysql
def test_clearing_the_pool_drops_copied_codes_and_fetches_new_ones(machine, api, client, store):
    db, _ = machine
    old = [f"99391762{i:05d}" for i in range(30)]  # above COUPON_MIN: never topped up by itself
    seed_pool(db, old, in_command=old[0])
    api.coupons = [f"48435408{i:05d}" for i in range(60)]
    api.commands = [{"id": 7, "type": "clear_coupon_pool"}]

    assert commands.poll(client, db, config_for(api.base, db), store) == 1

    left = {r["barcode"] for r in db.query("SELECT barcode FROM printer_barcode")}
    assert not left & set(old)
    assert len(left) == 50
    assert db.query("SELECT printer_barcode FROM command")[0]["printer_barcode"] == "0"

    result = api.got("agent/result")[0]
    assert result["status"] == "done"
    assert result["result"] == {"removed": 30, "added": 50, "count": 50}
    assert result["error"] is None


@requires_mysql
def test_an_unknown_command_is_reported_as_failed(machine, api, client, store):
    db, _ = machine
    seed_pool(db, [])
    api.commands = [{"id": 8, "type": "format_disk"}]

    commands.poll(client, db, config_for(api.base, db), store)

    result = api.got("agent/result")[0]
    assert result["status"] == "failed"
    assert "format_disk" in result["error"]


@requires_mysql
def test_refreshing_eans_imports_the_catalogue_even_when_unchanged(machine, api, client, store):
    db, _ = machine
    seed_pool(db, [])
    config = config_for(api.base, db)
    api.eans = [{"barcode": f"590000000{i:04d}", "value": "0.5"} for i in range(20)]
    assert catalog.sync_eans(client, db, store, config) is True
    db.execute("DELETE FROM barcode WHERE barcode LIKE '5900000000%'")  # edited by hand on the machine

    api.commands = [{"id": 9, "type": "refresh_eans"}]
    assert commands.poll(client, db, config, store) == 1

    assert db.query("SELECT COUNT(*) AS n FROM barcode")[0]["n"] == 20
    result = api.got("agent/result")[0]
    assert (result["status"], result["result"], result["error"]) == ("done", {"count": 20}, None)


@requires_mysql
def test_a_refresh_with_an_empty_catalogue_fails_and_keeps_the_current_one(machine, api, client, store):
    db, _ = machine
    seed_pool(db, [])
    config = config_for(api.base, db)
    api.eans = [{"barcode": f"590000000{i:04d}", "value": "0.5"} for i in range(20)]
    catalog.sync_eans(client, db, store, config)

    api.eans = []
    api.commands = [{"id": 10, "type": "refresh_eans"}]
    commands.poll(client, db, config, store)

    assert db.query("SELECT COUNT(*) AS n FROM barcode")[0]["n"] == 20
    result = api.got("agent/result")[0]
    assert result["status"] == "failed" and "not imported" in result["error"]


@requires_mysql
def test_rejected_messages_are_reported_and_resent_on_command(machine, api, client, store, tmp_path):
    from revend_sync.agent import Agent

    db, _ = machine
    seed_pool(db, [])
    store.enqueue("bins", api.base + "/api/revend/machine/v2/bins", b"{}")
    message_id = store.due()[0].id
    store.reject(message_id, "HTTP 409 seal_already_used " + "x" * 1000)

    config = config_for(api.base, db)
    Agent(config, store, db=db, client=client, data_dir=tmp_path).heartbeat()
    agent_state = api.got("heartbeat")[0]["agent"]
    assert agent_state["queueDeadLetter"] == 1
    [dead] = agent_state["deadLetters"]
    assert (dead["id"], dead["kind"]) == (message_id, "bins")
    assert dead["error"].startswith("HTTP 409 seal_already_used") and len(dead["error"]) == 300

    api.commands = [{"id": 9, "type": "requeue_dead"}]
    assert commands.poll(client, db, config, store) == 1

    result = api.got("agent/result")[0]
    assert result["status"] == "done" and result["result"] == {"requeued": 1}
    assert store.stats()["dead"] == 0 and [m.id for m in store.due()] == [message_id]


@requires_mysql
def test_a_search_lists_machine_transactions_by_coupon_or_dates(machine, api, client, store):
    db, _ = machine
    seed_pool(db, [])
    insert_item(db, "9939000000001", 1000, done=2)
    insert_item(db, "9939000000001", 1010, done=2, status="33")
    insert_item(db, "9939000000002", 2000, done=2)
    insert_item(db, "9939000000003", 2500, done=0)  # still in progress
    insert_item(db, "non", 2600, done=2)  # no coupon: not a transaction to look for
    insert_item(db, "9939000000004", 9000, done=2)
    config = config_for(api.base, db)

    api.commands = [{"id": 20, "type": "find_transactions", "params": {"coupon": "9939000000001"}}]
    assert commands.poll(client, db, config, store) == 1
    result = api.got("agent/result")[0]
    assert result["status"] == "done"
    [found] = result["result"]["transactions"]
    assert found["coupon"] == "9939000000001"
    assert (found["accepted"], found["rejected"], found["total"]) == (1, 1, 50)
    assert found["finished"] is True and found["agentSent"] is False
    assert result["result"]["truncated"] is False

    api.commands = [{"id": 21, "type": "find_transactions", "params": {"fromTs": 1005, "toTs": 3000}}]
    commands.poll(client, db, config, store)
    listed = api.got("agent/result")[1]["result"]["transactions"]
    # A transaction with one row in the range comes back whole.
    assert [(t["coupon"], t["accepted"] + t["rejected"], t["finished"]) for t in listed] == [
        ("9939000000001", 2, True),
        ("9939000000002", 1, True),
        ("9939000000003", 1, False),
    ]

    api.commands = [{"id": 22, "type": "find_transactions", "params": {}}]
    commands.poll(client, db, config, store)
    assert api.got("agent/result")[2]["status"] == "failed"
    # Searching changes nothing on the machine or in the outbox.
    assert store.due() == []


@requires_mysql
def test_a_long_search_is_cut_and_says_so(machine, api, client, store, monkeypatch):
    db, _ = machine
    seed_pool(db, [])
    for n in range(4):
        insert_item(db, f"993900000010{n}", 1000 + n, done=2)
    monkeypatch.setattr(commands, "FIND_LIMIT", 3)

    api.commands = [{"id": 23, "type": "find_transactions", "params": {"fromTs": 0, "toTs": 5000}}]
    commands.poll(client, db, config_for(api.base, db), store)

    result = api.got("agent/result")[0]["result"]
    assert len(result["transactions"]) == 3 and result["truncated"] is True


@requires_mysql
def test_resending_queues_finished_transactions_and_reports_the_rest(machine, api, client, store):
    db, _ = machine
    seed_pool(db, [])
    insert_item(db, "9939000000001", 1000, done=2)
    insert_item(db, "9939000000001", 1010, done=2)
    insert_item(db, "9939000000003", 2500, done=0)
    config = config_for(api.base, db)

    api.commands = [
        {
            "id": 24,
            "type": "resend_transactions",
            "params": {"coupons": ["9939000000001", "9939000000003", "9939000000009", "9939000000001"]},
        }
    ]
    assert commands.poll(client, db, config, store) == 1

    result = api.got("agent/result")[0]
    assert result["status"] == "done"
    assert result["result"] == {
        "queued": 1,
        "skipped": [
            {"coupon": "9939000000003", "reason": "unfinished"},
            {"coupon": "9939000000009", "reason": "not_found"},
        ],
    }
    [message] = store.due()
    assert message.kind == "trans" and message.url == config.url("trans")
    assert b"9939000000001" in message.body and b"9939000000003" not in message.body
    assert store.sent_transaction("9939000000001") is not None

    # The search now shows the agent has sent it.
    api.commands = [{"id": 25, "type": "find_transactions", "params": {"coupon": "9939000000001"}}]
    commands.poll(client, db, config, store)
    assert api.got("agent/result")[1]["result"]["transactions"][0]["agentSent"] is True
