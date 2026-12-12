"""Short-lived durable inputs for an unpublished edition. Never cache HTTP headers."""

from datetime import timedelta
import json

from sqlalchemy import delete, select

from ..models import Checkpoint
from .transactions import writing


class Checkpoints:
    def __init__(self, factory, day, run_id):
        self.factory, self.day, self.run_id = factory, day.isoformat(), run_id
        with factory.begin() as session:
            session.execute(delete(Checkpoint).where(
                Checkpoint.day < (day - timedelta(days=7)).isoformat()))
            self.saved = {row.name: row.payload for row in session.scalars(
                select(Checkpoint).filter_by(day=self.day))}

    def get(self, name):
        return json.loads(self.saved[name]) if name in self.saved else None

    def save(self, name, data):
        payload = json.dumps(data, ensure_ascii=False)
        if len(payload.encode()) > 8 * 1024 * 1024:
            return  # Oversized feeds remain usable but are refetched after interruption.
        with writing(self.factory) as session:
            session.merge(Checkpoint(day=self.day, name=name, run_id=self.run_id, payload=payload))

    def clear(self, session):
        session.execute(delete(Checkpoint).where(Checkpoint.day == self.day))
