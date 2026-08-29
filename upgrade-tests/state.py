#!/usr/bin/env python3
"""Seed and verify a release-to-current Spliit Cloud upgrade."""

import http.cookiejar
import json
import os
import pathlib
import subprocess
import sys
import urllib.parse
import urllib.request
import uuid

BASE_URL = "http://127.0.0.1:18083"
BASELINE = "3b8ab306aa25013a199a533ee5fdeb6520bf4228"
APP_SERVICES = ("migrate", "api", "worker", "web")
ALL_SERVICES = ("db",) + APP_SERVICES
EXPECTED_BALANCES = {"Alice": 6000, "Bob": -3000, "Charlie": -3000}

RUN_ID = os.environ["UPGRADEPROOF_RUN_ID"]
PROJECT = os.environ["UPGRADEPROOF_PROJECT"]
REPORT_DIR = pathlib.Path(os.environ["UPGRADEPROOF_REPORT_DIR"])
STATE_FILE = pathlib.Path("/tmp") / f"upgradeproof-spliit-{RUN_ID}.json"
COOKIE_JAR = http.cookiejar.CookieJar()
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(COOKIE_JAR))
SESSION_COOKIE = None


def run(*args, check=True):
    return subprocess.run(args, check=check, text=True, capture_output=True)


def container_id(service):
    result = run(
        "docker", "ps", "-a",
        "--filter", f"label=com.docker.compose.project={PROJECT}",
        "--filter", f"label=com.docker.compose.service={service}",
        "--filter", "label=com.docker.compose.oneoff=False",
        "--format", "{{.ID}}",
    ).stdout.splitlines()
    if len(result) != 1:
        raise AssertionError(f"expected one {service} container, found {len(result)}")
    return result[0]


def identities():
    evidence = {}
    for service in ALL_SERVICES:
        inspected = json.loads(run("docker", "inspect", container_id(service)).stdout)[0]
        item = {
            "container_id": inspected["Id"],
            "image_ref": inspected["Config"]["Image"],
            "image_id": inspected["Image"],
            "status": inspected["State"]["Status"],
            "exit_code": inspected["State"]["ExitCode"],
        }
        if service == "db":
            volumes = [m["Name"] for m in inspected["Mounts"] if m["Type"] == "volume"]
            if len(volumes) != 1:
                raise AssertionError(f"expected one PostgreSQL volume, found {volumes}")
            item["volume"] = volumes[0]
        evidence[service] = item
    return evidence


def http_json(path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json", "Origin": BASE_URL}
    if SESSION_COOKIE:
        headers["Cookie"] = SESSION_COOKIE
    request = urllib.request.Request(
        BASE_URL + path,
        method=method,
        data=data,
        headers=headers,
    )
    with OPENER.open(request, timeout=20) as response:
        return json.load(response)


def trpc(procedure, payload, query=False):
    wrapped = {"json": payload}
    if query:
        path = f"/trpc/{procedure}?input={urllib.parse.quote(json.dumps(wrapped))}"
        response = http_json(path)
    else:
        response = http_json(f"/trpc/{procedure}", "POST", wrapped)
    if "error" in response:
        error = response["error"]
        raise AssertionError(error.get("json", {}).get("message", error.get("message", "tRPC error")))
    return response["result"]["data"]["json"]


def seed():
    global SESSION_COOKIE
    source = identities()
    for service in APP_SERVICES:
        if not source[service]["image_ref"].endswith(":" + BASELINE):
            raise AssertionError(f"{service} is not the immutable baseline image")

    http_json("/auth/sign-in/anonymous", "POST", {})
    if not list(COOKIE_JAR):
        raise AssertionError("anonymous sign-in did not return a session cookie")
    SESSION_COOKIE = "; ".join(f"{cookie.name}={cookie.value}" for cookie in COOKIE_JAR)
    recovery = http_json("/auth/anonymous-recovery/setup", "POST", {})
    http_json(
        "/auth/anonymous-recovery/acknowledge",
        "POST",
        {"confirmedCopied": True, "code": recovery["code"]},
    )
    trpc("account.updateProfile", {"name": "Alice"})
    group_id = trpc(
        "groups.create",
        {
            "requestId": str(uuid.uuid4()),
            "groupFormValues": {
                "name": "UpgradeProof Trip",
                "currency": "$",
                "currencyCode": "USD",
                "participants": [{"name": "Alice"}],
            },
        },
    )["groupId"]
    group = trpc("groups.get", {"groupId": group_id}, query=True)
    alice = group["currentLedgerParticipantId"]
    bob = trpc(
        "groups.participants.create",
        {"groupId": group_id, "requestId": str(uuid.uuid4()), "displayName": "Bob"},
    )["ledgerParticipantId"]
    charlie = trpc(
        "groups.participants.create",
        {"groupId": group_id, "requestId": str(uuid.uuid4()), "displayName": "Charlie"},
    )["ledgerParticipantId"]
    expense_id = trpc(
        "groups.expenses.create",
        {
            "groupId": group_id,
            "requestId": str(uuid.uuid4()),
            "expense": {
                "title": "UpgradeProof Dinner",
                "amount": 9000,
                "paidByList": [{"participant": alice, "shares": 9000}],
                "paidBySplitMode": "BY_AMOUNT",
                "isMultiPayer": False,
                "paidFor": [
                    {"participant": alice, "shares": 1},
                    {"participant": bob, "shares": 1},
                    {"participant": charlie, "shares": 1},
                ],
                "category": "general",
                "splitMode": "EVENLY",
                "expenseDate": "2026-01-15T19:00:00.000Z",
                "expenseTimeZone": "UTC",
                "documents": [],
                "recurrenceRule": "NONE",
            },
        },
    )["expenseId"]

    state = {
        "session_cookie": SESSION_COOKIE,
        "group_id": group_id,
        "expense_id": expense_id,
        "participants": {"Alice": alice, "Bob": bob, "Charlie": charlie},
    }
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    STATE_FILE.chmod(0o600)
    (REPORT_DIR / "source-identities.json").write_text(
        json.dumps(source, indent=2) + "\n", encoding="utf-8"
    )
    print("seeded group, three participants, and one evenly split USD expense")


def assert_finance_state(state):
    group_id = state["group_id"]
    group = trpc("groups.get", {"groupId": group_id}, query=True)["group"]
    assert group["name"] == "UpgradeProof Trip"
    assert group["currency"] == "$" and group["currencyCode"] == "USD"
    assert {p["name"] for p in group["participants"]} == {"Alice", "Bob", "Charlie"}

    expenses = trpc("groups.expenses.list", {"groupId": group_id}, query=True)["expenses"]
    expense = next(e for e in expenses if e["id"] == state["expense_id"])
    assert expense["title"] == "UpgradeProof Dinner" and expense["amount"] == 9000
    assert expense["splitMode"] == "EVENLY" and expense["paidBySplitMode"] == "BY_AMOUNT"
    assert [(row["ledgerParticipant"]["name"], row["shares"]) for row in expense["paidByList"]] == [("Alice", 9000)]
    assert sorted((row["ledgerParticipant"]["name"], row["shares"]) for row in expense["paidFor"]) == [("Alice", 1), ("Bob", 1), ("Charlie", 1)]

    balances = trpc("groups.balances.list", {"groupId": group_id}, query=True)["balances"]
    actual = {
        name: balances.get(participant_id, {"total": 0})["total"]
        for name, participant_id in state["participants"].items()
    }
    assert actual == EXPECTED_BALANCES, f"unexpected balances: {actual}"


def verify():
    global SESSION_COOKIE
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    SESSION_COOKIE = state.pop("session_cookie")
    try:
        assert_finance_state(state)
        source = json.loads((REPORT_DIR / "source-identities.json").read_text(encoding="utf-8"))
        target = identities()
        for service in APP_SERVICES:
            assert target[service]["container_id"] != source[service]["container_id"]
            assert target[service]["image_id"] != source[service]["image_id"]
            assert "upgradeproof-target-" in target[service]["image_ref"]
        assert target["db"]["container_id"] == source["db"]["container_id"]
        assert target["db"]["volume"] == source["db"]["volume"]
        assert target["migrate"]["status"] == "exited" and target["migrate"]["exit_code"] == 0

        log_result = run("docker", "logs", target["migrate"]["container_id"])
        migration_logs = log_result.stdout + log_result.stderr
        assert "No pending migrations to apply" in migration_logs
        (REPORT_DIR / "target-migrate.log").write_text(migration_logs, encoding="utf-8")
        (REPORT_DIR / "target-identities.json").write_text(
            json.dumps(target, indent=2) + "\n", encoding="utf-8"
        )
        print("verified exact finance state, balances, migration rerun, and release identities")
    finally:
        STATE_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"seed", "verify"}:
        raise SystemExit("usage: state.py seed|verify")
    seed() if sys.argv[1] == "seed" else verify()
