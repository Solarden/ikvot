from ikvot.path import PathTracker, Piece
from tests.maps import path


def test_the_pieces_of_a_growing_path_join_into_the_whole_path():
    tracker, whole = PathTracker(), tuple(path(3))

    pieces = [tracker.add(whole[:end]) for end in (2, 80, 400, len(whole))]

    assert [len(piece.points) for piece in pieces] == [2, 78, 320, len(whole) - 400]
    assert {piece.strand for piece in pieces} == {0}
    assert sum((piece.points for piece in pieces), ()) == whole


def test_an_unchanged_path_gives_no_piece():
    tracker = PathTracker()

    assert tracker.add((1, 2, 3, 4)) == Piece(0, (1, 2, 3, 4))
    assert tracker.add((1, 2, 3, 4)) is None
    assert tracker.add((1, 2, 3, 4, 5, 6)) == Piece(0, (5, 6))


def test_a_shorter_path_starts_a_new_strand_that_then_grows():
    tracker = PathTracker()
    tracker.add((1, 2, 3, 4))

    assert tracker.add((1, 2)) == Piece(1, (1, 2))
    assert tracker.add((1, 2, 9, 9)) == Piece(1, (9, 9))


def test_a_longer_path_with_another_beginning_starts_a_new_strand():
    tracker = PathTracker()
    tracker.add((1, 2, 3, 4))

    assert tracker.add((1, 2, 3, 5, 6, 7)) == Piece(1, (1, 2, 3, 5, 6, 7))


def test_a_tracker_loaded_after_a_restart_goes_on_without_repeating_points():
    tracker = PathTracker(strand=2, points=(1, 2, 3, 4))

    assert tracker.add((1, 2, 3, 4)) is None
    assert tracker.add((1, 2, 3, 4, 5, 6)) == Piece(2, (5, 6))
    assert tracker.add((7, 8)) == Piece(3, (7, 8))


def test_the_repr_of_a_piece_leaves_out_the_points():
    assert repr(Piece(1, (4711, 4712))) == "Piece(strand=1)"
