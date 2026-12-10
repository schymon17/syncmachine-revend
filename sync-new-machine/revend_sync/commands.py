"""Commands from the panel, e.g. a service action from the machine's Service tab.

The panel never connects to the machine: every minute the agent reports its
coupon pool and asks for queued commands, runs them and sends the result back.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from . import builders, catalog
from .api import ApiError, Client, encode_body
from .config import Config
from .machine_db import MachineDb
from .store import Store

log = logging.getLogger(__name__)

SAMPLE_SIZE = 5
# A search returns at most this many transactions; the panel asks to narrow the range.
FIND_LIMIT = 200
RESEND_LIMIT = 50


def poll(client: Client, db: MachineDb, config: Config, store: Store) -> int:
    """Report the coupon pool, run queued commands. Returns how many ran."""
    response = client.post(
        config.agent_url("commands"),
        encode_body({"machineId": config.machine_id, "couponPool": coupon_pool(db)}),
    )
    data = response.data.get("data", {}) if isinstance(response.data, dict) else {}
    commands = data.get("commands") or []

    handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "clear_coupon_pool": lambda params: clear_coupon_pool(client, db, config),
        "refresh_eans": lambda params: refresh_eans(client, db, store, config),
        "requeue_dead": lambda params: {"requeued": store.requeue_dead()},
        "find_transactions": lambda params: find_transactions(db, store, params),
        "resend_transactions": lambda params: resend_transactions(db, store, config, params),
    }
    ran = 0
    for command in commands if isinstance(commands, list) else []:
        if not isinstance(command, dict) or "id" not in command:
            continue
        handler = handlers.get(str(command.get("type")))
        if handler is None:
            _report(client, config, command["id"], "failed", error=f"Unknown command {command.get('type')}")
            continue
        try:
            params = command.get("params")
            result = handler(params if isinstance(params, dict) else {})
        except Exception as error:  # noqa: BLE001 - the panel must see why
            log.exception("Command %s failed", command.get("type"))
            _report(client, config, command["id"], "failed", error=f"{type(error).__name__}: {error}")
        else:
            log.info("Command %s done", command.get("type"), extra={"context": result})
            _report(client, config, command["id"], "done", result=result)
        ran += 1
    return ran


def coupon_pool(db: MachineDb) -> dict[str, Any]:
    count = int(db.query("SELECT COUNT(*) AS n FROM printer_barcode")[0]["n"])
    sample = [str(r["barcode"]) for r in db.query(f"SELECT barcode FROM printer_barcode LIMIT {SAMPLE_SIZE}")]
    return {"count": count, "sample": sample}


def clear_coupon_pool(client: Client, db: MachineDb, config: Config) -> dict[str, Any]:
    """Drop every unused coupon code (e.g. copied from another machine) and fetch new ones."""
    removed = db.execute("DELETE FROM printer_barcode")
    db.execute("UPDATE command SET printer_barcode = '0'")
    added = catalog.top_up_coupons(client, db, config)
    return {"removed": removed, "added": added, "count": coupon_pool(db)["count"]}


def refresh_eans(client: Client, db: MachineDb, store: Store, config: Config) -> dict[str, Any]:
    """Fetch the full EAN catalogue now instead of at the next 6-hourly sync."""
    if not config.eans_enabled:
        raise RuntimeError("EAN sync is disabled on this machine (eansEnabled=false)")
    if not catalog.sync_eans(client, db, store, config, force=True):
        raise RuntimeError(
            "EAN catalogue was not imported (empty or much smaller list); the current one stays"
        )
    return {"count": int(db.query("SELECT COUNT(*) AS n FROM barcode")[0]["n"])}


def find_transactions(db: MachineDb, store: Store, params: dict[str, Any]) -> dict[str, Any]:
    """Transactions in the machine database by coupon and/or a ``dateline`` range.

    Read-only. The panel compares the list with what it has, so a coupon
    printed on the machine but missing in the panel shows up here.
    """
    coupon = str(params.get("coupon") or "").strip()
    from_ts = builders.to_int(params.get("fromTs"))
    to_ts = builders.to_int(params.get("toTs"))

    where: list[str] = ["print_barcode IS NOT NULL", "print_barcode <> ''", "LOWER(print_barcode) <> 'non'"]
    args: list[Any] = []
    if coupon:
        where.append("print_barcode = %s")
        args.append(coupon)
    if from_ts is not None and to_ts is not None:
        where.append("dateline BETWEEN %s AND %s")
        args.extend([from_ts, to_ts])
    if not args:
        raise ValueError("find_transactions needs a coupon or fromTs and toTs")

    found = db.query(
        f"SELECT print_barcode AS coupon, MIN(id) AS first_id FROM user_transaction WHERE {' AND '.join(where)} "
        "GROUP BY print_barcode ORDER BY first_id LIMIT %s",
        (*args, FIND_LIMIT + 1),
    )
    coupons = [str(row["coupon"]).strip() for row in found]
    truncated = len(coupons) > FIND_LIMIT
    coupons = coupons[:FIND_LIMIT]

    transactions = []
    for code, rows in _rows_by_coupon(db, coupons).items():
        built = builders.build_transaction(code, rows).value
        transactions.append(
            {
                "coupon": code,
                "startedAt": built["startedAt"],
                "finishedAt": built["finishedAt"],
                "accepted": built["acceptedItemsCount"],
                "rejected": built["rejectedItemsCount"],
                "total": built["totalDepositAmount"],
                "finished": all(builders.is_finished(row) for row in rows),
                "agentSent": store.sent_transaction(code) is not None,
            }
        )
    return {"transactions": transactions, "truncated": truncated}


def resend_transactions(
    db: MachineDb, store: Store, config: Config, params: dict[str, Any]
) -> dict[str, Any]:
    """Queue the transactions of the given coupons again, whatever was sent before."""
    wanted = params.get("coupons")
    coupons = [str(c).strip() for c in wanted if str(c).strip()] if isinstance(wanted, list) else []
    coupons = list(dict.fromkeys(coupons))[:RESEND_LIMIT]
    if not coupons:
        raise ValueError("resend_transactions needs coupons")

    by_coupon = _rows_by_coupon(db, coupons)
    transactions = []
    remembered = []
    skipped = []
    for code in coupons:
        rows = by_coupon.get(code)
        if not rows:
            skipped.append({"coupon": code, "reason": "not_found"})
        elif not all(builders.is_finished(row) for row in rows):
            skipped.append({"coupon": code, "reason": "unfinished"})
        elif len(code) > builders.MAX_COUPON_LENGTH:
            skipped.append({"coupon": code, "reason": "coupon_too_long"})
        else:
            transaction = builders.build_transaction(code, rows).value
            transactions.append(transaction)
            remembered.append((code, builders.fingerprint(transaction), len(transaction["details"])))

    if transactions:
        url = config.url("trans")
        with store.transaction() as conn:
            for payload in builders.transaction_batches(config.machine_id, transactions):
                store.enqueue("trans", url, encode_body(payload), db=conn)
            for code, fingerprint, count in remembered:
                store.remember_transaction(code, fingerprint, count, db=conn)
    return {"queued": len(transactions), "skipped": skipped}


def _rows_by_coupon(db: MachineDb, coupons: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Every ``user_transaction`` row of each coupon, in the order of ``coupons``."""
    grouped: dict[str, list[dict[str, Any]]] = {code: [] for code in coupons}
    for start in range(0, len(coupons), 50):
        chunk = coupons[start : start + 50]
        marks = ", ".join(["%s"] * len(chunk))
        rows = db.query(
            f"SELECT {db.transaction_select()} FROM user_transaction WHERE print_barcode IN ({marks}) ORDER BY id",
            chunk,
        )
        for row in rows:
            code = builders.coupon_of(row)
            if code in grouped:
                grouped[code].append(row)
    return {code: rows for code, rows in grouped.items() if rows}


def _report(
    client: Client,
    config: Config,
    command_id: Any,
    status: str,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    body = {"machineId": config.machine_id, "status": status, "result": result, "error": error}
    try:
        client.post(config.agent_url(f"commands/{command_id}/result"), encode_body(body))
    except ApiError as failure:
        # The panel sends the command again after 10 minutes without a result.
        # An outage or a rejected key is already logged once by the client.
        if not (failure.network or failure.auth):
            log.warning("Could not report command %s: %s", command_id, failure)
