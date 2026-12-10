from __future__ import annotations

from uuid import UUID  # noqa: TC003

from sqlalchemy import BigInteger, Index, Integer, LargeBinary, String, Text, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class EventRecord(Base):
    __abstract__ = True

    originator_id: Mapped[UUID]
    originator_version: Mapped[int]
    topic: Mapped[str]
    state: Mapped[bytes]


class StoredEventRecord(EventRecord):
    __abstract__ = True

    # Notification ID.
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
        autoincrement=True,
    )

    # Originator ID (e.g. an entity or aggregate ID).
    originator_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)

    # Originator version of item in sequence.
    originator_version: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        nullable=False,
    )

    # Topic of the item (e.g. path to domain event class).
    topic: Mapped[str] = mapped_column(Text(), nullable=False)

    # State of the item (serialized dict, possibly encrypted).
    state: Mapped[bytes] = mapped_column(LargeBinary(), nullable=False)

    __table_args__ = (
        Index(
            "stored_aggregate_event_index",
            "originator_id",
            "originator_version",
            unique=True,
        ),
    )


class SnapshotRecord(EventRecord):
    __abstract__ = True

    # Originator ID (e.g. an entity or aggregate ID).
    originator_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)

    # Originator version of item in sequence.
    originator_version: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
    )

    # Topic of the item (e.g. path to domain entity class).
    topic: Mapped[str] = mapped_column(Text(), nullable=False)

    # State of the item (serialized dict, possibly encrypted).
    state: Mapped[bytes] = mapped_column(LargeBinary(), nullable=False)


class NotificationTrackingRecord(Base):
    __abstract__ = True

    # Application name.
    application_name: Mapped[str] = mapped_column(String(length=32), primary_key=True)

    # Notification ID.
    notification_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        nullable=False,
    )
