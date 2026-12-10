from __future__ import annotations

import select
from threading import Thread
from typing import TYPE_CHECKING, Any, cast

import eventsourcing.persistence
from eventsourcing.persistence import (
    AggregateRecorder,
    ApplicationRecorder,
    IntegrityError,
    ListenNotifySubscription,
    Notification,
    ProcessRecorder,
    ProgrammingError,
    StoredEvent,
    Subscription,
    Tracking,
    TrackingRecorder,
)
from sqlalchemy import Engine, Table, text
from sqlalchemy.orm import Mapped, Session

from eventsourcing_sqlalchemy.models import (
    EventRecord,
    StoredEventRecord,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from uuid import UUID

    from eventsourcing_sqlalchemy.datastore import SQLAlchemyDatastore, Transaction


class SQLAlchemyRecorder:
    """Base class for recorders that use SQLAlchemy."""

    POSTGRES_MAX_IDENTIFIER_LEN = 63

    def __init__(
        self,
        datastore: SQLAlchemyDatastore,
    ):
        self.datastore = datastore
        self.tables: list[Table] = []

    def check_identifier_length(self, table_name: str) -> None:
        assert self.datastore.engine is not None
        if (
            self.datastore.engine.dialect.name == "postgresql"
            and len(table_name) > SQLAlchemyRecorder.POSTGRES_MAX_IDENTIFIER_LEN
        ):
            msg = f"Identifier too long: {table_name}"
            raise ProgrammingError(msg)

    def create_table(self) -> None:
        assert self.datastore.engine is not None
        for table in self.tables:
            table.create(self.datastore.engine, checkfirst=True)

    def transaction(self, *, commit: bool = True) -> Transaction:
        return self.datastore.transaction(commit=commit)


class SQLAlchemyAggregateRecorder(SQLAlchemyRecorder, AggregateRecorder):
    def __init__(
        self,
        datastore: SQLAlchemyDatastore,
        *,
        events_table_name: str,
        for_snapshots: bool = False,
    ):
        super().__init__(datastore)
        self.events_table_name = events_table_name
        record_cls_name = "".join([
            s.capitalize()
            for s in (datastore.schema or "").split("_") + events_table_name.rstrip(
                "s"
            ).split("_")
        ])
        if not for_snapshots:
            base_cls: type[EventRecord] = self.datastore.base_stored_event_record_cls
            self._has_autoincrementing_ids = True
        else:
            base_cls = self.datastore.base_snapshot_record_cls
            self._has_autoincrementing_ids = False
        self.events_record_cls = self.datastore.define_record_class(
            cls_name=record_cls_name,
            table_name=self.events_table_name,
            schema_name=self.datastore.schema,
            base_cls=base_cls,
        )
        self.tables.append(cast(Table, self.events_record_cls.__table__))

    def insert_events(
        self, stored_events: Sequence[StoredEvent], **kwargs: Any
    ) -> Sequence[int] | None:
        with self.transaction(commit=True) as session:
            self._insert_stored_events(session, stored_events, **kwargs)
        return None

    def _insert_stored_events(
        self, session: Session, stored_events: Sequence[StoredEvent], **kwargs: Any
    ) -> Sequence[int] | None:
        records = [
            self.events_record_cls(
                originator_id=e.originator_id,
                originator_version=e.originator_version,
                topic=e.topic,
                state=e.state,
            )
            for e in stored_events
        ]
        if self._has_autoincrementing_ids:
            self._lock_table(session)
        for record in records:
            session.add(record)
        if self._has_autoincrementing_ids:
            session.flush()  # We want the autoincremented IDs now.
        return None

    def _lock_table(self, session: Session) -> None:
        assert self.datastore.engine is not None
        events_table_name = self.events_table_name
        if self.datastore.schema is not None:
            events_table_name = f"{self.datastore.schema}.{events_table_name}"
        if self.datastore.engine.dialect.name == "postgresql":
            # TODO: "SET LOCAL lock_timeout = '{x}s'" like in eventsourcing.postgres?
            session.execute(text(f"LOCK TABLE {events_table_name} IN EXCLUSIVE MODE"))
        elif self.datastore.engine.dialect.name == "mssql":
            pass
            # This doesn't work to ensure insert and commit order are the same:
            # session.connection(execution_options={"isolation_level": "SERIALIZABLE"})
            # This avoids deadlocks from TABLOCK but together still doesn't ensure
            # insert and commit order are the same:
            # session.execute(text(f"SET LOCK_TIMEOUT 18;"))
            # This gives deadlocks:
            # session.execute(
            #     text(
            #         f"DECLARE  @HideSelectFromOutput TABLE ( DoNotOutput INT); "
            #         f"INSERT INTO @HideSelectFromOutput "
            #         f"SELECT TOP 1 Id FROM {events_table_name} "
            #         f"WITH (TABLOCK);"
            #     )
            # )

    def select_events(
        self,
        originator_id: UUID | str,
        *,
        gt: int | None = None,
        lte: int | None = None,
        desc: bool = False,
        limit: int | None = None,
    ) -> list[StoredEvent]:
        with self.transaction(commit=False) as session:
            q = session.query(self.events_record_cls)
            q = q.filter(self.events_record_cls.originator_id == originator_id)
            originator_version: Mapped[int] = self.events_record_cls.originator_version
            if gt is not None:
                q = q.filter(originator_version > gt)
            if lte is not None:
                q = q.filter(originator_version <= lte)
            if desc:
                q = q.order_by(originator_version.desc())
            else:
                q = q.order_by(originator_version)
            records = q[0:limit] if limit is not None else list(q)

            return [
                StoredEvent(
                    originator_id=r.originator_id,
                    originator_version=r.originator_version,
                    topic=r.topic,
                    state=(
                        bytes(r.state) if isinstance(r.state, memoryview) else r.state
                    ),
                )
                for r in records
            ]


class SQLAlchemyApplicationRecorder(SQLAlchemyAggregateRecorder, ApplicationRecorder):
    def __init__(
        self,
        datastore: SQLAlchemyDatastore,
        *,
        events_table_name: str,
    ):
        super().__init__(datastore, events_table_name=events_table_name)
        self.channel_name = self.events_table_name.replace(".", "_")
        if self.datastore.schema:
            self.channel_name = self.datastore.schema + "_" + self.channel_name

    def insert_events(
        self,
        stored_events: Sequence[StoredEvent],
        *,
        session: Session | None = None,
        **kwargs: Any,
    ) -> Sequence[int] | None:
        if session is not None:
            assert isinstance(session, Session), type(session)
            self._insert_events(session, stored_events, **kwargs)
            notification_ids = self._insert_stored_events(
                session, stored_events, **kwargs
            )
        else:
            with self.transaction(commit=True) as tx_session:
                self._insert_events(tx_session, stored_events, **kwargs)
                notification_ids = self._insert_stored_events(
                    tx_session, stored_events, **kwargs
                )
        return notification_ids

    def _insert_events(
        self,
        session: Session,
        stored_events: Sequence[StoredEvent],
        **_: Any,
    ) -> Sequence[int] | None:
        pass

    def _insert_stored_events(
        self, session: Session, stored_events: Sequence[StoredEvent], **kwargs: Any
    ) -> Sequence[int]:
        records = [
            self.events_record_cls(
                originator_id=e.originator_id,
                originator_version=e.originator_version,
                topic=e.topic,
                state=e.state,
            )
            for e in stored_events
        ]
        if self._has_autoincrementing_ids:
            self._lock_table(session)
        for record in records:
            session.add(record)
        if self._has_autoincrementing_ids:
            session.flush()  # We want the autoincremented IDs now.
        self._notify_channel(session)
        return [cast(StoredEventRecord, r).id for r in records]

    def max_notification_id(self) -> int | None:
        try:
            with self.transaction(commit=False) as session:
                record_class = cast(type[StoredEventRecord], self.events_record_cls)
                q = session.query(record_class)
                q = q.order_by(record_class.id.desc())
                records = q[0:1]
                return records[0].id
        except (IndexError, AssertionError):
            return None

    def select_notifications(
        self,
        start: int | None,
        limit: int,
        stop: int | None = None,
        topics: Sequence[str] = (),
        *,
        inclusive_of_start: bool = True,
    ) -> list[Notification]:
        with self.transaction(commit=False) as session:
            record_class = cast(type[StoredEventRecord], self.events_record_cls)
            q = session.query(record_class)
            if start is not None:
                if inclusive_of_start:
                    q = q.filter(record_class.id >= start)
                else:
                    q = q.filter(record_class.id > start)
            if stop is not None:
                q = q.filter(record_class.id <= stop)
            if topics:
                q = q.filter(record_class.topic.in_(topics))
            q = q.order_by(record_class.id)  # Make it an index scan
            records = q[0:limit]

            return [
                Notification(
                    id=r.id,
                    originator_id=r.originator_id,
                    originator_version=r.originator_version,
                    topic=r.topic,
                    state=(
                        bytes(r.state) if isinstance(r.state, memoryview) else r.state
                    ),
                )
                for r in records
            ]

    def subscribe(
        self, gt: int | None = None, topics: Sequence[str] = ()
    ) -> Subscription[ApplicationRecorder]:
        assert self.datastore.engine
        if self.datastore.engine.dialect.name == "postgresql":
            return SQLAlchemySubscription(recorder=self, gt=gt, topics=topics)
        msg = "SQLAlchemyApplicationRecorder.subscribe() is not implemented for "
        msg += f"{self.datastore.engine.dialect}"
        raise NotImplementedError(msg)

    def _notify_channel(self, session: Session) -> None:
        """
        Send a NOTIFY on the channel using a SQLAlchemy connection.
        """
        assert self.datastore.engine
        if self.datastore.engine.dialect.name == "postgresql":
            session.execute(text(f'NOTIFY "{self.channel_name}"'))


class SQLAlchemySubscription(ListenNotifySubscription[SQLAlchemyApplicationRecorder]):
    def __init__(
        self,
        recorder: SQLAlchemyApplicationRecorder,
        gt: int | None = None,
        topics: Sequence[str] = (),
    ) -> None:
        assert isinstance(recorder, SQLAlchemyApplicationRecorder)
        self._sa_conn: Any = None
        self._driver_conn: Any = None
        self._listen_thread: Thread | None = None
        super().__init__(recorder=recorder, gt=gt, topics=topics)
        # Backwards compatibility with eventsourcing < 9.5.6 where
        # ListenNotifySubscription.__init__() did not call self._listen().
        if self._listen_thread is None:
            self._listen()

    def __exit__(self, *args: object, **kwargs: Any) -> None:
        try:
            super().__exit__(*args, **kwargs)
        finally:
            if self._listen_thread is not None:
                self._listen_thread.join()

    def _close_listen_connection(self) -> None:
        if self._sa_conn is not None:
            try:
                if self._driver_conn is not None and not getattr(
                    self._driver_conn, "closed", False
                ):
                    try:
                        with self._driver_conn.cursor() as cur:
                            cur.execute(f'UNLISTEN "{self._recorder.channel_name}";')
                    except Exception:  # noqa: S110
                        pass
                self._sa_conn.close()
            finally:
                self._sa_conn = None
                self._driver_conn = None

    def _listen(self) -> None:
        self._try_convert_errors(self._listen_raw_errors)

    def _listen_raw_errors(self) -> None:
        """Subscribe to PostgreSQL LISTEN channel synchronously BEFORE polling starts,
        then spawn background thread to wait for notifications.
        """
        engine = self._recorder.datastore.engine
        assert engine and isinstance(engine, Engine)
        assert engine.dialect.name == "postgresql"

        try:
            sa_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            self._sa_conn = sa_conn
            driver_conn = sa_conn.connection.driver_connection
            assert driver_conn is not None
            self._driver_conn = driver_conn

            with driver_conn.cursor() as cur:
                cur.execute(f'LISTEN "{self._recorder.channel_name}";')

            self._listen_thread = Thread(target=self._loop_on_listen)
            self._listen_thread.start()
        except BaseException:
            self._close_listen_connection()
            raise

    def _loop_on_listen(self) -> None:
        assert self._recorder.datastore.engine
        driver_name = self._recorder.datastore.engine.dialect.driver
        try:
            if driver_name == "psycopg":
                self._try_convert_errors(self._loop_on_listen_psycopg)
            elif driver_name == "psycopg2":
                self._try_convert_errors(self._loop_on_listen_psycopg2)
            else:
                msg = f"Unsupported driver: {driver_name}"
                raise NotImplementedError(msg)  # noqa: TRY301
        except BaseException as e:
            if not self._has_been_stopped:
                if self._thread_error is None:
                    self._thread_error = e
                self.stop()
        finally:
            self._close_listen_connection()

    def _loop_on_listen_psycopg(self) -> None:
        assert self._driver_conn is not None
        while not self._has_been_stopped and not self._thread_error:
            for _ in self._driver_conn.notifies(timeout=0.1):
                self._has_been_notified.set()
                if self._has_been_stopped or self._thread_error:
                    break

    def _loop_on_listen_psycopg2(self) -> None:
        assert self._driver_conn is not None
        while not self._has_been_stopped and not self._thread_error:
            if select.select([self._driver_conn], [], [], 0.1)[0]:
                self._driver_conn.poll()
                if self._driver_conn.notifies:
                    self._driver_conn.notifies.clear()
                    self._has_been_notified.set()

    def _try_convert_errors(self, f: Callable[[], None]) -> None:
        try:
            f()
        except Exception as e:
            es_e = getattr(eventsourcing.persistence, e.__class__.__name__, None)
            if (
                es_e is not None
                and issubclass(es_e, Exception)
                and not isinstance(e, es_e)
            ):
                raise es_e(str(e)) from e
            raise


class SQLAlchemyTrackingRecorder(SQLAlchemyRecorder, TrackingRecorder):
    def __init__(
        self,
        datastore: SQLAlchemyDatastore,
        *,
        tracking_table_name: str = "notification_tracking",
        **kwargs: Any,
    ):
        super().__init__(datastore=datastore, **kwargs)
        self.tracking_table_name = tracking_table_name
        self.tracking_record_cls = self.datastore.define_record_class(
            cls_name="NotificationTrackingRecord",
            table_name=self.tracking_table_name,
            schema_name=self.datastore.schema,
            base_cls=datastore.base_notification_tracking_record_cls,
        )
        self.tracking_table = cast(Table, self.tracking_record_cls.__table__)

    def create_table(self) -> None:
        super().create_table()
        assert self.datastore.engine is not None
        self.tracking_table.create(self.datastore.engine, checkfirst=True)

    def max_tracking_id(self, application_name: str) -> int | None:
        with self.transaction(commit=False) as session:
            q = session.query(self.tracking_record_cls)
            q = q.filter(self.tracking_record_cls.application_name == application_name)
            q = q.order_by(self.tracking_record_cls.notification_id.desc())
            try:
                max_id = q[0].notification_id
            except IndexError:
                max_id = None
        return max_id

    def insert_tracking(self, tracking: Tracking) -> None:
        with self.transaction(commit=True) as session:
            self._insert_tracking(session=session, tracking=tracking)

    def _insert_tracking(self, session: Session, tracking: Tracking) -> None:
        if tracking is not None and self.has_tracking_id(
            tracking.application_name, tracking.notification_id
        ):
            raise IntegrityError

        existing = (
            session.query(self.tracking_record_cls)
            .filter_by(application_name=str(tracking.application_name))
            .first()
        )
        if existing:
            existing.notification_id = tracking.notification_id
        else:
            record = self.tracking_record_cls(
                application_name=tracking.application_name,
                notification_id=tracking.notification_id,
            )
            session.add(record)


class SQLAlchemyProcessRecorder(
    SQLAlchemyTrackingRecorder, SQLAlchemyApplicationRecorder, ProcessRecorder
):
    def __init__(
        self,
        datastore: SQLAlchemyDatastore,
        *,
        events_table_name: str,
        tracking_table_name: str,
    ):
        super().__init__(
            datastore=datastore,
            tracking_table_name=tracking_table_name,
            events_table_name=events_table_name,
        )

    def _insert_events(
        self, session: Session, stored_events: Sequence[StoredEvent], **kwargs: Any
    ) -> None:
        tracking: Tracking | None = kwargs.get("tracking")
        if tracking is not None:
            self._insert_tracking(session, tracking)
        super()._insert_events(session=session, stored_events=stored_events, **kwargs)
