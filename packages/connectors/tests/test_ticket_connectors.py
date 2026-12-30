from __future__ import annotations

import json

import pytest
from connectors.tickets.csv_ticket_connector import TicketCSVConnector
from connectors.tickets.zendesk import ZendeskTicketClient, ZendeskTicketConnector


class FakeZendeskClient:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.params: list[dict[str, object] | None] = []

    def get_json(self, path: str, params=None):
        self.paths.append(path)
        self.params.append(dict(params) if params else None)
        if path.endswith("/tickets.json"):
            return {
                "tickets": [
                    {
                        "id": 42,
                        "subject": "Export fails",
                        "description": "Customer cannot export reports.",
                        "status": "open",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-02T00:00:00Z",
                        "organization_id": 7,
                        "requester_id": 99,
                        "requester": {
                            "id": 99,
                            "name": "Jane",
                            "email": "jane@acme.com",
                            "role": "end-user",
                        },
                        "via": {"channel": "web"},
                    }
                ],
                "meta": {"has_more": False},
            }
        if path.endswith("/tickets/42/comments.json"):
            if params and params.get("page[after]") == "cursor-2":
                return {
                    "comments": [
                        {
                            "id": 2,
                            "body": "Internal note",
                            "public": False,
                            "author_id": 5,
                            "created_at": "2026-01-02T00:00:00Z",
                        }
                    ],
                    "meta": {"has_more": False},
                }
            return {
                "comments": [
                    {
                        "id": 1,
                        "body": "Customer cannot export reports.",
                        "public": True,
                        "author_id": 99,
                        "created_at": "2026-01-01T00:00:00Z",
                    }
                ],
                "meta": {"has_more": True, "after_cursor": "cursor-2"},
            }
        if path == "/api/v2/users/99.json":
            return {
                "user": {
                    "id": 99,
                    "name": "Jane",
                    "email": "jane@acme.com",
                    "role": "end-user",
                }
            }
        if path == "/api/v2/users/5.json":
            return {"user": {"id": 5, "name": "Agent", "role": "agent"}}
        raise AssertionError(f"Unexpected path {path}")


def test_zendesk_connector_reads_ticket_thread() -> None:
    client = FakeZendeskClient()
    connector = ZendeskTicketConnector(client)
    page = connector.backfill("tickets")
    assert page.has_more is False
    assert len(page.records) == 1
    record = page.records[0]
    assert record.object_type == "tickets"
    assert record.external_id == "42"
    assert record.properties["account_external_id"] == 7
    messages = record.properties["messages"]
    assert len(messages) == 2
    assert messages[0]["author_type"] == "customer"
    assert messages[1]["author_type"] == "our_staff_about_customer"
    assert messages[1]["is_internal"] is True
    assert record.archived is False
    assert page.next_cursor is not None
    assert "started_at" in page.next_cursor.to_dict()
    assert any(params and "page[after]" in params for params in client.params)
    with pytest.raises(ValueError, match="Unsupported Zendesk object type"):
        connector.backfill("companies")


def test_zendesk_base_url_requires_exact_loopback_for_http() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        ZendeskTicketClient(
            "acme",
            "a@example.com",
            "token",
            base_url="http://localhost.attacker.example",
        )
    client = ZendeskTicketClient(
        "acme",
        "a@example.com",
        "token",
        base_url="http://localhost:8080",
    )
    client.close()


def test_ticket_csv_connector_reads_messages_and_paginates(tmp_path) -> None:
    rows = [
        {
            "id": "c1",
            "subject": "Praise",
            "body": "We love\nthe dashboard.",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z",
            "requester_email": "a@example.com",
            "account_external_id": "org-1",
        },
        {
            "id": "c2",
            "subject": "Feature",
            "body": "",
            "messages_json": json.dumps(
                [
                    {
                        "id": "m1",
                        "body": "Please add bulk edit.",
                        "author_type": "customer",
                    }
                ]
            ),
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-03T00:00:00Z",
            "requester_email": "b@example.com",
            "account_external_id": "org-2",
        },
    ]
    path = tmp_path / "tickets.csv"
    columns = sorted({key for row in rows for key in row})
    lines = [",".join(columns)]
    for row in rows:
        values = []
        for column in columns:
            value = row.get(column, "").replace('"', '""')
            values.append(f'"{value}"')
        lines.append(",".join(values))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    connector = TicketCSVConnector(path, page_size=1)
    first = connector.backfill("tickets")
    assert first.has_more is True and len(first.records) == 1
    assert (
        first.records[0].properties["messages"][0]["body"] == "We love\nthe dashboard."
    )
    second = connector.backfill("tickets", first.next_cursor)
    assert second.has_more is False and len(second.records) == 1
    assert second.records[0].properties["messages"][0]["body"] == (
        "Please add bulk edit."
    )
    assert connector.health().healthy is True


def test_ticket_csv_incremental_completed_cursor_accepts_new_export(tmp_path) -> None:
    path = tmp_path / "tickets.csv"
    header = "id,subject,body,created_at,updated_at\n"
    path.write_text(
        header + "u1,One,We love it.,2026-01-01T00:00:00Z,2026-01-02T00:00:00Z\n",
        encoding="utf-8",
    )
    connector = TicketCSVConnector(path)
    first = connector.incremental_sync("tickets", None)
    assert first.has_more is False
    assert first.next_cursor is not None
    assert len(first.records) == 1
    path.write_text(
        header
        + "u1,One,We love it.,2026-01-01T00:00:00Z,2026-01-02T00:00:00Z\n"
        + "u2,Two,New request please.,2026-01-03T00:00:00Z,2026-01-04T00:00:00Z\n",
        encoding="utf-8",
    )
    second = TicketCSVConnector(path).incremental_sync("tickets", first.next_cursor)
    # Boundary record u1 is replayed and suppressed by ingestion dedupe;
    # boundary record with a new ID at the same watermark is not skipped.
    assert [record.external_id for record in second.records] == ["u1", "u2"]
