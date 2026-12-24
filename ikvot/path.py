"""Turns the whole path Valetudo sends with every map into the piece that is new since the last one."""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Piece:
    # Goes up when the firmware drops its path and starts another one within the same run.
    strand: int
    points: tuple[int, ...] = field(repr=False)


class PathTracker:
    """Follows the path of one run. After a restart it starts from the last strand the store holds."""

    def __init__(self, strand: int = 0, points: tuple[int, ...] = ()) -> None:
        self._strand = strand
        self._points = points

    def add(self, points: tuple[int, ...]) -> Piece | None:
        """The new piece, or None when the path has not changed."""
        if points == self._points:
            return None

        known = len(self._points)

        if points[:known] != self._points:
            self._strand += 1
            known = 0

        self._points = points

        return Piece(self._strand, points[known:])
