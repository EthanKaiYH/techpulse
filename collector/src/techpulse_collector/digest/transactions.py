from contextlib import contextmanager
import time
import logging


@contextmanager
def writing(factory):
    # SQLite serializes short writes. Acquire before reading a read-modify-write batch.
    started = time.monotonic()
    with factory.begin() as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        acquired = time.monotonic()
        yield session
    logging.getLogger(__name__).info("digest_write wait_ms=%d held_ms=%d",
                                     (acquired - started) * 1000, (time.monotonic() - acquired) * 1000)
