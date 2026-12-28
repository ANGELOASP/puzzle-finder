"""Busca peça ↔ célula em um quebra-cabeça pequeno desenhado aqui mesmo, com luz diferente da arte."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

import grid_engine

COLS, ROWS, SIDE, PAD = 6, 5, 60, 20


def puzzle(smooth=False):
    """(arte, peças, célula de cada peça, giro que a põe no lugar). `smooth`: só um degradê, sem desenho nenhum."""
    rng = np.random.default_rng(3)
    if smooth:
        y, x = np.mgrid[0:ROWS * SIDE, 0:COLS * SIDE].astype(np.float32)
        art = np.dstack([110 + x * 0.3, 90 + y * 0.35, 200 - x * 0.2 - y * 0.1])
    else:
        art = cv2.resize(rng.integers(30, 220, (ROWS * 2, COLS * 2, 3)).astype(np.float32), (COLS * SIDE, ROWS * SIDE),
                         interpolation=cv2.INTER_CUBIC)
    art = np.clip(art, 0, 255).astype(np.uint8)
    pieces, cells, turns = [], [], []
    for r in range(ROWS):
        for c in range(COLS):
            img = np.full((SIDE + 2 * PAD, SIDE + 2 * PAD, 3), 235, np.uint8)
            mask = np.zeros(img.shape[:2], np.uint8)
            img[PAD:-PAD, PAD:-PAD] = np.clip(art[r * SIDE:(r + 1) * SIDE, c * SIDE:(c + 1) * SIDE] * [0.8, 0.9, 0.95], 0, 255)
            mask[PAD:-PAD, PAD:-PAD] = 255
            k = int(rng.integers(4))
            img, mask = np.rot90(img, k).copy(), np.rot90(mask, k).copy()  # anti-horário: girar k × 90° no horário desfaz
            pieces.append({"crop": img, "mask": mask, "upright": img, "upright_mask": mask, "photo": 0,
                           "bbox": (0, 0, 1, 1), "centroid": (c * 100, r * 100)})
            cells.append((c, r))
            turns.append(k * 90)
    return art, pieces, cells, turns


def ignore_borders(monkeypatch):
    # As peças do teste são quadrados sem abas: todos os lados parecem retos
    monkeypatch.setattr(grid_engine, "piece_flats", lambda mask: frozenset())
    monkeypatch.setattr(grid_engine, "expected_flats", lambda *a: frozenset())


def test_finds_piece_and_rotation(monkeypatch):
    ignore_borders(monkeypatch)
    art, pieces, cells, turns = puzzle()
    tf = grid_engine.color_normalizer(pieces, art, COLS, ROWS)
    for i in range(0, len(cells), 4):
        ranked = grid_engine.match_cell(art, COLS, ROWS, *cells[i], pieces, color_tf=tf)
        assert ranked[0]["piece"] is pieces[i]
        assert ranked[0]["rotation"] == turns[i]


def test_smooth_art_is_told_apart_by_color(monkeypatch):
    """Céu/fundo: sem desenho, a busca antiga não distinguia as peças (e podia dar nota infinita)."""
    ignore_borders(monkeypatch)
    art, pieces, cells, _ = puzzle(smooth=True)
    tf = grid_engine.color_normalizer(pieces, art, COLS, ROWS)
    located = grid_engine.locate_pieces(art, COLS, ROWS, pieces, color_tf=tf)
    hits = sum((found[0]["col"], found[0]["row"]) == cell for found, cell in zip(located, cells))
    assert hits >= 0.8 * len(cells)


def test_scores_are_finite_and_missing_map_limits_cells():
    art, pieces, cells, _ = puzzle()
    flat = np.full_like(art, 120)
    ranked = grid_engine.match_cell(flat, COLS, ROWS, 2, 2, pieces[:3], top_k=10)
    assert len(ranked) == 3 and all(0 <= r["score"] <= 1 for r in ranked)
    scan = "".join("0" if c == 1 else "1" for r in range(ROWS) for c in range(COLS))
    for found in grid_engine.locate_pieces(art, COLS, ROWS, pieces[:5], scan_map=scan):
        assert all(f["col"] == 1 for f in found)


def test_piece_without_silhouette_is_skipped():
    art, pieces, _, _ = puzzle()
    broken = {**pieces[0], "upright": None, "upright_mask": None}
    assert grid_engine.match_cell(art, COLS, ROWS, 0, 0, [broken]) == []
    assert grid_engine.locate_pieces(art, COLS, ROWS, [broken, pieces[1]])[0] is None


def big_puzzle():
    """Quebra-cabeça de 16 × 12 com desenho em toda parte (o bastante para medir a grade)."""
    rng = np.random.default_rng(5)
    cols, rows, side = 16, 12, 48
    art = cv2.resize(rng.integers(20, 235, (rows * 3, cols * 3, 3)).astype(np.float32), (cols * side, rows * side),
                     interpolation=cv2.INTER_CUBIC)
    art = np.clip(art, 0, 255).astype(np.uint8)
    pieces, cells = [], []
    for r in range(1, rows - 1, 2):
        for c in range(1, cols - 1):
            img = np.full((side + 2 * PAD, side + 2 * PAD, 3), 235, np.uint8)
            mask = np.zeros(img.shape[:2], np.uint8)
            img[PAD:-PAD, PAD:-PAD] = art[r * side:(r + 1) * side, c * side:(c + 1) * side]
            mask[PAD:-PAD, PAD:-PAD] = 255
            pieces.append({"crop": img, "mask": mask, "upright": img, "upright_mask": mask, "photo": 0,
                           "bbox": (0, 0, 1, 1), "centroid": (c * 100, r * 100)})
            cells.append((c, r))
    return art, cols, rows, pieces, cells


def test_grid_is_measured_from_the_pieces(monkeypatch):
    """A foto da caixa corta a beirada da arte: a grade marcada nos cantos da foto não é a das peças."""
    ignore_borders(monkeypatch)
    art, cols, rows, pieces, cells = big_puzzle()
    h, w = art.shape[:2]
    photo = cv2.resize(art[int(h * 0.02):int(h * 0.96), int(w * 0.03):int(w * 0.97)], (w, h))
    grid = grid_engine.align_grid(photo, cols, rows, pieces)
    assert grid and grid["moved"]
    want = [((x - 0.03) / 0.94, (y - 0.02) / 0.94) for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]
    assert np.abs((np.array(grid["corners"]) - want) * (cols, rows)).max() < 0.3
    fixed = grid_engine.warp_grid(photo, grid["corners"])
    found = grid_engine.locate_pieces(fixed, cols, rows, pieces)
    assert sum((f[0]["col"], f[0]["row"]) == cell for f, cell in zip(found, cells)) >= 0.95 * len(cells)


def test_right_grid_is_kept_and_wrong_art_measures_nothing(monkeypatch):
    ignore_borders(monkeypatch)
    art, cols, rows, pieces, _ = big_puzzle()
    grid = grid_engine.align_grid(art, cols, rows, pieces)
    assert grid and not grid["moved"]
    other = np.random.default_rng(9).integers(20, 235, (rows * 3, cols * 3, 3)).astype(np.float32)
    other = np.clip(cv2.resize(other, (art.shape[1], art.shape[0]), interpolation=cv2.INTER_CUBIC), 0, 255).astype(np.uint8)
    assert grid_engine.align_grid(other, cols, rows, pieces) is None


def shifted_photo():
    """Foto da caixa com a arte uma coluna fora do lugar: (foto, colunas, linhas, peças, casa e giro certos de cada uma)."""
    art, cols, rows, pieces, cells = big_puzzle()
    h, w = art.shape[:2]
    off = 0.8 / cols  # a grade marcada fica mais perto da numeração errada (0,2 coluna) que da certa (0,8)
    photo = grid_engine.warp_grid(art, [(x + off, y) for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))])
    inner = [i for i, (c, r) in enumerate(cells) if 2 < c < cols - 3 and 2 < r < rows - 3]
    rng = np.random.default_rng(7)
    turned, placed = [], {}
    for i in inner:
        k = int(rng.integers(4))
        up, mask = (np.rot90(pieces[i][name], k).copy() for name in ("upright", "upright_mask"))
        turned.append({**pieces[i], "crop": up, "mask": mask, "upright": up, "upright_mask": mask})
        placed[cells[i][1] * cols + cells[i][0]] = k * 90
    return photo, cols, rows, turned, placed


def test_confirmed_cells_tell_the_first_column(monkeypatch):
    ignore_borders(monkeypatch)
    photo, cols, rows, pieces, placed = shifted_photo()
    left = lambda grid: grid["corners"][0][0] * cols
    guess = grid_engine.align_grid(photo, cols, rows, pieces)  # sem as casas confirmadas, erra a coluna
    assert not guess["sure"] and abs(left(guess) - 0.2) < 0.3
    known = dict(list(placed.items())[::3])
    grid = grid_engine.align_grid(photo, cols, rows, pieces, placed=known)
    assert grid["sure"] and abs(left(grid) + 0.8) < 0.3


def test_guessed_numbering_does_not_move_a_map_with_confirmed_cells(monkeypatch):
    ignore_borders(monkeypatch)
    art, cols, rows, pieces, cells = big_puzzle()
    photo = grid_engine.warp_grid(art, [(x + 0.5 / cols, y) for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))])
    inner = [p for p, (c, r) in zip(pieces, cells) if 2 < c < cols - 3 and 2 < r < rows - 3]
    assert grid_engine.align_grid(photo, cols, rows, inner)["moved"]
    # casas confirmadas que nenhuma destas fotos mostra (giro impossível): não decidem nada
    assert grid_engine.align_grid(photo, cols, rows, inner, placed={i: -1 for i in range(20)}) is None


def test_far_photo_does_not_hide_the_sharp_one(monkeypatch):
    ignore_borders(monkeypatch)
    art, cols, rows, pieces, _ = big_puzzle()
    tiny = []
    for _ in range(4):
        for p in pieces:
            up, mask = (cv2.resize(p[k], None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA) for k in ("upright", "upright_mask"))
            tiny.append({**p, "upright": up, "upright_mask": mask, "photo": 1})
    order = grid_engine._sharpest_first(tiny + pieces)
    assert len(order) == len(pieces) and all(p["photo"] == 0 for p in order)
    assert grid_engine.align_grid(art, cols, rows, tiny + pieces)


def test_piece_measures_are_reused_only_for_the_same_mask(monkeypatch):
    _, _, _, pieces, _ = big_puzzle()
    piece, calls = dict(pieces[0]), []
    real = grid_engine.body_box
    monkeypatch.setattr(grid_engine, "body_box", lambda mask: calls.append(1) or real(mask))
    first = grid_engine._fit_piece(piece)
    assert grid_engine._fit_piece(piece) is first and len(calls) == 1
    smaller = {**piece, "upright_mask": cv2.erode(piece["upright_mask"], np.ones((9, 9), np.uint8))}
    assert grid_engine._fit_piece(smaller) is not first and len(calls) == 2
    assert grid_engine._body(smaller)[2] < grid_engine._body(piece)[2]


def test_side_shapes_of_a_piece_with_tab_and_blank():
    mask = np.zeros((140, 140), np.uint8)
    mask[40:100, 40:100] = 255
    cv2.circle(mask, (70, 32), 11, 255, -1)   # aba em cima
    cv2.circle(mask, (92, 70), 11, 0, -1)     # encaixe à direita
    assert grid_engine.side_shapes(mask) == {"top": "tab", "right": "blank", "bottom": "flat", "left": "flat"}
    assert grid_engine.side_shapes(np.rot90(mask, -1).copy()) == {"right": "tab", "bottom": "blank", "left": "flat", "top": "flat"}
