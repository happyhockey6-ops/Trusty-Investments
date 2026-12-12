"""SEC registry and point-in-time listing evidence."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ibi.db.base import Base


def current_index(name, *columns, where, unique=True):
    return Index(
        name, *columns, unique=unique, sqlite_where=text(where), postgresql_where=text(where)
    )


SEC_ID = (
    "'CIK' || substr('0000000000' || CAST(cik AS varchar(10)), "
    "length(CAST(cik AS varchar(10))) + 1)"
)


class Issuer(Base):
    __tablename__ = "issuers"
    __table_args__ = (
        CheckConstraint(
            "cik BETWEEN 1 AND 9999999999 AND cik = CAST(cik AS BIGINT)", name="ck_issuer_cik"
        ),
        CheckConstraint(
            "issuer_kind IN ('sec_registrant','private_company','fund')", name="ck_issuer_kind"
        ),
        CheckConstraint(
            f"issuer_kind <> 'sec_registrant' OR (cik IS NOT NULL AND issuer_id = ({SEC_ID}))",
            name="ck_issuer_sec_identity",
        ),
    )

    issuer_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    cik: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    issuer_kind: Mapped[str] = mapped_column(String(32))
    current_name: Mapped[str] = mapped_column(Text)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_source_document_id: Mapped[int | None] = mapped_column(ForeignKey("source_documents.id"))


class IssuerName(Base):
    __tablename__ = "issuer_names"
    __table_args__ = (
        CheckConstraint("first_seen_at <= last_seen_at", name="ck_issuer_name_dates"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    issuer_id: Mapped[str] = mapped_column(ForeignKey("issuers.issuer_id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_source_document_id: Mapped[int] = mapped_column(ForeignKey("source_documents.id"))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_source_document_id: Mapped[int] = mapped_column(
        ForeignKey("source_documents.id"), index=True
    )


class Security(Base):
    __tablename__ = "securities"
    __table_args__ = (
        CheckConstraint("security_kind = 'unclassified'", name="ck_security_kind"),
        CheckConstraint(
            "link_basis IN ('first_observation','new_listing',"
            "'unresolved_multiple','migration_backfill')",
            name="ck_security_link_basis",
        ),
    )

    security_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    issuer_id: Mapped[str] = mapped_column(ForeignKey("issuers.issuer_id"), index=True)
    security_kind: Mapped[str] = mapped_column(String(32), server_default="unclassified")
    link_basis: Mapped[str] = mapped_column(String(32))
    created_from_source_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_documents.id")
    )


class ListingInterval(Base):
    __tablename__ = "listing_intervals"
    __table_args__ = (
        CheckConstraint(
            "(ended_at IS NULL) = (ended_source_document_id IS NULL)",
            name="ck_listing_interval_end",
        ),
        CheckConstraint(
            "first_seen_at <= last_seen_at AND (ended_at IS NULL OR last_seen_at <= ended_at)",
            name="ck_listing_interval_dates",
        ),
        CheckConstraint(
            "(continues_interval_id IS NULL) = (continuation_basis IS NULL) AND "
            "continuation_basis IN ('inferred_ticker_change','exchange_change')",
            name="ck_listing_interval_continuation",
        ),
        CheckConstraint(
            f"cik BETWEEN 1 AND 9999999999 AND issuer_id = ({SEC_ID})",
            name="ck_listing_interval_cik",
        ),
        Index("ix_listing_interval_ticker_end", "ticker_key", "ended_at"),
        current_index(
            "uq_listing_open_exchange",
            "cik",
            "ticker_key",
            "exchange",
            where="ended_at IS NULL AND exchange IS NOT NULL",
        ),
        current_index(
            "uq_listing_open_null_exchange",
            "cik",
            "ticker_key",
            where="ended_at IS NULL AND exchange IS NULL",
        ),
        current_index("ix_listing_open", "id", where="ended_at IS NULL", unique=False),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.security_id"))
    issuer_id: Mapped[str] = mapped_column(ForeignKey("issuers.issuer_id"), index=True)
    cik: Mapped[int] = mapped_column(BigInteger, index=True)
    ticker: Mapped[str] = mapped_column(Text)
    ticker_key: Mapped[str] = mapped_column(Text)
    raw_ticker: Mapped[str] = mapped_column(Text)
    exchange: Mapped[str | None] = mapped_column(Text)
    first_seen_source_document_id: Mapped[int] = mapped_column(ForeignKey("source_documents.id"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_source_document_id: Mapped[int] = mapped_column(ForeignKey("source_documents.id"))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_source_document_id: Mapped[int | None] = mapped_column(ForeignKey("source_documents.id"))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    continues_interval_id: Mapped[int | None] = mapped_column(ForeignKey("listing_intervals.id"))
    continuation_basis: Mapped[str | None] = mapped_column(String(32))
    history_truncated: Mapped[bool]


class CoverageDataset(Base):
    __tablename__ = "coverage_datasets"
    __table_args__ = (
        CheckConstraint(
            "source_status IN ('configured','not_configured')", name="ck_coverage_source"
        ),
    )

    dataset: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_status: Mapped[str] = mapped_column(String(16))
    description: Mapped[str] = mapped_column(Text)


class CoverageRecord(Base):
    __tablename__ = "coverage_records"
    __table_args__ = (
        CheckConstraint(
            "status IN ('available','missing','error','not_attempted','not_applicable')",
            name="ck_coverage_status",
        ),
        CheckConstraint("recorded_at <= superseded_at", name="ck_coverage_dates"),
        current_index("uq_coverage_current", "issuer_id", "dataset", where="superseded_at IS NULL"),
        Index("ix_coverage_dataset_status", "dataset", "status"),
        Index("ix_coverage_issuer_history", "issuer_id", "recorded_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    issuer_id: Mapped[str] = mapped_column(ForeignKey("issuers.issuer_id"))
    dataset: Mapped[str] = mapped_column(ForeignKey("coverage_datasets.dataset"))
    status: Mapped[str] = mapped_column(String(16))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    evidence_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_source_document_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_documents.id")
    )
    evidence_refresh_item_id: Mapped[int | None] = mapped_column(ForeignKey("refresh_items.id"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TierAssignment(Base):
    __tablename__ = "tier_assignments"
    __table_args__ = (
        CheckConstraint(
            "(track = 'base' AND tier IN ('T1','T2')) OR (track = 'monitor' AND tier = 'T3')",
            name="ck_tier_track",
        ),
        CheckConstraint(
            "source IN ('operator','universe','migration_backfill')", name="ck_tier_source"
        ),
        CheckConstraint("assigned_at <= ended_at", name="ck_tier_dates"),
        CheckConstraint("length(reason) <= 200", name="ck_tier_reason_length"),
        current_index("uq_tier_current", "issuer_id", "track", where="ended_at IS NULL"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    issuer_id: Mapped[str] = mapped_column(ForeignKey("issuers.issuer_id"))
    track: Mapped[str] = mapped_column(String(16))
    tier: Mapped[str] = mapped_column(String(2))
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(200))


class SyncState(Base):
    __tablename__ = "security_master_sync"
    __table_args__ = (
        CheckConstraint("id = 1 AND snapshots_applied >= 0", name="ck_security_sync_singleton"),
        CheckConstraint("last_mode IN ('incremental','rebuild')", name="ck_security_sync_mode"),
        CheckConstraint(
            "(synced_source_document_id IS NULL) = (synced_retrieval_at IS NULL)",
            name="ck_security_sync_watermark",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    synced_source_document_id: Mapped[int | None] = mapped_column(ForeignKey("source_documents.id"))
    synced_retrieval_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snapshots_applied: Mapped[int]
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_mode: Mapped[str | None] = mapped_column(String(16))
