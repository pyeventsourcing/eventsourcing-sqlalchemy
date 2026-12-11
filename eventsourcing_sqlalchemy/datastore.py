from __future__ import annotations

import contextlib
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar, Token
from threading import Lock
from typing import TYPE_CHECKING, Any, ClassVar, cast

import sqlalchemy.exc
from eventsourcing.persistence import (
    DatabaseError,
    DataError,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    PersistenceError,
    ProgrammingError,
)
from sqlalchemy import Engine, Index, create_engine, text
from sqlalchemy.orm import Session, scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool
from typing_extensions import TypeVar

from eventsourcing_sqlalchemy.models import (
    Base,
    NotificationTrackingRecord,
    SnapshotRecord,
    StoredEventRecord,
)

if TYPE_CHECKING:
    from _thread import LockType
    from collections.abc import Generator
    from types import TracebackType

    from sqlalchemy.engine import Connection

TRecord = TypeVar("TRecord", bound=Base)


transactions: ContextVar[Transaction] = ContextVar("transactions")

exception_classes = {
    ec.__name__: ec
    for ec in (
        DatabaseError,
        DataError,
        IntegrityError,
        InterfaceError,
        InternalError,
        NotSupportedError,
        OperationalError,
        PersistenceError,
        ProgrammingError,
    )
}


class Transaction:
    def __init__(
        self,
        session_factory: sessionmaker[Session] | scoped_session[Session],
        *,
        commit: bool,
        lock: LockType | None,
        is_scoped_session: bool = False,
    ):
        self._session_factory = session_factory
        self.session: Session | scoped_session[Session] | None = None
        self.commit = commit
        self.lock = lock
        self.nested_level = 0
        self.token: Token[Transaction] | None = None
        self.is_scoped_session = is_scoped_session

    def __enter__(self) -> Session:
        if self.nested_level == 0:
            if self.lock is not None:
                self.lock.acquire()
            try:
                if self.is_scoped_session:
                    self.session = cast(scoped_session[Session], self._session_factory)
                else:
                    self.session = cast(sessionmaker[Session], self._session_factory)()
                    self.token = transactions.set(self)
                    self.session.begin()
            except BaseException:
                if not self.is_scoped_session:
                    if self.token is not None:
                        transactions.reset(self.token)
                        self.token = None
                    if self.session is not None:
                        self.session.close()
                if self.lock is not None:
                    self.lock.release()
                raise
        self.nested_level += 1
        return cast(Session, self.session)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> bool | None:
        self.nested_level -= 1
        if self.nested_level == 0:
            assert self.session is not None
            try:
                if exc_value:
                    if not self.is_scoped_session:
                        self.session.rollback()
                    raise exc_value
                if not self.commit:
                    if not self.is_scoped_session:
                        with contextlib.suppress(
                            sqlite3.OperationalError,
                            sqlalchemy.exc.OperationalError,
                        ):
                            self.session.rollback()
                elif not self.is_scoped_session:
                    self.session.commit()
            except sqlalchemy.exc.InterfaceError as e:
                raise InterfaceError(e) from e
            except sqlalchemy.exc.DataError as e:
                raise DataError(e) from e
            except sqlalchemy.exc.OperationalError as e:
                raise OperationalError(e) from e
            except sqlalchemy.exc.IntegrityError as e:
                raise IntegrityError(e) from e
            except sqlalchemy.exc.InternalError as e:
                raise InternalError(e) from e
            except sqlalchemy.exc.ProgrammingError as e:
                raise ProgrammingError(e) from e
            except sqlalchemy.exc.NotSupportedError as e:
                raise NotSupportedError(e) from e
            except sqlalchemy.exc.DatabaseError as e:
                raise DatabaseError(e) from e
            except sqlalchemy.exc.SQLAlchemyError as e:
                raise PersistenceError(e) from e
            finally:
                try:
                    if not self.is_scoped_session:
                        self.session.close()
                finally:
                    if not self.is_scoped_session and self.token is not None:
                        transactions.reset(self.token)
                        self.token = None
                    if self.lock is not None:
                        self.lock.release()
        return None


class SQLAlchemyDatastore:
    base_snapshot_record_cls = SnapshotRecord
    base_stored_event_record_cls = StoredEventRecord
    base_notification_tracking_record_cls = NotificationTrackingRecord
    record_classes: ClassVar[dict[str, tuple[type[Base], type[Base]]]] = {}

    def __init__(
        self,
        *,
        session: scoped_session[Session] | None = None,
        session_maker: sessionmaker[Session] | None = None,
        url: str | None = None,
        autoflush: bool = True,
        schema: str | None = None,
        **engine_kwargs: Any,
    ):
        self.engine: Engine | Connection | None = None
        self.session_maker: sessionmaker[Session] | None = None
        self.schema = schema
        self.scoped_session: scoped_session[Session] | None = None
        self.is_sqlite_in_memory_db = False
        self.is_sqlite_filedb = False
        self.is_sqlite_wal_mode = False
        self.access_lock: LockType | None = None
        self.write_lock: LockType | None = None
        self._tried_init_sqlite_wal_mode = False
        self._wal_mode_lock = Lock()
        self._owns_engine = False

        if session is not None:
            self.set_scoped_session(session)
        elif session_maker is not None:
            self.session_maker = session_maker
            with self.session_maker() as maker:
                self.engine = maker.get_bind()
        elif url:
            if url.startswith("sqlite"):
                if ":memory:" in url or "mode=memory" in url:
                    engine_kwargs = dict(engine_kwargs)
                    self.is_sqlite_in_memory_db = True
                    connect_args = dict(engine_kwargs.get("connect_args") or {})
                    if "check_same_thread" not in connect_args:
                        connect_args["check_same_thread"] = False
                    engine_kwargs["connect_args"] = connect_args
                    if "poolclass" not in engine_kwargs:
                        engine_kwargs["poolclass"] = StaticPool
                    self.access_lock = Lock()
                else:
                    self.write_lock = Lock()

            engine = create_engine(url, echo=False, **engine_kwargs)
            self._owns_engine = True
            self.is_sqlite_filedb = (
                engine.dialect.name == "sqlite" and not self.is_sqlite_in_memory_db
            )
            self.engine = engine
            self.session_maker = sessionmaker(bind=self.engine, autoflush=autoflush)

    def set_scoped_session(self, session: scoped_session[Session]) -> None:
        self.close()
        self._owns_engine = False
        self.is_sqlite_in_memory_db = False
        self.is_sqlite_filedb = False
        self.is_sqlite_wal_mode = False
        self._tried_init_sqlite_wal_mode = False
        self.scoped_session = session
        self.access_lock = None
        self.write_lock = None
        self.engine = self.scoped_session.get_bind()
        self.session_maker = None

    def init_sqlite_wal_mode(self) -> None:
        if self._tried_init_sqlite_wal_mode:
            return
        with self._wal_mode_lock:
            if self._tried_init_sqlite_wal_mode:
                return
            if self.is_sqlite_filedb and not self.is_sqlite_wal_mode:
                engine = self.engine
                assert engine and isinstance(engine, Engine)
                with engine.connect() as connection:
                    cursor_result = connection.execute(text("PRAGMA journal_mode=WAL;"))
                    if next(iter(cursor_result))[0] == "wal":
                        self.is_sqlite_wal_mode = True
            self._tried_init_sqlite_wal_mode = True

    def transaction(self, *, commit: bool) -> Transaction:
        try:
            transaction = transactions.get()
        except LookupError:
            if not self._tried_init_sqlite_wal_mode:
                self.init_sqlite_wal_mode()
            lock: LockType | None = None
            if self.access_lock:
                lock = self.access_lock
            elif commit and self.write_lock:
                lock = self.write_lock
            session_factory: sessionmaker[Session] | scoped_session[Session]
            if self.scoped_session is None:
                assert self.session_maker is not None
                session_factory = self.session_maker
            else:
                session_factory = self.scoped_session
            transaction = Transaction(
                session_factory,
                commit=commit,
                lock=lock,
                is_scoped_session=self.scoped_session is not None,
            )
        else:
            if commit is True and transaction.commit is False:
                msg = "Transaction already started with commit=False"
                raise ProgrammingError(msg)
        return transaction

    @contextmanager
    def get_connection(self) -> Generator[Connection]:
        engine = self.engine
        assert engine and isinstance(engine, Engine)
        if self.access_lock is not None:
            self.access_lock.acquire()
        try:
            with engine.connect() as conn:
                yield conn
        except Exception as e:
            if type(e).__name__ in exception_classes:
                raise exception_classes[type(e).__name__](str(e)) from e
            raise
        finally:
            if self.access_lock is not None:
                self.access_lock.release()

    @classmethod
    def define_record_class(
        cls,
        cls_name: str,
        table_name: str,
        schema_name: str | None,
        base_cls: type[TRecord],
    ) -> type[TRecord]:
        record_classes_key = (schema_name or "public") + "." + table_name
        try:
            record_class, record_base_cls = cls.record_classes[record_classes_key]
            if record_base_cls is not base_cls:
                msg = (
                    f"Have already defined a record class with table name {table_name} "
                    f"from a different base class {record_base_cls}"
                )
                raise ValueError(msg)
        except KeyError:
            table_args: list[Any] = []
            for table_arg in base_cls.__dict__.get("__table_args__", ()):
                if isinstance(table_arg, Index):
                    new_index = Index(
                        f"{table_name}_aggregate_idx",
                        *table_arg.expressions,
                        unique=table_arg.unique,
                    )
                    table_args.append(new_index)
                else:
                    table_args.append(table_arg)
            if schema_name is not None:
                if table_args and isinstance(table_args[-1], dict):
                    table_args[-1]["schema"] = schema_name
                else:
                    table_args.append({"schema": schema_name})
            record_class = type(
                cls_name,
                (base_cls,),
                {
                    "__tablename__": table_name,
                    "__table_args__": tuple(table_args),
                },
            )
            cls.record_classes[record_classes_key] = (record_class, base_cls)
        return cast(type[TRecord], record_class)

    def close(self) -> None:
        engine = self.engine
        if self._owns_engine and engine and isinstance(engine, Engine):
            if self.access_lock is not None:
                with self.access_lock:
                    engine.dispose()
            else:
                engine.dispose()
