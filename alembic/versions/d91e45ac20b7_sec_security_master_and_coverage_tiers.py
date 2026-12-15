"""SEC security master and coverage tiers

Revision ID: d91e45ac20b7
Revises: ab6d47c903e1
Create Date: 2026-12-12 16:45:51.378653
"""

import sqlalchemy as sa
from alembic import op

revision = "d91e45ac20b7"
down_revision = "ab6d47c903e1"
branch_labels = None
depends_on = None

SEC_ID = (
    "'CIK' || substr('0000000000' || CAST(cik AS varchar(10)), "
    "length(CAST(cik AS varchar(10))) + 1)"
)


def upgrade() -> None:
    op.create_table(
        "coverage_datasets",
        sa.Column("dataset", sa.String(length=64), nullable=False),
        sa.Column("source_status", sa.String(length=16), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "source_status IN ('configured','not_configured')", name="ck_coverage_source"
        ),
        sa.PrimaryKeyConstraint("dataset"),
    )
    op.create_table(
        "issuers",
        sa.Column("issuer_id", sa.String(length=64), nullable=False),
        sa.Column("cik", sa.BigInteger(), nullable=True),
        sa.Column("issuer_kind", sa.String(length=32), nullable=False),
        sa.Column("current_name", sa.Text(), nullable=False),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_source_document_id", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            f"issuer_kind <> 'sec_registrant' OR (cik IS NOT NULL AND issuer_id = ({SEC_ID}))",
            name="ck_issuer_sec_identity",
        ),
        sa.CheckConstraint(
            "issuer_kind IN ('sec_registrant','private_company','fund')", name="ck_issuer_kind"
        ),
        sa.CheckConstraint(
            "cik BETWEEN 1 AND 9999999999 AND cik = CAST(cik AS BIGINT)", name="ck_issuer_cik"
        ),
        sa.ForeignKeyConstraint(
            ["first_source_document_id"],
            ["source_documents.id"],
        ),
        sa.PrimaryKeyConstraint("issuer_id"),
        sa.UniqueConstraint("cik"),
    )
    op.create_table(
        "security_master_sync",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("synced_source_document_id", sa.Integer(), nullable=True),
        sa.Column("synced_retrieval_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snapshots_applied", sa.Integer(), nullable=False),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_mode", sa.String(length=16), nullable=True),
        sa.CheckConstraint("last_mode IN ('incremental','rebuild')", name="ck_security_sync_mode"),
        sa.CheckConstraint(
            "(synced_source_document_id IS NULL) = (synced_retrieval_at IS NULL)",
            name="ck_security_sync_watermark",
        ),
        sa.CheckConstraint("id = 1 AND snapshots_applied >= 0", name="ck_security_sync_singleton"),
        sa.ForeignKeyConstraint(
            ["synced_source_document_id"],
            ["source_documents.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "coverage_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("issuer_id", sa.String(length=64), nullable=False),
        sa.Column("dataset", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("evidence_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence_source_document_id", sa.Integer(), nullable=True),
        sa.Column("evidence_refresh_item_id", sa.Integer(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('available','missing','error','not_attempted','not_applicable')",
            name="ck_coverage_status",
        ),
        sa.CheckConstraint("recorded_at <= superseded_at", name="ck_coverage_dates"),
        sa.ForeignKeyConstraint(
            ["dataset"],
            ["coverage_datasets.dataset"],
        ),
        sa.ForeignKeyConstraint(
            ["evidence_refresh_item_id"],
            ["refresh_items.id"],
        ),
        sa.ForeignKeyConstraint(
            ["evidence_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["issuer_id"],
            ["issuers.issuer_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_coverage_dataset_status", "coverage_records", ["dataset", "status"], unique=False
    )
    op.create_index(
        "ix_coverage_issuer_history", "coverage_records", ["issuer_id", "recorded_at"], unique=False
    )
    op.create_index(
        "uq_coverage_current",
        "coverage_records",
        ["issuer_id", "dataset"],
        unique=True,
        sqlite_where=sa.text("superseded_at IS NULL"),
        postgresql_where=sa.text("superseded_at IS NULL"),
    )
    op.create_table(
        "issuer_names",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("issuer_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_source_document_id", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_source_document_id", sa.Integer(), nullable=False),
        sa.CheckConstraint("first_seen_at <= last_seen_at", name="ck_issuer_name_dates"),
        sa.ForeignKeyConstraint(
            ["first_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["issuer_id"],
            ["issuers.issuer_id"],
        ),
        sa.ForeignKeyConstraint(
            ["last_source_document_id"],
            ["source_documents.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_issuer_names_issuer_id"), "issuer_names", ["issuer_id"], unique=False)
    op.create_index(
        op.f("ix_issuer_names_last_source_document_id"),
        "issuer_names",
        ["last_source_document_id"],
        unique=False,
    )
    op.create_table(
        "securities",
        sa.Column("security_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("issuer_id", sa.String(length=64), nullable=False),
        sa.Column(
            "security_kind", sa.String(length=32), server_default="unclassified", nullable=False
        ),
        sa.Column("link_basis", sa.String(length=32), nullable=False),
        sa.Column("created_from_source_document_id", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "link_basis IN ('first_observation','new_listing',"
            "'unresolved_multiple','migration_backfill')",
            name="ck_security_link_basis",
        ),
        sa.CheckConstraint("security_kind = 'unclassified'", name="ck_security_kind"),
        sa.ForeignKeyConstraint(
            ["created_from_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["issuer_id"],
            ["issuers.issuer_id"],
        ),
        sa.PrimaryKeyConstraint("security_id"),
    )
    op.create_index(op.f("ix_securities_issuer_id"), "securities", ["issuer_id"], unique=False)
    op.create_table(
        "tier_assignments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("issuer_id", sa.String(length=64), nullable=False),
        sa.Column("track", sa.String(length=16), nullable=False),
        sa.Column("tier", sa.String(length=2), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=True),
        sa.CheckConstraint(
            "(track = 'base' AND tier IN ('T1','T2')) OR (track = 'monitor' AND tier = 'T3')",
            name="ck_tier_track",
        ),
        sa.CheckConstraint(
            "source IN ('operator','universe','migration_backfill')", name="ck_tier_source"
        ),
        sa.CheckConstraint("assigned_at <= ended_at", name="ck_tier_dates"),
        sa.CheckConstraint("length(reason) <= 200", name="ck_tier_reason_length"),
        sa.ForeignKeyConstraint(
            ["issuer_id"],
            ["issuers.issuer_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_tier_current",
        "tier_assignments",
        ["issuer_id", "track"],
        unique=True,
        sqlite_where=sa.text("ended_at IS NULL"),
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_table(
        "listing_intervals",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("security_id", sa.Integer(), nullable=False),
        sa.Column("issuer_id", sa.String(length=64), nullable=False),
        sa.Column("cik", sa.BigInteger(), nullable=False),
        sa.Column("ticker", sa.Text(), nullable=False),
        sa.Column("ticker_key", sa.Text(), nullable=False),
        sa.Column("raw_ticker", sa.Text(), nullable=False),
        sa.Column("exchange", sa.Text(), nullable=True),
        sa.Column("first_seen_source_document_id", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_source_document_id", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_source_document_id", sa.Integer(), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("continues_interval_id", sa.Integer(), nullable=True),
        sa.Column("continuation_basis", sa.String(length=32), nullable=True),
        sa.Column("history_truncated", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "(continues_interval_id IS NULL) = (continuation_basis IS NULL) AND "
            "continuation_basis IN ('inferred_ticker_change','exchange_change')",
            name="ck_listing_interval_continuation",
        ),
        sa.CheckConstraint(
            f"cik BETWEEN 1 AND 9999999999 AND issuer_id = ({SEC_ID})",
            name="ck_listing_interval_cik",
        ),
        sa.CheckConstraint(
            "(ended_at IS NULL) = (ended_source_document_id IS NULL)",
            name="ck_listing_interval_end",
        ),
        sa.CheckConstraint(
            "first_seen_at <= last_seen_at AND (ended_at IS NULL OR last_seen_at <= ended_at)",
            name="ck_listing_interval_dates",
        ),
        sa.ForeignKeyConstraint(
            ["continues_interval_id"],
            ["listing_intervals.id"],
        ),
        sa.ForeignKeyConstraint(
            ["ended_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["first_seen_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["issuer_id"],
            ["issuers.issuer_id"],
        ),
        sa.ForeignKeyConstraint(
            ["last_seen_source_document_id"],
            ["source_documents.id"],
        ),
        sa.ForeignKeyConstraint(
            ["security_id"],
            ["securities.security_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_listing_interval_ticker_end",
        "listing_intervals",
        ["ticker_key", "ended_at"],
        unique=False,
    )
    op.create_index(op.f("ix_listing_intervals_cik"), "listing_intervals", ["cik"], unique=False)
    op.create_index(
        op.f("ix_listing_intervals_issuer_id"), "listing_intervals", ["issuer_id"], unique=False
    )
    op.create_index(
        "ix_listing_open",
        "listing_intervals",
        ["id"],
        unique=False,
        sqlite_where=sa.text("ended_at IS NULL"),
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "uq_listing_open_exchange",
        "listing_intervals",
        ["cik", "ticker_key", "exchange"],
        unique=True,
        sqlite_where=sa.text("ended_at IS NULL AND exchange IS NOT NULL"),
        postgresql_where=sa.text("ended_at IS NULL AND exchange IS NOT NULL"),
    )
    op.create_index(
        "uq_listing_open_null_exchange",
        "listing_intervals",
        ["cik", "ticker_key"],
        unique=True,
        sqlite_where=sa.text("ended_at IS NULL AND exchange IS NULL"),
        postgresql_where=sa.text("ended_at IS NULL AND exchange IS NULL"),
    )

    registry = sa.table(
        "coverage_datasets",
        sa.column("dataset"),
        sa.column("source_status"),
        sa.column("description"),
    )
    op.bulk_insert(
        registry,
        [
            dict(dataset=key, source_status=status, description=description)
            for key, status, description in (
                ("sec_listing", "configured", "SEC listings snapshots"),
                ("sec_submissions", "configured", "SEC submissions archives"),
                ("sec_companyfacts", "configured", "SEC XBRL company facts archives"),
                ("calculated_metrics", "configured", "Stored Trusty calculations"),
                ("market_prices", "not_configured", "Market prices"),
                ("news", "not_configured", "Company news"),
                ("analyst_estimates", "not_configured", "Analyst estimates"),
                ("etf_holdings", "not_configured", "ETF holdings"),
                ("private_funding", "not_configured", "Private funding"),
            )
        ],
    )
    op.execute("INSERT INTO security_master_sync (id, snapshots_applied) VALUES (1, 0)")
    op.execute("""
        INSERT INTO issuers
            (issuer_id, cik, issuer_kind, current_name, first_observed_at, first_source_document_id)
        SELECT entity_id, cik, 'sec_registrant', name, added_at, source_document_id
        FROM tracked_companies ORDER BY cik
    """)
    op.execute("""
        INSERT INTO tier_assignments (issuer_id, track, tier, assigned_at, ended_at, source, reason)
        SELECT entity_id, 'monitor', 'T3', added_at, deactivated_at, 'migration_backfill',
            'Backfilled from tracked_companies; earlier membership history not recorded.'
        FROM tracked_companies ORDER BY cik
    """)


def downgrade() -> None:
    for table in (
        "listing_intervals",
        "securities",
        "issuer_names",
        "tier_assignments",
        "coverage_records",
        "coverage_datasets",
        "issuers",
        "security_master_sync",
    ):
        op.drop_table(table)
