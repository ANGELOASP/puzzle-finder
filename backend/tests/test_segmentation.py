"""Separação das peças: atalhos rápidos com o mesmo resultado e o que o cache guarda de cada peça."""
import os
import pickle
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

import grid_engine
import paper
import piece_cache
import puzzle_engine


def table_photo(rows=4, cols=5, side=110):
    """Papel cinza-claro com um gradiente de luz e peças coloridas, cada uma com uma aba."""
    rng = np.random.default_rng(1)
    h, w = rows * 220 + 80, cols * 220 + 80
    img = np.full((h, w, 3), 205, np.float32) + np.linspace(-12, 12, w, dtype=np.float32)[None, :, None]
    centers = []
    for r in range(rows):
        for c in range(cols):
            x, y = 90 + c * 220, 90 + r * 220
            color = rng.integers(20, 150, 3).tolist()
            cv2.rectangle(img, (x, y), (x + side, y + side), color, -1)
            cv2.circle(img, (x + side // 2, y + side + 14), 20, color, -1)
            centers.append((x + side / 2, y + side / 2))
    img += rng.normal(0, 2, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8), centers


def test_every_piece_is_found_with_its_shape():
    img, centers = table_photo()
    pieces = puzzle_engine.PuzzleEngine().segment_table_pieces(img)
    assert len(pieces) == len(centers)
    for x, y in centers:
        p = min(pieces, key=lambda p: abs(p["centroid"][0] - x) + abs(p["centroid"][1] - y))
        assert abs(p["centroid"][0] - x) < 6 and abs(p["centroid"][1] - y) < 14
        assert 0.93 < p["area"] / (110 * 110 + 20 * 20 * np.pi * 0.8) < 1.07


def test_wide_blur_matches_the_full_one():
    img = cv2.resize(np.random.default_rng(0).uniform(0, 255, (9, 12, 3)).astype(np.float32), (500, 375))
    for sigma in (3.0, 15.0, 60.0):
        diff = np.abs(puzzle_engine._wide_blur(img, sigma) - cv2.GaussianBlur(img, (0, 0), sigma))
        assert diff.mean() < 0.5 and diff.max() < 3


def test_channel_medians_match_numpy():
    rng = np.random.default_rng(3)
    for shape in ((40, 51, 3), (41, 51, 3)):
        img, mask = rng.integers(0, 256, shape, np.uint8), np.ones(shape[:2], np.uint8)
        assert (paper._channel_medians(img, mask) == np.median(img.reshape(-1, 3), axis=0)).all()


def photo_with_pieces():
    img, _ = table_photo(2, 3)
    photo = paper.TablePhoto(img)
    photo.white_ref, photo.key = True, "foto"
    pieces = puzzle_engine.PuzzleEngine().segment_table_pieces(photo.image)
    photo.pieces = len(pieces)
    return photo, pieces


def test_cache_keeps_only_the_upright_cut():
    photo, pieces = photo_with_pieces()
    pieces[1]["upright"] = pieces[1]["upright_mask"] = None  # não deu para endireitar: fica o recorte original
    _, back = piece_cache.unpack(piece_cache.from_safe(piece_cache.to_safe(piece_cache.pack(photo, pieces, "foto"))))
    assert "crop" not in back[0] and "mask" not in back[0]
    assert "crop" in back[1] and (back[1]["mask"] == pieces[1]["mask"]).all()
    assert (back[0]["upright_mask"] == pieces[0]["upright_mask"]).all()
    assert np.abs(back[0]["upright"].astype(int) - pieces[0]["upright"]).mean() < 3
    assert grid_engine.color_normalizer(back, table_photo()[0], 5, 4) is not None


def test_photos_saved_before_still_open():
    # Fotos guardadas no banco pela versão anterior: WebP e com o recorte original
    photo, pieces = photo_with_pieces()
    meta, items = pickle.loads(piece_cache.pack(photo, pieces, "foto"))
    for d, p in zip(items, pieces):
        d["crop"] = ("img", cv2.imencode(".webp", p["crop"], [cv2.IMWRITE_WEBP_QUALITY, 90])[1].tobytes())
        d["upright"] = ("img", cv2.imencode(".webp", p["upright"], [cv2.IMWRITE_WEBP_QUALITY, 90])[1].tobytes())
        d["mask"] = ("png", cv2.imencode(".png", p["mask"])[1].tobytes())
    _, back = piece_cache.unpack(pickle.dumps((meta, items)))
    assert back[0]["upright"].shape == pieces[0]["upright"].shape and "crop" in back[0]
    assert grid_engine.color_normalizer(back, table_photo()[0], 5, 4) is not None
