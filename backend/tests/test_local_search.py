import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import grid_engine as g
import local_search as ls


def table(scores):
    """FitTable de uma arte de 8 células em que a peça i tem, na célula 0, a distância `scores[i]` em cada giro."""
    dist = np.full((len(scores), 4, 8), 50.0, np.float32)
    dist[:, :, 0] = scores
    return g.FitTable(list(range(len(scores))), dist, np.full((len(scores), 4, 1), 255, np.uint8))


def test_outline_breaks_a_tie_between_pieces_the_art_cannot_tell_apart():
    pieces = [{"id": 0}, {"id": 1}]
    fit = table([[10, 40, 40, 40], [10.2, 40, 40, 40]])
    idx = g.missing_cells(8, 1)
    assert g.rank_cell(fit, idx, 0, pieces)[0]["piece"] is pieces[0]
    weights = ls.outline_weights(np.float32([[.60, .5, .5, .5], [.88, .5, .5, .5]]), turn=0)
    first, second = g.rank_cell(fit, idx, 0, pieces, outline=weights)
    assert first["piece"] is pieces[1] and first["shape_ok"]
    assert second["shape_ok"] is False


def test_outline_turns_from_the_photo_to_the_art():
    ious = np.float32([[.9, .5, .5, .5]])            # encaixa sem girar, na foto
    assert ls.outline_weights(ious, turn=90)[0].argmax() == 1
    assert ls.outline_weights(ious, turn=270)[0].argmax() == 3
    assert (ls.outline_weights(ious)[0] == 1).all()  # giro da foto desconhecido: não escolhe o giro da peça


def test_badly_measured_outline_has_no_say():
    assert ls.outline_weights(np.float32([[.6, .5, .4, .3]]), turn=0) is None
    assert ls.outline_weights(np.zeros((0, 4), np.float32)) is None
    assert ls.outline_weights(np.float32([[.9, 0, 0, 0]]), turn=0).min() >= ls.OUTLINE_FLOOR - 1e-6
