"""The SQLite file with the runs, their maps and their paths. It holds a floor plan."""

import hashlib
import json
import sqlite3
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ikvot.coverage import RoomRun, RoomSpots, Spots
from ikvot.path import Piece
from ikvot.runs import Ended, Started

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
        detector TEXT,                       -- JSON of RunDetector.state while the run is open
        last_seen INTEGER,                   -- Unix ms, while the run is open: when the robot was last heard from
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
    """
    ALTER TABLE runs ADD COLUMN coverage_width INTEGER;  -- cm, NULL until run_rooms holds the run's coverage

    CREATE TABLE run_rooms (
        run_id INTEGER NOT NULL REFERENCES runs(id),
        segment_id TEXT NOT NULL,
        name TEXT,
        spots BLOB NOT NULL,                 -- zlib of JSON: reached, near and missed, each a list of [x, y]
        PRIMARY KEY (run_id, segment_id)
    );
    """,
    """
    CREATE TABLE announced_rooms (segment_id TEXT PRIMARY KEY);  -- the rooms Home Assistant has sensors for
    """,
]


class StoreError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OpenRun:
    id: int
    last_seen: int
    # The last strand stored so far, to go on from after a restart.
    strand: int
    points: tuple[int, ...] = field(repr=False)
    detector: dict | None


@dataclass(frozen=True, slots=True, repr=False)
class StoredRun:
    """What a run's coverage is worked out from."""

    map: dict
    strands: list[list[int]]
    rooms: list[str] | None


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
        run = self._db.execute(
            """
            SELECT id, detector, max(
                started_at,
                coalesce(last_seen, 0),
                coalesce((SELECT max(arrived_at) FROM path_pieces WHERE run_id = runs.id), 0)
            )
            FROM runs WHERE ended_at IS NULL
            """
        ).fetchone()
        if run is None:
            return None

        run_id, detector, last_seen = run
        pieces = self._db.execute(
            """
            SELECT strand, points FROM path_pieces
            WHERE run_id = :run AND strand = (SELECT max(strand) FROM path_pieces WHERE run_id = :run)
            ORDER BY seq
            """,
            {"run": run_id},
        ).fetchall()
        points = tuple(value for _, piece in pieces for value in json.loads(piece))

        return OpenRun(
            run_id,
            last_seen,
            strand=pieces[0][0] if pieces else 0,
            points=points,
            detector=json.loads(detector) if detector else None,
        )

    def start_run(self, started: Started) -> int:
        with self._db:
            return self._db.execute(
                "INSERT INTO runs (started_at, battery_start) VALUES (?, ?)", (started.at, started.battery)
            ).lastrowid

    def set_rooms(self, run_id: int, segment_ids: Sequence[str], source: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE runs SET rooms_requested = ?, rooms_source = ? WHERE id = ?",
                (json.dumps(segment_ids), source, run_id),
            )

    def save_open_run(self, run_id: int, detector: dict, last_seen: int, area_cm2: int | None) -> None:
        with self._db:
            self._db.execute(
                "UPDATE runs SET detector = ?, last_seen = ?, area_cm2 = coalesce(?, area_cm2) WHERE id = ?",
                (json.dumps(detector), last_seen, area_cm2, run_id),
            )

    def end_run(self, run_id: int, ended: Ended, area_cm2: int | None = None) -> None:
        with self._db:
            updated = self._db.execute(
                """
                UPDATE runs SET ended_at = ?, result = ?, message = ?, battery_end = ?,
                    area_cm2 = coalesce(?, area_cm2), detector = NULL, last_seen = NULL
                WHERE id = ? AND ended_at IS NULL
                """,
                (ended.at, ended.result, ended.message, ended.battery, area_cm2, run_id),
            )
            if not updated.rowcount:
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

    def last_map(self) -> dict | None:
        """The map of the newest run that has one, as stored: without its nonce and path."""
        row = self._db.execute("SELECT data FROM runs JOIN maps ON maps.id = map_id ORDER BY runs.id DESC").fetchone()

        return _unpack(row[0]) if row else None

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
            # The map it replaced.
            self._db.execute("DELETE FROM maps WHERE id NOT IN (SELECT map_id FROM runs WHERE map_id IS NOT NULL)")

    def runs_without_coverage(self, width: int) -> list[int]:
        """The finished runs whose coverage is missing or was worked out for another cleaning width."""
        rows = self._db.execute(
            """
            SELECT id FROM runs
            WHERE result = 'finished' AND map_id IS NOT NULL AND coverage_width IS NOT ? ORDER BY id
            """,
            (width,),
        )

        return [run_id for (run_id,) in rows]

    def stored_run(self, run_id: int) -> StoredRun:
        rooms, data = self._db.execute(
            "SELECT rooms_requested, data FROM runs JOIN maps ON maps.id = map_id WHERE runs.id = ?", (run_id,)
        ).fetchone()
        strands: dict[int, list[int]] = {}
        for strand, points in self._db.execute(
            "SELECT strand, points FROM path_pieces WHERE run_id = ? ORDER BY seq", (run_id,)
        ):
            strands.setdefault(strand, []).extend(json.loads(points))

        return StoredRun(_unpack(data), list(strands.values()), json.loads(rooms) if rooms else None)

    def set_coverage(self, run_id: int, width: int, rooms: Sequence[RoomSpots]) -> None:
        with self._db:
            self._db.execute("DELETE FROM run_rooms WHERE run_id = ?", (run_id,))
            self._db.executemany(
                "INSERT INTO run_rooms (run_id, segment_id, name, spots) VALUES (?, ?, ?, ?)",
                [(run_id, room.segment_id, room.name, _pack_spots(room)) for room in rooms],
            )
            self._db.execute("UPDATE runs SET coverage_width = ? WHERE id = ?", (width, run_id))

    def room_runs(self, since: int) -> dict[str, list[RoomRun]]:
        """The runs that cleaned each room and ended at `since` or later, newest first, by segment id."""
        rooms: dict[str, list[RoomRun]] = {}

        for run_id, ended_at, vendor_map_id, segment_id, name, spots in self._db.execute(
            """
            SELECT runs.id, ended_at, vendor_map_id, segment_id, name, spots
            FROM run_rooms JOIN runs ON runs.id = run_id JOIN maps ON maps.id = map_id
            WHERE ended_at >= ? ORDER BY ended_at DESC, runs.id DESC
            """,
            (since,),
        ):
            sets = {answer: _spots(pairs) for answer, pairs in _unpack(spots).items()}
            rooms.setdefault(segment_id, []).append(
                RoomRun(run_id, ended_at, vendor_map_id, RoomSpots(segment_id, name, **sets))
            )

        return rooms

    def last_run(self) -> tuple[int, str] | None:
        """The id and the result of the newest run that has ended."""
        return self._db.execute(
            "SELECT id, result FROM runs WHERE ended_at IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def last_cleaned(self, vendor_map_id: int | None) -> dict[str, int]:
        """When the last run that cleaned each room of a map ended, by segment id."""
        return dict(
            self._db.execute(
                """
                SELECT segment_id, max(ended_at)
                FROM run_rooms JOIN runs ON runs.id = run_id JOIN maps ON maps.id = map_id
                WHERE vendor_map_id IS ? GROUP BY segment_id
                """,
                (vendor_map_id,),
            )
        )

    def announced_rooms(self) -> frozenset[str]:
        return frozenset(row[0] for row in self._db.execute("SELECT segment_id FROM announced_rooms"))

    def set_announced_rooms(self, segment_ids: Iterable[str]) -> None:
        with self._db:
            self._db.execute("DELETE FROM announced_rooms")
            self._db.executemany("INSERT INTO announced_rooms VALUES (?)", [(room,) for room in segment_ids])


def _pack(value: object) -> bytes:
    return zlib.compress(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _unpack(data: bytes) -> dict:
    return json.loads(zlib.decompress(data))


def _pack_spots(room: RoomSpots) -> bytes:
    return _pack({"reached": sorted(room.reached), "near": sorted(room.near), "missed": sorted(room.missed)})


def _spots(pairs: list[list[int]]) -> Spots:
    return frozenset((x, y) for x, y in pairs)
