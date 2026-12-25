import csv
from pathlib import Path

import pytest
from connectors.csv_connector import CSVConnector


def write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def make_connector(
    path: Path,
    mappings: dict[str, str],
    page_size: int = 100,
) -> CSVConnector:
    return CSVConnector(
        file_paths={"companies": path},
        column_mappings={"companies": mappings},
        page_size=page_size,
    )


def company_rows() -> list[dict[str, str]]:
    return [
        {
            "id": "c1",
            "name": "Acme",
            "domain": "acme.com",
            "updated_at": "2026-12-01T10:00:00Z",
            "archived": "false",
        },
        {
            "id": "c2",
            "name": "Globex",
            "domain": "globex.com",
            "updated_at": "2026-12-02T10:00:00Z",
            "archived": "true",
        },
        {
            "id": "c3",
            "name": "Initech",
            "domain": "initech.com",
            "updated_at": "2026-12-03T10:00:00Z",
            "archived": "false",
        },
    ]


COMPANY_HEADERS = [
    "id",
    "name",
    "domain",
    "updated_at",
    "archived",
]

COMPANY_MAPPINGS = {
    "id": "id",
    "name": "name",
    "domain": "domain",
    "updated_at": "updated_at",
    "archived": "archived",
}


def test_authorize_and_health(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS)

    connector.authorize()

    health = connector.health()

    assert health.healthy is True
    assert health.status == "healthy"
    assert health.details["companies"]["rows"] == 3


def test_authorize_rejects_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "missing.csv"
    connector = make_connector(path, COMPANY_MAPPINGS)

    with pytest.raises((FileNotFoundError, ValueError)):
        connector.authorize()


def test_backfill_paginates_and_resumes(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS, page_size=2)

    first_page = connector.backfill("companies")

    assert [record.external_id for record in first_page.records] == ["c1", "c2"]
    assert first_page.has_more is True
    assert first_page.next_cursor is not None
    assert first_page.next_cursor.value["offset"] == 2

    second_page = connector.backfill(
        "companies",
        first_page.next_cursor,
    )

    assert [record.external_id for record in second_page.records] == ["c3"]
    assert second_page.has_more is False
    assert second_page.next_cursor is None


def test_backfill_normalizes_properties_and_preserves_raw_payload(
    tmp_path: Path,
) -> None:
    path = tmp_path / "companies.csv"
    rows = company_rows()
    write_csv(path, COMPANY_HEADERS, rows)

    connector = make_connector(path, COMPANY_MAPPINGS)

    page = connector.backfill("companies")
    record = page.records[0]

    assert record.object_type == "companies"
    assert record.external_id == "c1"
    assert record.properties["name"] == "Acme"
    assert record.properties["domain"] == "acme.com"
    assert record.properties["segment_attrs"] == {}
    assert record.raw_payload == rows[0]
    assert record.archived is False


def test_backfill_parses_archived_records(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS)

    page = connector.backfill("companies")

    assert page.records[1].archived is True


def test_incremental_pagination_does_not_skip_records(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS, page_size=1)

    first_page = connector.incremental_sync("companies", None)

    assert [record.external_id for record in first_page.records] == ["c1"]
    assert first_page.has_more is True
    assert first_page.next_cursor is not None

    first_cursor = first_page.next_cursor.value
    assert first_cursor["watermark"] is None

    second_page = connector.incremental_sync(
        "companies",
        first_page.next_cursor,
    )

    assert [record.external_id for record in second_page.records] == ["c2"]
    assert second_page.has_more is True
    assert second_page.next_cursor is not None
    assert second_page.next_cursor.value["watermark"] is None

    third_page = connector.incremental_sync(
        "companies",
        second_page.next_cursor,
    )

    assert [record.external_id for record in third_page.records] == ["c3"]
    assert third_page.has_more is False
    assert third_page.next_cursor is not None
    assert third_page.next_cursor.value["offset"] == 0
    assert third_page.next_cursor.value["watermark"] is not None


def test_incremental_sync_uses_updated_at_watermark(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS)

    page = connector.incremental_sync("companies", None)

    assert len(page.records) == 3
    assert page.next_cursor is not None

    watermark = page.next_cursor.value["watermark"]

    assert watermark == "2026-12-03T10:00:00+00:00"

    next_page = connector.incremental_sync(
        "companies",
        page.next_cursor,
    )

    assert next_page.records == ()
    assert next_page.has_more is False


def test_incremental_sync_rejects_missing_updated_at_mapping(
    tmp_path: Path,
) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, ["id", "name"], [{"id": "c1", "name": "Acme"}])

    connector = make_connector(
        path,
        {"id": "id", "name": "name"},
    )

    with pytest.raises(ValueError, match="updated_at"):
        connector.incremental_sync("companies", None)


def test_backfill_rejects_blank_external_id(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(
        path,
        COMPANY_HEADERS,
        [
            {
                "id": "",
                "name": "Acme",
                "domain": "acme.com",
                "updated_at": "2026-12-01T10:00:00Z",
                "archived": "false",
            }
        ],
    )

    connector = make_connector(path, COMPANY_MAPPINGS)

    with pytest.raises(ValueError, match="ID"):
        connector.backfill("companies")


def test_incremental_sync_rejects_invalid_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(
        path,
        COMPANY_HEADERS,
        [
            {
                "id": "c1",
                "name": "Acme",
                "domain": "acme.com",
                "updated_at": "not-a-timestamp",
                "archived": "false",
            }
        ],
    )

    connector = make_connector(path, COMPANY_MAPPINGS)

    with pytest.raises(ValueError):
        connector.incremental_sync("companies", None)


def test_backfill_rejects_invalid_archive_value(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(
        path,
        COMPANY_HEADERS,
        [
            {
                "id": "c1",
                "name": "Acme",
                "domain": "acme.com",
                "updated_at": "2026-12-01T10:00:00Z",
                "archived": "unknown",
            }
        ],
    )

    connector = make_connector(path, COMPANY_MAPPINGS)

    with pytest.raises(ValueError):
        connector.backfill("companies")


def test_cursor_rejects_source_file_changes(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS, page_size=1)

    first_page = connector.backfill("companies")

    assert first_page.next_cursor is not None

    write_csv(
        path,
        COMPANY_HEADERS,
        company_rows()
        + [
            {
                "id": "c4",
                "name": "Umbrella",
                "domain": "umbrella.com",
                "updated_at": "2026-12-04T10:00:00Z",
                "archived": "false",
            }
        ],
    )

    with pytest.raises(ValueError):
        connector.backfill("companies", first_page.next_cursor)


def test_webhook_handler_is_not_supported(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS)

    with pytest.raises(NotImplementedError):
        connector.webhook_handler({}, {})


def test_schema_version_is_available(tmp_path: Path) -> None:
    path = tmp_path / "companies.csv"
    write_csv(path, COMPANY_HEADERS, company_rows())

    connector = make_connector(path, COMPANY_MAPPINGS)

    assert connector.schema_version
