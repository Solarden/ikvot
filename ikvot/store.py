"""The SQLite file with the runs, their maps and their paths. It holds a floor plan."""

import hashlib
import json
import sqlite3
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from ikvot.path import Piece

# Script n brings a file from schema n to n + 1. A released script never changes; a new schema is a new script.
MIGRATIONS = [
    """
    CREATE TABLE maps (
        id INTEGER PRIMARY KEY,
        sha256 TEXT NOT NULL UNIQUE,         -- of the JSON inside `data`
        vendor_map_id INTEGER,
        data BLOB NOT NULL                   -- zlib of the map JSON, without its nonce and path
    );

    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        started_at INTEGER NOT NULL,         -- Unix ms
        ended_at INTEGER,                    -- NULL while the run is open
        result TEXT CHECK (result IN ('finished', 'stopped', 'error')),
        message TEXT,
        rooms_requested TEXT,                -- JSON list of segment ids, or NULL
        rooms_source TEXT CHECK (rooms_source IN ('active', 'command')),
        area_cm2 INTEGER,
        battery_start INTEGER,
        battery_end INTEGER,
        map_id INTEGER REFERENCES maps(id),
        CHECK ((ended_at IS NULL) = (result IS NULL))
    );
    CREATE UNIQUE INDEX runs_one_open ON runs ((ended_at IS NULL)) WHERE ended_at IS NULL;

    CREATE TABLE path_pieces (
        run_id INTEGER NOT NULL REFERENCES runs(id),
        seq INTEGER NOT NULL,                -- order of arrival within the run
        strand INTEGER NOT NULL,             -- a new firmware path starts a new strand
        arrived_at INTEGER NOT NULL,         -- Unix ms
        points TEXT NOT NULL,                -- JSON flat [x0, y0, x1, y1, ...] in whole cm
        PRIMARY KEY (run_id, seq)
    );
    """,
]


class StoreError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OpenRun:
    id: int
    started_at: int
    # The last strand stored so far, to go on from after a restart.
    strand: int
    points: tuple[int, ...] = field(repr=False)


class Store:
    """Every write is committed before its method returns. All times are Unix ms."""

    def __init__(self, path: Path) -> None:
        # Created here, because SQLite would make the file readable for every user of the machine.
        path.touch(mode=0o600)
        self._db = sqlite3.connect(path)
        try:
            self._prepare(path)
        except BaseException:
            self._db.close()
            raise

    def _prepare(self, path: Path) -> None:
        (version,) = self._db.execute("PRAGMA user_version").fetchone()
        if version > len(MIGRATIONS):
            raise StoreError(f"{path}: written by a newer Ikvot (schema {version}, this one knows {len(MIGRATIONS)})")

        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA foreign_keys = ON")
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            self._db.executescript(f"BEGIN; {script} PRAGMA user_version = {number}; COMMIT;")

    def close(self) -> None:
        self._db.close()

    def open_run(self) -> OpenRun | None:
        run = self._db.execute("SELECT id, started_at FROM runs WHERE ended_at IS NULL").fetchone()
        if run is None:
            return None

        pieces = self._db.execute(
            """
            SELECT strand, points FROM path_pieces
            WHERE run_id = :run AND strand = (SELECT max(strand) FROM path_pieces WHERE run_id = :run)
            ORDER BY seq
            """,
            {"run": run[0]},
        ).fetchall()
        points = tuple(value for _, piece in pieces for value in json.loads(piece))

        return OpenRun(*run, strand=pieces[0][0] if pieces else 0, points=points)

    def start_run(self, started_at: int) -> int:
        with self._db:
            return self._db.execute("INSERT INTO runs (started_at) VALUES (?)", (started_at,)).lastrowid

    def end_run(self, run_id: int, ended_at: int, result: str, message: str | None = None) -> None:
        with self._db:
            ended = self._db.execute(
                "UPDATE runs SET ended_at = ?, result = ?, message = ? WHERE id = ? AND ended_at IS NULL",
                (ended_at, result, message, run_id),
            )
            if not ended.rowcount:
                raise StoreError(f"run {run_id} is not open")

    def add_piece(self, run_id: int, piece: Piece, arrived_at: int) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO path_pieces (run_id, seq, strand, arrived_at, points)
                SELECT :run, coalesce(max(seq) + 1, 0), :strand, :arrived_at, :points
                FROM path_pieces WHERE run_id = :run
                """,
                {"run": run_id, "strand": piece.strand, "arrived_at": arrived_at, "points": json.dumps(piece.points)},
            )

    def set_map(self, run_id: int, raw: dict) -> None:
        """Store `raw`, the map JSON as Valetudo sent it, as the run's map. The same map is stored once."""
        # Valetudo puts a fresh nonce on every map, so with it no two maps would be the same.
        meta = {key: value for key, value in raw["metaData"].items() if key != "nonce"}
        entities = [entity for entity in raw["entities"] if entity["type"] != "path"]
        kept = raw | {"metaData": meta, "entities": entities}
        data = json.dumps(kept, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(data).hexdigest()
        with self._db:
            self._db.execute(
                "INSERT INTO maps (sha256, vendor_map_id, data) VALUES (?, ?, ?) ON CONFLICT (sha256) DO NOTHING",
                (digest, meta.get("vendorMapId"), zlib.compress(data)),
            )
            self._db.execute(
                "UPDATE runs SET map_id = (SELECT id FROM maps WHERE sha256 = ?) WHERE id = ?", (digest, run_id)
            )
