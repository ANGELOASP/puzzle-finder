"""A comparação de um lote de fotos é guardada e serve às próximas buscas, até o mapa ou as confirmações mudarem demais."""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np
import pytest

import main
from test_grid_engine import COLS, ROWS, puzzle

MAP = "0" * (COLS * ROWS)


@pytest.fixture
def search(monkeypatch):
    art, pieces, cells, _ = puzzle()
    photo = SimpleNamespace(key="foto", original_size=(10, 10), on_paper=False, white_ref=True, pieces=len(pieces), image=art)
    photos = [photo]
    monkeypatch.setattr(main, "segment_tables", lambda *a, **k: (photos, pieces))
    monkeypatch.setattr(main, "piece_location", lambda photos, p: (p["bbox"], p["centroid"]))
    monkeypatch.setattr(main, "_fits", type(main._fits)())
    monkeypatch.setattr(main, "_grids", type(main._grids)())
    box = cv2.imencode(".png", art)[1].tobytes()

    def run(cell, scan_map=MAP, pairs=None, art_key="arte", annotate=False):
        return main.process_find_cell([], box, COLS, ROWS, *cell, 5, annotate, None, scan_map, None, pairs, art_key)

    run.photo, run.box, run.cells = photo, box, cells
    return run


def pair(i):
    return {"col": i % COLS, "row": i // COLS, "rotation": 0,
            "desc": (np.full((16, 16, 3), 128, np.float32), np.ones((16, 16), np.float32))}


def test_other_cells_reuse_the_comparison_with_the_same_answer(search):
    assert not search(search.cells[0])["timing"]["fit_reused"]
    for cell in search.cells[1::7]:
        again = search(cell)
        fresh = search(cell, art_key=None)
        assert again["timing"]["fit_reused"] and not fresh["timing"]["fit_reused"]
        assert again["candidates"] == fresh["candidates"]


def test_locating_all_pieces_prepares_the_single_search(search):
    main.process_locate_pieces([], search.box, COLS, ROWS, MAP, None, 5, [], "arte")
    assert search(search.cells[3])["timing"]["fit_reused"]


def test_other_photos_art_or_marked_photo_are_compared_again(search):
    search(search.cells[0])
    assert not search(search.cells[0], art_key="outra")["timing"]["fit_reused"]
    assert not search(search.cells[0], annotate=True)["timing"]["fit_reused"]
    search.photo.key = "outra foto"
    assert not search(search.cells[0])["timing"]["fit_reused"]


def test_too_many_changes_or_forgotten_colors_compare_again():
    main._fits.clear()
    table = SimpleNamespace(nbytes=1)
    key, n = ("arte",), main.FIT_MAX_CHANGES
    main.store_fit(key, table, MAP, [pair(i) for i in range(3)], 3, True)
    changed = lambda k: "1" * k + MAP[k:]
    assert main.stored_fit(key, changed(n), [pair(i) for i in range(4)])
    assert main.stored_fit(key, changed(n + 1), [pair(i) for i in range(4)]) is None
    assert main.stored_fit(key, MAP, [pair(i) for i in range(4 + n)]) is None
    assert main.stored_fit(key, MAP, []) is None
    assert main.stored_fit(None, MAP, []) is None
    main._fits.clear()


def test_store_respects_the_memory_limit(monkeypatch):
    main._fits.clear()
    monkeypatch.setattr(main, "FIT_CACHE_MB", 1.0)
    for i in range(4):
        main.store_fit((i,), SimpleNamespace(nbytes=400_000), MAP, [], 0, True)
    assert list(main._fits) == [(2,), (3,)]
    main.store_fit((9,), SimpleNamespace(nbytes=2_000_000), MAP, [], 0, True)
    assert (9,) not in main._fits
    main._fits.clear()


def test_photos_that_could_not_measure_the_grid_are_not_tried_again(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "_grids", type(main._grids)())
    monkeypatch.setattr(main.grid_engine, "align_grid", lambda *a: calls.append(1))
    for keys in (["a"], ["a"], ["b"], ["a"], ["b"]):
        main.aligned_art(None, "arte", COLS, ROWS, [], None, keys)
    assert len(calls) == 2


def test_confirmed_cells_are_read_from_the_form():
    assert main.parse_placed("0:90,29:270,30:0,x:90,3:45,-1:0,5", COLS, ROWS) == {0: 90, 29: 270}
    assert main.parse_placed(None, COLS, ROWS) == {}


def test_checked_grid_is_not_measured_again(monkeypatch):
    calls = []
    grid = {"corners": [[0, 0], [1, 0], [1, 1], [0, 1]], "moved": False, "sure": True, "pieces": 20}
    monkeypatch.setattr(main.grid_engine, "align_grid", lambda *a: calls.append(1) or grid)
    main._grids.clear()
    # a 1ª busca mede e avisa o app; com o aviso de volta, as próximas (mesmo depois de um reinício) não medem
    assert main.aligned_art("arte", "k", COLS, ROWS, [], None, ["a"]) == ("arte", None, True)
    main._grids.clear()
    assert main.aligned_art("arte", "k", COLS, ROWS, [], None, ["b"], checked=True) == ("arte", None, True)
    assert len(calls) == 1
    grid["sure"] = False  # numeração no palpite: continua sendo medida
    assert main.aligned_art("arte", "k2", COLS, ROWS, [], None, ["a"])[2] is False
    main._grids.clear()


def test_prepare_gives_way_to_other_searches():
    inside = []
    main.JOB_QUEUE.run("busca", lambda: inside.append(main.JOB_QUEUE.busy()))
    assert inside == [True] and not main.JOB_QUEUE.busy()


def test_prepared_photos_give_the_same_answers_without_comparing_again(search):
    located = lambda key: main.process_locate_pieces([], search.box, COLS, ROWS, MAP, None, 5, [], key)
    ready = main.process_prepare([], search.box, COLS, ROWS, MAP, None, [], "arte", {}, False)
    assert ready["photos"][0]["key"] == "foto" and not ready["timing"]["fit_reused"]
    for cell in search.cells[::9]:
        fast = search(cell)
        assert fast["timing"]["fit_reused"] and fast["candidates"] == search(cell, art_key=None)["candidates"]
    fast, slow = located("arte"), located(None)
    assert fast["timing"]["fit_reused"] and not slow["timing"]["fit_reused"] and fast["pieces"] == slow["pieces"]


def test_every_answer_tells_when_the_server_started():
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    answers = [client.get(path, headers={"Origin": "https://app"}) for path in ("/healthz", "/api/queue/x", "/nada")]
    assert {r.headers["X-Server-Start"] for r in answers} == {main.SERVER_START}
    assert all("X-Server-Start" in r.headers["access-control-expose-headers"] for r in answers)
