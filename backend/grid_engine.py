"""
Mapa por grade: com colunas × linhas conhecidas, cada peça tem posição exata na arte.

O frontend endireita (perspectiva) as fotos com os 4 cantos marcados pelo usuário e envia:
  - box_rect: a arte da caixa já retificada, exatamente cols × rows células;
  - board_rect: o tabuleiro retificado com uma faixa extra de `margin` células em volta
    (a mesa/feltro ao redor), usada para aprender a cor do fundo vazio.
"""
import base64

import cv2
import numpy as np

# Tamanho (px) da célula usado no escaneamento: pequeno basta e deixa 2000 células rápidas
SCAN_CELL = 24
# Margem da célula ignorada no escaneamento (abas/encaixes das vizinhas)
SCAN_INSET = 0.2
# Deslocamentos (fração da célula) testados para tolerar cantos marcados com pouca precisão
SCAN_OFFSETS = (-0.15, 0.0, 0.15)
# Célula com confiança abaixo disso adota a maioria das vizinhas
SCAN_SMOOTH_BELOW = 0.25
SCAN_KEEP_ISOLATED = 0.95
# Sementes do auto-treino: desenho que bate com a arte (montada) e vazio contínuo ao toque (fundo)
ART_SEED_NCC = 0.75
ART_SEED_MIN_TEXTURE = 6.0
MAT_SEED_MAX_NCC = 0.55
MAT_FLOOD_STEP = 12.0      # diferença de cor máxima entre duas células vazias vizinhas
MAT_FLOOD_FROM_TAP = 50.0  # ... e em relação ao ponto tocado
# Sem sementes suficientes, decisão fixa (logit): cor mais perto da arte que do fundo + correlação
COLOR_WEIGHT = 2.0
NCC_WEIGHT = 4.0
NCC_NEUTRAL = 0.45

# Confiança da busca por célula ("achei" em verde). Calibrada no bench sintético com a peça PRESENTE e AUSENTE da foto
# (no uso real a foto tem só parte das peças): 0,75 e margem 0,12 sobre a 2ª deram 5 erros em 1291 respostas com
# confiança e 2% de falsos "achei" com a peça ausente. O app repete a margem ao juntar lotes (search.js)
MIN_CELL_SCORE = 0.75
MIN_CELL_MARGIN = 0.12

SIDES = ("top", "right", "bottom", "left")
# Formato dos lados (fração do lado do corpo): faixa do meio (aba/encaixe), faixa perto dos cantos
# (corpo) e diferença mínima entre as duas para contar como aba ou encaixe (≈ 0,25 numa peça comum)
SIDE_MID_BAND = 0.15
SIDE_CORNER_BAND = (0.28, 0.40)
SIDE_SHAPE_MIN = 0.10
# Buraco no tabuleiro: célula reamostrada para HOLE_CELL px; tolerância mínima de cor do vazio;
# quanto (fração da célula) o buraco pode passar da linha da célula perto dos cantos antes de "vazar"
HOLE_CELL = 48
HOLE_MIN_TOL = 10.0
HOLE_LEAK = 0.2
# Peso de cada lado da peça que não bate com o buraco (filtro suave)
HOLE_MISMATCH = 0.85
# ... contando no máximo estes lados: 3-4 lados "errados" costumam ser a peça endireitada errado, não outra peça
HOLE_MAX_MISMATCHES = 2
OUTLINE_OK = 0.5              # peso do contorno abaixo do qual a peça aparece como "não bate com o buraco"


def _block_means(lab, x0, y0, w, h, blocks=3):
    patch = lab[int(y0):int(y0 + h), int(x0):int(x0 + w)]
    if patch.shape[0] < blocks or patch.shape[1] < blocks:
        return None
    return cv2.resize(patch, (blocks, blocks), interpolation=cv2.INTER_AREA).reshape(-1, 3)


def _lab(img_bgr):
    return cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)


def scan_board(box_rect, board_rect, cols, rows, margin, mat_points=None):
    """
    Classifica cada célula do tabuleiro como montada ou vazia.
    `mat_points`: pontos (x, y normalizados no board_rect) que o usuário tocou numa área vazia
    (feltro/madeira) — a referência mais confiável do fundo.
    Retorna dict(placed: rows×cols de bool, confidence: matriz 0..1, mat_found: bool).

    Cada foto se calibra sozinha: células cujo DESENHO bate com a arte (correlação, que não liga
    para luz nem para o tom da foto) e a área vazia contínua ao toque viram exemplos; um
    classificador linear treinado nesses exemplos decide o resto (arte lisa, madeira de outro tom).
    """
    bh, bw = board_rect.shape[:2]
    cwi, chi = bw / (cols + 2 * margin), bh / (rows + 2 * margin)
    cw = SCAN_CELL
    ch = max(8, int(round(SCAN_CELL * chi / cwi)))
    bsize = (int(round((cols + 2 * margin) * cw)), int(round((rows + 2 * margin) * ch)))
    raw = cv2.resize(board_rect, bsize, interpolation=cv2.INTER_AREA)
    board = cv2.GaussianBlur(_lab(raw), (0, 0), 1.0)
    box = cv2.GaussianBlur(_lab(cv2.copyMakeBorder(cv2.resize(box_rect, (cols * cw, rows * ch), interpolation=cv2.INTER_AREA),
                                                   ch, ch, cw, cw, cv2.BORDER_REPLICATE)), (0, 0), 1.0)
    mpx, mpy = margin * cw, margin * ch
    iw = 3 * max(1, int(round(cw * (1 - 2 * SCAN_INSET) / 3)))
    ih = 3 * max(1, int(round(ch * (1 - 2 * SCAN_INSET) / 3)))
    n_off = len(SCAN_OFFSETS) ** 2

    # 1. Miolo de cada célula no tabuleiro e na arte (com pequenos deslocamentos)
    bp = np.zeros((rows, cols, ih, iw, 3), np.float32)
    xp = np.zeros((rows, cols, n_off, ih, iw, 3), np.float32)
    for r in range(rows):
        for c in range(cols):
            x, y = int(mpx + (c + SCAN_INSET) * cw), int(mpy + (r + SCAN_INSET) * ch)
            bp[r, c] = board[y:y + ih, x:x + iw]
            k = 0
            for oy in SCAN_OFFSETS:
                for ox in SCAN_OFFSETS:
                    X, Y = int(cw + (c + SCAN_INSET + ox) * cw), int(ch + (r + SCAN_INSET + oy) * ch)
                    xp[r, c, k] = box[Y:Y + ih, X:X + iw]
                    k += 1

    # 2. Correlação do desenho (melhor deslocamento) e descritores de cor
    a = bp - bp.mean((2, 3), keepdims=True)
    bx = xp - xp.mean((3, 4), keepdims=True)
    num = (a[:, :, None] * bx).sum((3, 4, 5))
    den = np.sqrt((a ** 2).sum((2, 3, 4))[:, :, None] * (bx ** 2).sum((3, 4, 5))) + 1e-6
    ncc_all = num / den
    best = ncc_all.argmax(-1)
    ncc = ncc_all.max(-1)
    b_mean, b_std = bp.mean((2, 3)), bp.std((2, 3)).mean(-1)
    art_tex = xp[:, :, n_off // 2].std((2, 3)).mean(-1)
    b_blocks = bp.reshape(rows, cols, 3, ih // 3, 3, iw // 3, 3).mean((3, 5)).reshape(rows, cols, 9, 3)
    x_blocks = xp.reshape(rows, cols, n_off, 3, ih // 3, 3, iw // 3, 3).mean((4, 6)).reshape(rows, cols, n_off, 9, 3)
    valid = raw.reshape(-1, 3).max(1).reshape(raw.shape[:2]) > 12

    # Luminância pesa menos: a luz da foto do tabuleiro varia mais que a cor
    weights = np.array([0.5, 1.0, 1.0], np.float32)

    def cdist(u, v):
        return np.sqrt((((u - v) * weights) ** 2).sum(-1))

    # 3. Fundo vazio: toque do usuário (inundando as vazias vizinhas de cor parecida) ou faixa em volta
    mat_seed = np.zeros((rows, cols), bool)
    mat_ref = []
    for (px, py) in (mat_points or []):
        c, r = int(px * (cols + 2 * margin) - margin), int(py * (rows + 2 * margin) - margin)
        if 0 <= r < rows and 0 <= c < cols:
            mat_seed[r, c] = True
            mat_ref.append(b_mean[r, c])
        else:
            X, Y = int(px * bsize[0]), int(py * bsize[1])
            patch = board[max(0, Y - ch // 2):Y + ch // 2 + 1, max(0, X - cw // 2):X + cw // 2 + 1].reshape(-1, 3)
            if len(patch):
                mat_ref.append(np.median(patch, 0))
    if not mat_ref:
        ring = np.ones(board.shape[:2], bool)
        ring[int(mpy):int(mpy + rows * ch), int(mpx):int(mpx + cols * cw)] = False
        ring_px = board[ring & valid]
        if ring_px.shape[0] > 50:
            mat_ref.append(np.median(ring_px, 0))
    if mat_ref:
        ref = np.array(mat_ref, np.float32)
        near_ref = cdist(b_mean[:, :, None], ref[None, None]).min(-1) < MAT_FLOOD_FROM_TAP
        if not mat_seed.any():  # sem toque dentro da grade: começa pelas células mais parecidas com a faixa
            start = near_ref & (ncc < MAT_SEED_MAX_NCC) & (cdist(b_mean[:, :, None], ref[None, None]).min(-1) < MAT_FLOOD_FROM_TAP / 3)
            mat_seed |= start
        mat_seed = _flood(mat_seed, b_mean, near_ref & (ncc < MAT_SEED_MAX_NCC), cdist)
    else:
        # Foto cortada rente e sem toque: o vazio é o grupo de cor coerente das células sem desenho da arte
        low = ncc < np.percentile(ncc, 20)
        if low.sum() >= 10:
            m0 = np.median(b_mean[low], 0)
            mat_seed = low & (cdist(b_mean, m0) < MAT_FLOOD_FROM_TAP / 2)
    mat_found = bool(mat_seed.sum() >= 5)

    # 4. Montadas certas: o desenho bate com a arte numa célula com textura
    art_seed = (ncc > ART_SEED_NCC) & (art_tex > ART_SEED_MIN_TEXTURE) & ~mat_seed

    # 5. Tom/luz da arte ajustados ao tabuleiro (linear por canal) só com as montadas certas
    gain, bias = np.ones(3, np.float32), np.zeros(3, np.float32)
    if art_seed.sum() >= 12:
        idx = np.argwhere(art_seed)
        src = x_blocks[idx[:, 0], idx[:, 1], best[art_seed]].reshape(-1, 3)
        dst = b_blocks[art_seed].reshape(-1, 3)
        for chn in range(3):
            A = np.stack([src[:, chn], np.ones(len(src))], 1)
            (g, b0), *_ = np.linalg.lstsq(A, dst[:, chn], rcond=None)
            if 0.3 < g < 3.0:
                gain[chn], bias[chn] = g, b0
    d_art = cdist(b_blocks[:, :, None], x_blocks * gain + bias).mean(-1).min(-1)
    if mat_found:
        seeds = b_mean[mat_seed]
        d_mat = np.full((rows, cols), np.inf, np.float32)
        for i in range(0, len(seeds), 256):  # vizinho mais próximo entre os exemplos de fundo
            d_mat = np.minimum(d_mat, cdist(b_mean[:, :, None], seeds[None, None, i:i + 256]).min(-1))
    else:
        d_mat = np.full((rows, cols), 40.0, np.float32)

    # 6. Classificador treinado nas sementes desta foto
    feats = np.stack([ncc, np.log1p(d_art), np.log1p(d_mat), np.log1p(b_std),
                      np.log1p(d_mat) - np.log1p(d_art)], -1).reshape(-1, 5)
    if mat_seed.sum() >= 5 and art_seed.sum() >= 5:
        logit = _fit_logit(feats, art_seed.ravel(), mat_seed.ravel()).reshape(rows, cols)
    else:
        logit = COLOR_WEIGHT * (np.log1p(d_mat) - np.log1p(d_art)) + NCC_WEIGHT * (ncc - NCC_NEUTRAL)
    prob = 1 / (1 + np.exp(-logit))
    prob = np.where(art_seed, np.maximum(prob, 0.9), prob)
    prob = np.where(mat_seed, np.minimum(prob, 0.1), prob)
    placed = prob > 0.5
    confidence = np.abs(prob - 0.5) * 2

    # 7. Células duvidosas seguem a maioria das 8 vizinhas; "montada" ilhada no vazio (7+ vizinhas
    # vazias) também, a não ser que o desenho bata com certeza: peça solta no lugar exato, cercada de
    # vazio, é rara. O contrário (um buraco no meio da área montada) é o caso mais comum e fica.
    p = placed.astype(np.float32)
    neigh = cv2.filter2D(p, -1, np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], np.float32), borderType=cv2.BORDER_REPLICATE) / 8
    doubtful = confidence < SCAN_SMOOTH_BELOW
    isolated = placed & (neigh <= 1 / 8) & (confidence < SCAN_KEEP_ISOLATED)
    placed = np.where(doubtful | isolated, neigh >= 0.5, placed)

    return {"placed": placed, "confidence": confidence, "mat_found": mat_found}


def _fit_logit(x, pos, neg, iters=400, l2=0.01):
    """Regressão logística (classes balanceadas) treinada em `pos`/`neg`; devolve o logit de todos."""
    mu, sd = x.mean(0), x.std(0) + 1e-6
    xn = (x - mu) / sd
    sel = pos | neg
    xs, ys = xn[sel], pos[sel].astype(np.float32)
    wts = np.where(ys > 0, 0.5 / ys.mean(), 0.5 / (1 - ys.mean()))
    w, b = np.zeros(x.shape[1]), 0.0
    for _ in range(iters):
        g = (1 / (1 + np.exp(-(xs @ w + b))) - ys) * wts
        w -= 0.5 * (xs.T @ g / len(ys) + l2 * w)
        b -= 0.5 * g.mean()
    return xn @ w + b


def _flood(seed, color, allowed, cdist):
    """Expande `seed` para células vizinhas (4) permitidas cuja cor muda pouco de uma para a outra."""
    out = seed.copy()
    rows, cols = seed.shape
    stack = [tuple(p) for p in np.argwhere(seed)]
    while stack:
        r, c = stack.pop()
        for rr, cc in ((r - 1, c), (r + 1, c), (r, c - 1), (r, c + 1)):
            if 0 <= rr < rows and 0 <= cc < cols and not out[rr, cc] and allowed[rr, cc] \
                    and cdist(color[rr, cc], color[r, c]) < MAT_FLOOD_STEP:
                out[rr, cc] = True
                stack.append((rr, cc))
    return out


def draw_scan(board_rect, cols, rows, margin, placed):
    """Tabuleiro retificado (sem a margem) com as células vazias em vermelho e a grade."""
    bh, bw = board_rect.shape[:2]
    cwi, chi = bw / (cols + 2 * margin), bh / (rows + 2 * margin)
    x0, y0 = int(round(margin * cwi)), int(round(margin * chi))
    img = board_rect[y0:y0 + int(round(rows * chi)), x0:x0 + int(round(cols * cwi))].copy()
    overlay = img.copy()
    for r in range(rows):
        for c in range(cols):
            if not placed[r][c]:
                cv2.rectangle(overlay, (int(c * cwi), int(r * chi)), (int((c + 1) * cwi), int((r + 1) * chi)), (60, 60, 230), -1)
    img = cv2.addWeighted(overlay, 0.45, img, 0.55, 0)
    for c in range(cols + 1):
        cv2.line(img, (int(c * cwi), 0), (int(c * cwi), img.shape[0]), (255, 255, 255), 1)
    for r in range(rows + 1):
        cv2.line(img, (0, int(r * chi)), (img.shape[1], int(r * chi)), (255, 255, 255), 1)
    return img


def expected_flats(cols, rows, col, row):
    return frozenset(s for s, cond in zip(SIDES, (row == 0, col == cols - 1, row == rows - 1, col == 0)) if cond)


def _longest_run(flags, max_gap=2):
    """Maior trecho contínuo de True, tolerando falhas curtas (serrilhado da segmentação)."""
    best = cur = gap = 0
    for f in flags:
        if f:
            cur += gap + 1
            gap = 0
        elif cur and gap < max_gap:
            gap += 1
        else:
            cur = gap = 0
        best = max(best, cur)
    return best


def piece_flats(upright_mask):
    """
    Lados retos da peça (borda/canto do quebra-cabeça).
    Mede o maior trecho contínuo encostado em cada lado do recorte e compara com o lado do corpo
    (≈ √área, já que abas e encaixes se compensam): lado reto ≈ 0,8-1 corpo; aba ou encaixe ≤ ~0,4.
    """
    if upright_mask is None:
        return frozenset()
    m = upright_mask > 127
    h, w = m.shape
    if h < 8 or w < 8:
        return frozenset()
    body = float(np.sqrt(m.sum()))
    band = max(2, int(round(body * 0.08)))
    runs = {
        "top": _longest_run(m[:band].any(0)),
        "bottom": _longest_run(m[h - band:].any(0)),
        "left": _longest_run(m[:, :band].any(1)),
        "right": _longest_run(m[:, w - band:].any(1)),
    }
    return frozenset(side for side, run in runs.items() if run >= 0.62 * body)


def side_shapes(mask):
    """
    Formato de cada lado de uma silhueta endireitada (peça solta ou buraco no tabuleiro):
    {"top"|"right"|"bottom"|"left": "tab" | "blank" | "flat"}, ou None se a máscara for pequena.
    Compara quanto a silhueta avança no MEIO do lado (onde ficam aba e encaixe) com quanto avança
    perto dos CANTOS (o próprio corpo). A caixa do corpo vem dos cantos, não do recorte: as abas
    aumentariam o recorte.
    """
    return _sides_and_box(mask)[0]


def body_box(mask):
    """Corpo (sem abas) de uma silhueta endireitada: (cx, cy, lado) em px, ou None."""
    return _sides_and_box(mask)[1]


def _sides_and_box(mask):
    if mask is None:
        return None, None
    m = mask > 127
    ys, xs = np.nonzero(m)
    if len(xs) < 50:
        return None, None
    # Caixa inicial do corpo: centroide ± √área/2 (abas e encaixes se compensam na área; o recorte
    # inteiro seria até 1,5× maior que o corpo numa peça com 4 abas)
    half = 0.5 * np.sqrt(len(xs))
    box = [xs.mean() - half, ys.mean() - half, xs.mean() + half, ys.mean() + half]  # x0, y0, x1, y1
    fallback = (float(xs.mean()), float(ys.mean()), float(2 * half))
    shapes = None
    profiles = {side: _side_profile(m, side) for side in SIDES}
    for _ in range(3):
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        body = min(box[2] - box[0], box[3] - box[1])
        if body < 8:
            return None, fallback
        shapes, corner_ext = {}, {}
        for side in SIDES:
            out, inn, corner = _side_extent(profiles[side], m.shape, side, cx, cy, body)
            if out is None or corner is None:
                return None, fallback
            # Aba: algum ponto do meio sai bem além do corpo; encaixe: algum ponto entra bem nele
            # (o meio inteiro, não só o centro: abas costumam ficar um pouco deslocadas)
            if (out - corner) / body > SIDE_SHAPE_MIN:
                shapes[side] = "tab"
            elif (corner - inn) / body > SIDE_SHAPE_MIN:
                shapes[side] = "blank"
            else:
                shapes[side] = "flat"
            corner_ext[side] = corner
        box = [cx - corner_ext["left"], cy - corner_ext["top"], cx + corner_ext["right"], cy + corner_ext["bottom"]]
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return shapes, (float(cx), float(cy), float(((box[2] - box[0]) + (box[3] - box[1])) / 2))


def _side_profile(m, side):
    """1ª linha com silhueta em cada coluna (−1: nenhuma), com a máscara virada para que `side` seja o de cima."""
    mm = m if side == "top" else m[::-1] if side == "bottom" else m.T if side == "left" else m[:, ::-1].T
    first = mm.argmax(0)
    first[~mm[first, np.arange(len(first))]] = -1
    return first.tolist()


# Pontos medidos em cada lado, em frações do corpo: o meio (aba ou encaixe) e perto dos dois cantos
SIDE_MID_POINTS = np.linspace(-SIDE_MID_BAND, SIDE_MID_BAND, 11).tolist()
SIDE_CORNER_POINTS = [*np.linspace(-SIDE_CORNER_BAND[1], -SIDE_CORNER_BAND[0], 5).tolist(),
                      *np.linspace(SIDE_CORNER_BAND[0], SIDE_CORNER_BAND[1], 5).tolist()]


def _side_extent(first, shape, side, cx, cy, body):
    """
    Distância do centro até a silhueta na direção de `side`: maior e menor no meio do lado, mediana perto dos cantos.
    `first`: ver _side_profile.
    """
    h, w = shape
    ax, ay = {"top": (cx, cy), "bottom": (cx, h - 1 - cy), "left": (cy, cx), "right": (cy, w - 1 - cx)}[side]

    def extents(points):
        cols = [round(float(ax + f * body)) for f in points]
        return sorted(ay - first[c] for c in cols if 0 <= c < len(first) and first[c] >= 0)

    mid, corners = extents(SIDE_MID_POINTS), extents(SIDE_CORNER_POINTS)
    if len(mid) < 3 or len(corners) < 3:
        return None, None, None
    half = len(corners) // 2
    # 2º maior/menor: um pixel solto não vira aba
    return float(mid[-2]), float(mid[1]), float(corners[half] if len(corners) % 2 else (corners[half - 1] + corners[half]) / 2)


def hole_shapes(board_rect, cols, rows, margin, col, row, flats=None):
    """
    Formato do buraco de uma célula vazia no tabuleiro retificado: as abas das vizinhas montadas
    entram no buraco (lá a peça que falta tem encaixe) e os encaixes delas o alargam (lá ela tem aba).
    Retorna {lado: "tab"|"blank"|"flat"|None} — None quando a vizinha daquele lado também falta (o
    buraco "vaza") ou a foto não deixa medir — ou None se nem o centro da célula parecer vazio.
    `board_rect` pode ser o tabuleiro inteiro ou um recorte de 3 × 3 células (cols=rows=3, col=row=1).
    """
    bh, bw = board_rect.shape[:2]
    cwi, chi = bw / (cols + 2 * margin), bh / (rows + 2 * margin)
    # Janela de 2 × 2 células centrada na célula, com a célula em ~HOLE_CELL px
    s = HOLE_CELL / cwi
    x0, y0 = (margin + col - 0.5) * cwi, (margin + row - 0.5) * chi
    M = np.array([[s, 0, -x0 * s], [0, s, -y0 * s]], np.float32)
    size = (int(round(2 * cwi * s)), int(round(2 * chi * s)))
    win = cv2.warpAffine(board_rect, M, size, flags=cv2.INTER_AREA, borderMode=cv2.BORDER_REPLICATE)
    lab = cv2.GaussianBlur(_lab(win), (0, 0), 1.2)
    h, w = lab.shape[:2]
    cw, ch = w / 2, h / 2  # tamanho da célula na janela
    cx, cy = w / 2, h / 2
    core = lab[int(cy - 0.15 * ch):int(cy + 0.15 * ch), int(cx - 0.15 * cw):int(cx + 0.15 * cw)].reshape(-1, 3)
    ref = np.median(core, 0)
    weights = np.array([0.6, 1.0, 1.0], np.float32)
    d = np.sqrt((((lab - ref) * weights) ** 2).sum(-1))
    spread = float(np.percentile(np.sqrt((((core - ref) * weights) ** 2).sum(-1)), 90))
    empty = (d < max(HOLE_MIN_TOL, 2.5 * spread)).astype(np.uint8)
    k = max(3, int(round(0.08 * cw)) | 1)
    empty = cv2.morphologyEx(empty, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    n, cc = cv2.connectedComponents(empty)
    lab_c = cc[int(cy), int(cx)]
    if lab_c == 0:
        return None
    hole = cc == lab_c
    # Tapa riscos do veio/partes escuras dentro do buraco
    hole = cv2.morphologyEx(hole.astype(np.uint8), cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))) > 0
    area = hole.sum() / float(cw * ch)
    if area < 0.4:
        return None
    out = {}
    for side in SIDES:
        res = _side_extent(_side_profile(hole, side), hole.shape, side, cx, cy, cw)
        outer, inner, corner = res
        if corner is None:
            out[side] = None
            continue
        # Vazou: o buraco segue bem além da linha da célula também perto dos cantos (vizinha vazia)
        if corner > 0.5 * cw + HOLE_LEAK * cw:
            out[side] = None
        elif (outer - corner) / cw > SIDE_SHAPE_MIN:
            out[side] = "tab"
        elif (corner - inner) / cw > SIDE_SHAPE_MIN:
            out[side] = "blank"
        else:
            out[side] = "flat"
    # Lados na borda do quebra-cabeça são retos por definição (`flats`: quando a imagem é só um
    # recorte em volta da célula, a borda real vem de fora)
    for side in (expected_flats(cols, rows, col, row) if flats is None else flats):
        out[side] = "flat"
    return out


def rotate_sides(sides, deg):
    """Lados após girar a peça `deg` graus no sentido horário."""
    k = (deg // 90) % 4
    return frozenset(SIDES[(SIDES.index(s) + k) % 4] for s in sides)


def rotate_shapes(shapes, deg):
    """Formato dos lados após girar a peça `deg` graus no sentido horário."""
    k = (deg // 90) % 4
    return {SIDES[(SIDES.index(side) + k) % 4]: kind for side, kind in shapes.items()}


def shape_mismatches(piece_shapes, hole, deg):
    """Quantos lados conhecidos do buraco não batem com a peça girada `deg` (None: nada a comparar)."""
    if not piece_shapes or not hole:
        return None
    rot = rotate_shapes(piece_shapes, deg)
    known = [side for side, kind in hole.items() if kind is not None]
    return sum(rot[side] != hole[side] for side in known) if known else None


class LabAffine:
    """Transformação afim de cor em Lab (uint8 → uint8): x ↦ A·x + c."""

    def __init__(self, a, c):
        self.a = np.asarray(a, np.float32)
        self.c = np.asarray(c, np.float32)

    def __call__(self, lab_u8):
        x = lab_u8.reshape(-1, 3).astype(np.float32)
        return np.clip(x @ self.a.T + self.c, 0, 255).astype(np.uint8).reshape(lab_u8.shape)


class ColorNormalizer(LabAffine):
    """
    Leva as cores das fotos das peças para as da caixa: transferência linear de Monge-Kantorovich em
    Lab — iguala média E covariância (não só o desvio de cada canal, como Reinhard), então corrige
    juntas a saturação (a caixa sai ~2× mais saturada que as peças) e a rotação de tom (caixa mais
    avermelhada). No bench com fotos reais, a célula certa saiu da 80ª para a 1ª-2ª posição entre
    201 só pela cor (MKL 45% em 1º com a referência certa, Reinhard 39%).
    """

    def __init__(self, piece_px, art_px, n_pieces=None):
        self.ms, self.mt = piece_px.mean(0), art_px.mean(0)
        cs, ct = np.cov(piece_px.T), np.cov(art_px.T)
        # Poucas peças: a covariância cruzada das peças é ruído de amostra — encolhe para a diagonal
        # (no limite vira Reinhard, canal por canal)
        lam = COLOR_SHRINK_PIECES / (COLOR_SHRINK_PIECES + n_pieces) if n_pieces else 0.0
        cs = (1 - lam) * cs + lam * np.diag(np.diag(cs))
        ct = (1 - lam) * ct + lam * np.diag(np.diag(ct))
        rs = _sqrtm(cs)
        rs_inv = np.linalg.inv(rs)
        t = rs_inv @ _sqrtm(rs @ ct @ rs) @ rs_inv
        # Limita o quanto um eixo pode esticar/encolher (amostra pequena ou cores muito diferentes)
        w, v = np.linalg.eigh((t + t.T) / 2)
        self.t = (v @ np.diag(np.clip(w, 1 / COLOR_MAX_STRETCH, COLOR_MAX_STRETCH)) @ v.T).astype(np.float32)
        super().__init__(self.t, self.mt - self.t.astype(np.float64) @ self.ms)


def _sqrtm(c):
    w, v = np.linalg.eigh(c)
    return v @ np.diag(np.sqrt(np.maximum(w, 1e-6))) @ v.T


def color_normalizer(pieces, box_rect, cols, rows, scan_map=None):
    """
    Normalizador a partir das peças da(s) foto(s) e da arte. As peças soltas são as que faltam no
    tabuleiro: com o mapa do escaneamento ('0' = falta), a referência é a arte só dessas células.
    """
    piece_px = []
    rng = np.random.default_rng(0)
    for p in pieces:
        # O recorte endireitado é o que o cache guarda (piece_cache); o outro só existe quando não deu para endireitar
        img, mask = (p["upright"], p["upright_mask"]) if p.get("upright") is not None else (p["crop"], p["mask"])
        px = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).reshape(-1, 3)[(mask > 127).ravel()]
        if len(px):
            piece_px.append(px[rng.choice(len(px), min(len(px), 400), replace=False)])
    if not piece_px:
        return None
    art = cv2.cvtColor(box_rect, cv2.COLOR_BGR2LAB)
    h, w = art.shape[:2]
    if scan_map and len(scan_map) == cols * rows and scan_map.count("0") >= COLOR_MIN_MISSING:
        missing = np.array([ch == "0" for ch in scan_map]).reshape(rows, cols)
        sel = cv2.resize(missing.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST) > 0
        art_px = art[sel]
    else:
        art_px = art.reshape(-1, 3)
    art_px = art_px[::max(1, len(art_px) // 200000)]  # amostra regular: sortear entre milhões de pontos demorava
    return ColorNormalizer(np.concatenate(piece_px).astype(np.float64), art_px.astype(np.float64), len(piece_px))


# Quanto a normalização de cor pode esticar um eixo
COLOR_MAX_STRETCH = 2.5
# Encolhimento da covariância para a diagonal: metade com este número de peças
COLOR_SHRINK_PIECES = 60
# Mínimo de células faltando para usar só elas como referência de cor da arte
COLOR_MIN_MISSING = 20

# ---------- Comparação peça × célula (as duas buscas usam) ----------
# Cada peça e cada célula viram uma janela de FIT_WIN × o corpo (pega o começo das abas, que mostram as vizinhas) com
# FIT_GRID × FIT_GRID px em Lab; a distância é a diferença média de cor ponto a ponto, no melhor giro. Diferente da
# correlação (que ignora a cor média), funciona também em área lisa: céu claro ≠ céu escuro.
FIT_GRID = 16
FIT_WIN = 1.3
FIT_LAB_W = np.array([0.5, 1.0, 1.0], np.float32)
# Quanto do desvio médio de cor da peça inteira é perdoado em cada canal: sombra e brilho mudam muito a luz, pouco o tom
FIT_FORGIVE = np.array([0.9, 0.5, 0.5], np.float32)
# Lados retos em posição impossível (borda no miolo ou o contrário), em unidades de distância
FIT_FLAT_PENALTY = 8.0
# A distância exata (média do |ΔLab|) só é calculada para as células mais próximas de cada peça; as outras ficam com a RMS
FIT_SHORTLIST = 50
FIT_SHORTLIST_ROUNDS = 10  # nas rodadas de calibração, que só usam os pares mais seguros
# Calibração automática: em cada rodada, a fração mais segura dos pares peça ↔ célula ensina a luz de cada foto
FIT_ROUNDS = (0.5, 0.7)
FIT_MIN_PAIRS = 4
# Nota: 0,5 quando a peça combina com esta célula FIT_MID pior que com as células de que mais gosta
FIT_MID = 0.5
FIT_SOFT = 0.8


def _fit_cells(box_rect, cols, rows):
    """Janela de cada célula da arte: (rows·cols, px, 3) em Lab."""
    lab = cv2.cvtColor(box_rect, cv2.COLOR_BGR2LAB)
    h, w = lab.shape[:2]
    k = FIT_GRID / (FIT_WIN * (w / cols + h / rows) / 2)
    small = cv2.resize(lab, (max(1, round(w * k)), max(1, round(h * k))),
                       interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR).astype(np.float32)
    sh, sw = small.shape[:2]
    pad = FIT_GRID
    small = cv2.copyMakeBorder(small, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    out = np.empty((rows * cols, FIT_GRID * FIT_GRID, 3), np.float32)
    for r in range(rows):
        for c in range(cols):
            center = ((c + 0.5) * sw / cols + pad - 0.5, (r + 0.5) * sh / rows + pad - 0.5)
            m = np.float32([[1, 0, (FIT_GRID - 1) / 2 - center[0]], [0, 1, (FIT_GRID - 1) / 2 - center[1]]])
            out[r * cols + c] = cv2.warpAffine(small, m, (FIT_GRID, FIT_GRID), flags=cv2.INTER_LINEAR).reshape(-1, 3)
    return out


def _once(piece, name, compute):
    """
    Medida da peça que várias etapas da mesma busca usam: calcula na 1ª vez e guarda na própria peça, junto da máscara
    de que ela veio (peça copiada com outra máscara mede de novo).
    """
    mask = piece.get("upright_mask")
    known = piece.get(name)
    if known is None or known[0] is not mask:
        known = piece[name] = (mask, compute(piece))
    return known[1]


def _body(piece):
    return _once(piece, "_body", lambda p: body_box(p.get("upright_mask")))


def _fit_piece(piece):
    """Janela da peça endireitada, centrada no corpo: (Lab G×G×3 sem correção de cor, peso G×G) ou None."""
    return _once(piece, "_fit", _measure_fit)


def _measure_fit(piece):
    up, m = piece.get("upright"), piece.get("upright_mask")
    box = _body(piece) if up is not None else None
    if box is None:
        return None
    cx, cy, side = box
    k = FIT_GRID / (FIT_WIN * side)
    # Tira a beirada, onde a cor mistura peça e mesa, e reduz com média só de dentro da peça
    w = cv2.erode((m > 127).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(np.float32)
    sigma = max(0.3, 0.4 / k)
    lab = cv2.cvtColor(up, cv2.COLOR_BGR2LAB).astype(np.float32)
    lab = cv2.GaussianBlur(lab * w[..., None], (0, 0), sigma) / np.maximum(cv2.GaussianBlur(w, (0, 0), sigma), 1e-3)[..., None]
    t = np.float32([[k, 0, (FIT_GRID - 1) / 2 - cx * k], [0, k, (FIT_GRID - 1) / 2 - cy * k]])
    d = cv2.warpAffine(lab, t, (FIT_GRID, FIT_GRID), flags=cv2.INTER_LINEAR)
    wt = cv2.warpAffine(w, t, (FIT_GRID, FIT_GRID), flags=cv2.INTER_LINEAR)
    return (d, wt) if wt.sum() > 1 else None


def _fit_distances(labs, weights, cells, penalty, exact=True):
    """
    Distância de cada peça a cada célula em cada giro: (peças, 4, células). `exact=False` (rodadas de calibração) refina
    só o melhor giro de cada célula.
    """
    n, m = len(labs), len(cells)
    C = cells * FIT_LAB_W
    dk = np.array([[np.rot90(p, -k).reshape(-1, 3) for k in range(4)] for p in labs], np.float32) * FIT_LAB_W
    w = np.array([[np.rot90(x, -k).reshape(-1) for k in range(4)] for x in weights], np.float32)
    w /= w.sum(-1, keepdims=True)
    wd = dk * w[..., None]
    flat_w = w.reshape(n * 4, -1)
    sq = ((wd * dk).sum((2, 3))[..., None] - 2 * (wd.reshape(n * 4, -1) @ C.reshape(m, -1).T).reshape(n, 4, m)
          + (flat_w @ (C ** 2).sum(-1).T).reshape(n, 4, m))
    mean = wd.sum(2)
    for ch in range(3):  # canal a canal, no mesmo bloco de memória
        diff = (flat_w @ C[..., ch].T).reshape(n, 4, m)
        diff -= mean[..., ch:ch + 1]
        diff *= diff
        diff *= 2 * FIT_FORGIVE[ch] - FIT_FORGIVE[ch] ** 2
        sq -= diff
    dist = np.sqrt(np.maximum(sq, 0, out=sq), out=sq)
    dist += penalty
    keep = min(FIT_SHORTLIST if exact else FIT_SHORTLIST_ROUNDS, m)
    for i in range(n):
        best = dist[i].min(0)
        near = np.argpartition(best, keep - 1)[:keep]
        turn = dist[i][:, near].argmin(0)
        for k in range(4):
            sel = near if exact else near[turn == k]
            if not len(sel):
                continue
            diff = C[sel] - dk[i, k]
            diff -= (FIT_FORGIVE * np.einsum("cqx,q->cx", diff, w[i, k]))[:, None]
            dist[i, k, sel] = np.sqrt(np.einsum("cqx,cqx->cq", diff, diff)) @ w[i, k] + penalty[i, k, sel]
    return dist


def _relative(best, idx):
    """
    Distância de cada peça a cada célula MENOS a distância às 3 células de que ela mais gosta: uma peça parecida com
    tudo (escura, lisa) não passa na frente da que só combina ali. Só depende da própria peça, então a nota de lotes de
    fotos diferentes é comparável.
    """
    near = np.sort(best[:, idx], axis=1)[:, :3].mean(1)
    return best - near[:, None]


def _photo_light(raw, base, weights, dist, cells, idx, photos, places, share):
    """
    Corrige a cor de cada foto (inclusive a luz que muda de um lado para o outro dela) com os pares mais seguros: peça e
    célula que se escolhem mutuamente, com a maior folga sobre a 2ª opção dos dois lados.
    """
    best = dist.min(1)
    rel = _relative(best, idx)[:, idx]
    if rel.shape[0] < 2 or rel.shape[1] < 2:
        return base
    first, back = rel.argmin(1), rel.argmin(0)
    rows2, cols2 = np.partition(rel, 1, axis=1)[:, 1], np.partition(rel, 1, axis=0)[1]
    pairs = sorted(((min(rows2[i], cols2[q]) - rel[i, q], i, idx[q]) for i, q in enumerate(first) if back[q] == i), reverse=True)
    pairs = pairs[:max(2 * FIT_MIN_PAIRS, int(len(raw) * share))]

    def features(i, k=0):
        x = np.rot90(raw[i], -k).reshape(-1, 3) / 50.0
        return np.column_stack([x, np.ones(len(x)), np.tile(places[i], (len(x), 1))])

    out = list(base)
    for photo in set(photos):
        mine = [(i, j, int(dist[i, :, j].argmin())) for _, i, j in pairs if photos[i] == photo]
        if len(mine) < FIT_MIN_PAIRS:
            continue
        x = np.concatenate([features(i, k) for i, _, k in mine]).astype(np.float64)
        y = np.concatenate([cells[j] - np.rot90(base[i], -k).reshape(-1, 3) for i, j, k in mine]).astype(np.float64)
        w0 = np.concatenate([np.rot90(weights[i], -k).reshape(-1) for i, _, k in mine]).astype(np.float64)
        unit = w0.sum() / len(mine)
        reg = np.diag([3 * unit] * 3 + [0.5 * unit] + [1.5 * unit] * 2)
        w = w0
        for _ in range(4):  # mínimos quadrados robustos: um par errado pesa pouco
            coef = np.linalg.solve((x * w[:, None]).T @ x + reg, (x * w[:, None]).T @ y)
            w = w0 * 4 / np.maximum(np.linalg.norm((y - x @ coef) * FIT_LAB_W, axis=1), 4)
        for i, p in enumerate(photos):
            if p == photo:
                out[i] = np.clip(base[i] + (features(i) @ coef).reshape(base[i].shape), 0, 255).astype(np.float32)
    return out


def missing_cells(cols, rows, scan_map=None):
    """Índices das células possíveis: as que faltam no mapa ou, sem mapa, todas."""
    if scan_map and len(scan_map) == cols * rows and "0" in scan_map:
        return np.array([i for i, ch in enumerate(scan_map) if ch != "1"])
    return np.arange(cols * rows)


def fit_pieces(box_rect, cols, rows, pieces, scan_map=None, color_tf=None):
    """
    Compara todas as peças com todas as células. Devolve (peças usadas, distância (peças, 4 giros, células), índices das
    células possíveis, máscara (peças, 4, células) dos giros com os lados retos certos). As possíveis são as que faltam no mapa.
    """
    found = [(i, _fit_piece(p)) for i, p in enumerate(pieces)]
    used = [i for i, f in found if f is not None]
    idx = missing_cells(cols, rows, scan_map)
    if not used:
        return [], np.zeros((0, 4, cols * rows), np.float32), idx, np.zeros((0, 4, cols * rows), bool)
    raw = [found[i][1][0] for i in used]
    weights = [found[i][1][1] for i in used]
    base = raw if color_tf is None else [np.clip(d @ color_tf.a.T + color_tf.c, 0, 255).astype(np.float32) for d in raw]
    cells = _fit_cells(box_rect, cols, rows)
    # Quase todas as células esperam os mesmos lados retos: compara uma vez por grupo, não por célula
    groups = {}
    for j in range(cols * rows):
        groups.setdefault(frozenset(expected_flats(cols, rows, j % cols, j // cols)), []).append(j)
    flats_ok = np.zeros((len(used), 4, cols * rows), bool)
    for n, i in enumerate(used):
        flats = piece_flats(pieces[i].get("upright_mask"))
        for k in range(4):
            turned = rotate_sides(flats, k * 90)
            flats_ok[n, k, groups.get(frozenset(turned), [])] = True
    penalty = np.where(flats_ok, 0, FIT_FLAT_PENALTY).astype(np.float32)
    photos = [pieces[i].get("photo", 0) for i in used]
    places = np.array([pieces[i].get("centroid", (0, 0)) for i in used], np.float32)
    places = (places - places.mean(0)) / np.maximum(places.std(0), 1.0)
    labs = base
    free, every = cells[idx], np.arange(len(idx))  # a calibração só olha as células possíveis
    for share in FIT_ROUNDS:
        dist = _fit_distances(labs, weights, free, penalty[..., idx], exact=False)
        labs = _photo_light(raw, base, weights, dist, free, every, photos, places, share)
    dist = _fit_distances(labs, weights, cells, penalty)
    return used, dist, idx, flats_ok


# ---------- Alinhamento da grade ----------
# A foto da caixa quase nunca mostra a arte até a beirada das peças: a grade marcada nos cantos fica um pouco maior ou menor
# que a real e, longe de um canto, erra a célula inteira. Aqui as próprias peças dizem onde a grade está: cada uma é
# procurada LIVREMENTE na arte (sem supor grade) e as posições das mais seguras caem num reticulado, que é a grade real.
ALIGN_STEP = 3            # px entre posições testadas (≈ ¼ de célula)
ALIGN_PAD = 0.6           # células de folga em volta da arte
ALIGN_BATCH = 24          # peças por vez (memória)
ALIGN_MAX_PIECES = 144
ALIGN_MIN_NCC = 0.5
ALIGN_MIN_GAP = 0.06      # folga sobre a 2ª melhor posição
ALIGN_MIN_PIECES = 12     # peças no reticulado para confiar nele
ALIGN_ENOUGH = 40
ALIGN_PERSPECTIVE = 4.0   # quanto a perspectiva é freada: com poucas peças o ajuste fica sem ela
ALIGN_RANGE = 0.08        # quanto o passo real pode diferir do marcado
ALIGN_SHARP = 0.4         # foto com peças menores que isto × as da foto mais próxima não ajuda a medir (só gasta tempo)
ALIGN_PLACED_NCC = 0.4    # peça vista no reticulado com esta semelhança já conta para reconhecer uma casa confirmada
ALIGN_PLACED_ENOUGH = 10  # com tantas casas confirmadas, a numeração do mapa só muda com certeza
ALIGN_TOLERANCE = 0.45    # células: desvio menor que isto fica como está (não reajusta a cada busca)


def _free_spots(box_rect, cols, rows, pieces):
    """Melhor posição de cada peça em qualquer lugar da arte: [(x, y) em células, giro, semelhança, folga]."""
    lab = cv2.cvtColor(box_rect, cv2.COLOR_BGR2LAB)
    px = FIT_GRID / FIT_WIN
    ch, cw = lab.shape[0] / rows, lab.shape[1] / cols
    small = cv2.resize(lab, (round(cols * px * 2 * cw / (cw + ch)), round(rows * px * 2 * ch / (cw + ch))),
                       interpolation=cv2.INTER_AREA).astype(np.float32) - 128  # perto de zero: a variância não perde precisão
    sh, sw = small.shape[:2]
    pad = round(FIT_GRID / 2 + (ALIGN_PAD - 0.5) * px)
    small = cv2.copyMakeBorder(small, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    windows = np.lib.stride_tricks.sliding_window_view(small, (FIT_GRID, FIT_GRID), axis=(0, 1))[::ALIGN_STEP, ::ALIGN_STEP]
    ny, nx = windows.shape[:2]
    fits = [f for f in (_fit_piece(p) for p in pieces) if f is not None]
    if not fits:
        return []
    t = np.array([np.rot90(d, -k).reshape(-1, 3) for d, _ in fits for k in range(4)], np.float32)
    w = np.array([np.rot90(m, -k).reshape(-1) for _, m in fits for k in range(4)], np.float32)
    w /= w.sum(1, keepdims=True)
    t -= np.einsum("nq,nqc->nc", w, t)[:, None]
    sd = np.sqrt(np.einsum("nq,nqc->nc", w, t * t)) + 1.5
    t *= w[..., None]
    sim = np.empty((len(t), ny, nx), np.float32)
    for y in range(ny):
        total = 0
        for c in range(3):  # correlação só dentro da peça, canal a canal: não depende da luz nem do contraste da foto
            win = windows[y, :, c].reshape(nx, -1).T
            var = w @ (win * win)
            mean = w @ win
            var -= mean * mean
            total = total + (t[..., c] @ win) / (sd[:, c:c + 1] * (np.sqrt(np.maximum(var, 0, out=var), out=var) + 1.5))
        sim[:, y] = total / 3
    sim = sim.reshape(len(fits), 4, ny, nx)
    near = max(1, int(0.7 * px / ALIGN_STEP))

    def peak(a, b, c):
        curve = a - 2 * b + c
        return 0.0 if curve >= 0 else float(np.clip(0.5 * (a - c) / curve, -0.5, 0.5))

    out = []
    for s in sim:
        k, y, x = np.unravel_index(s.argmax(), s.shape)
        best = float(s[k, y, x])
        dx = peak(s[k, y, x - 1], best, s[k, y, x + 1]) if 0 < x < nx - 1 else 0.0
        dy = peak(s[k, y - 1, x], best, s[k, y + 1, x]) if 0 < y < ny - 1 else 0.0
        s[:, max(0, y - near):y + near + 1, max(0, x - near):x + near + 1] = -1
        mid = FIT_GRID / 2 - pad
        out.append((((x + dx) * ALIGN_STEP + mid) / sw * cols, ((y + dy) * ALIGN_STEP + mid) / sh * rows, k * 90,
                    best, best - float(s.max())))
    return out


def _lattice(spots):
    """Reticulado das posições: (homografia que leva o índice (col, row) à posição, índice de cada peça, quais
    caíram no lugar) ou None. A perspectiva entra porque a foto da caixa costuma estar um pouco torta."""
    x = np.array([s[:2] for s in spots])
    if len(x) < ALIGN_MIN_PIECES:
        return None
    pitch = np.arange(1 - ALIGN_RANGE, 1 + ALIGN_RANGE, 0.001)[:, None, None]
    skew = np.arange(-0.02, 0.0201, 0.002)[None, :, None]
    index = []
    for u, v in ((x[:, 0], x[:, 1]), (x[:, 1], x[:, 0])):
        z = np.exp(2j * np.pi * (u - skew * v) / pitch).mean(2)
        i, j = np.unravel_index(np.abs(z).argmax(), z.shape)
        p, s = pitch[i, 0, 0], skew[0, j, 0]
        index.append(np.round((u - s * v) / p - np.angle(z[i, j]) / (2 * np.pi)))
    index = np.column_stack(index)
    center, size = index.mean(0), max(1.0, float(np.ptp(index, axis=0).max()))
    k = np.column_stack([(index - center) / size, np.ones(len(x))])
    zero = np.zeros_like(k)
    keep = np.ones(len(x), bool)
    for tolerance in (0.35, 0.35, 0.3, 0.25, 0.2, 0.2):
        if keep.sum() < ALIGN_MIN_PIECES or np.linalg.matrix_rank(k[keep]) < 3:
            return None
        # posição · (1 + g·col + h·row) = afim(col, row); g e h são puxados para zero (sem perspectiva)
        rows_x = np.hstack([k, zero, -x[:, :1] * k[:, :2]])[keep]
        rows_y = np.hstack([zero, k, -x[:, 1:] * k[:, :2]])[keep]
        prior = np.hstack([np.zeros((2, 6)), np.eye(2) * ALIGN_PERSPECTIVE])
        coef = np.linalg.lstsq(np.vstack([rows_x, rows_y, prior]), np.concatenate([x[keep, 0], x[keep, 1], [0, 0]]), rcond=None)[0]
        hom = np.array([coef[:3], coef[3:6], [*coef[6:], 1.0]])
        fit = k @ hom.T
        keep = np.abs(x - fit[:, :2] / fit[:, 2:]).max(1) < tolerance
    if keep.sum() < max(ALIGN_MIN_PIECES, 0.75 * len(x)):
        return None
    return hom @ np.array([[1 / size, 0, -center[0] / size], [0, 1 / size, -center[1] / size], [0, 0, 1]]), index.astype(int), keep


def _at(hom, col, row):
    p = hom @ (col, row, 1.0)
    return p[:2] / p[2]


def _pair_votes(art, cols, rows, pairs):
    """Peças já confirmadas: soma da semelhança de cada uma com a arte da célula dela, nesta grade."""
    cells = _rev_cell_descs(art, cols, rows)
    votes = 0
    for p in pairs:
        d, w = (np.rot90(q, -(p["rotation"] // 90)) for q in p["desc"])
        w = w / max(float(w.sum()), 1e-6)
        a, b = (q - (q * w[..., None]).sum((0, 1)) for q in (d, cells[p["row"], p["col"]]))
        cov, va, vb = ((q * w[..., None]).sum((0, 1)) for q in (a * b, a * a, b * b))
        votes += max(0.0, float((cov / (np.sqrt(va * vb) + 2)).mean()))
    return votes


def _sharpest_first(pieces):
    """
    Peças em ordem de uso na medição: sorteadas dentro de cada foto, começando pelas fotos em que elas aparecem maiores.
    Numa foto tirada de longe quase nenhuma peça é reconhecida; misturada às outras, ela tomava o lugar das nítidas.
    """
    photos = {}
    for i in np.random.default_rng(0).permutation(len(pieces)):
        box = _body(pieces[i]) if pieces[i].get("upright") is not None else None
        if box is not None:
            photos.setdefault(pieces[i].get("photo", 0), []).append((pieces[i], box[2]))
    size = {photo: float(np.median([side for _, side in found])) for photo, found in photos.items()}
    near = sorted((photo for photo in photos if size[photo] >= ALIGN_SHARP * max(size.values())), key=lambda photo: -size[photo])
    return [p for photo in near for p, _ in photos[photo]]


def align_grid(box_rect, cols, rows, pieces, pairs=None, placed=None):
    """
    Grade real medida pelas peças. Devolve None (não deu para medir) ou dict(
      corners: 4 cantos da grade real em frações da arte recebida (sup. esq., sup. dir., inf. dir., inf. esq.),
      moved: True se a grade marcada precisa de correção, sure: True se a 1ª linha e a 1ª coluna são conhecidas).
    O reticulado sozinho não diz qual é a 1ª coluna/linha: isso vem das peças confirmadas, das de borda e, sem
    nada disso, da posição que melhor cobre a foto. O mapa não ajuda: ele foi escaneado com a mesma grade errada.
    `placed`: casas já confirmadas {índice da célula: giro da peça}. As fotos costumam mostrar peças que depois foram
    encaixadas; cair numa casa confirmada, no mesmo giro, quase nunca é acaso.
    """
    order = _sharpest_first(pieces)[:ALIGN_MAX_PIECES]
    spots, mine, seen, grid = [], [], [], None
    for start in range(0, len(order), ALIGN_BATCH):
        batch = [p for p in order[start:start + ALIGN_BATCH] if _fit_piece(p) is not None]
        for p, s in zip(batch, _free_spots(box_rect, cols, rows, batch)):
            if s[3] >= ALIGN_PLACED_NCC:
                seen.append(s)
            if s[3] >= ALIGN_MIN_NCC and s[4] >= ALIGN_MIN_GAP:
                spots.append(s)
                mine.append(p)
        if len(spots) >= ALIGN_ENOUGH or start + ALIGN_BATCH >= len(order):
            grid = _numbered_grid(box_rect, cols, rows, spots, mine, seen, pairs, placed)
            if grid is None or grid["sure"] or not grid["moved"] or not placed:
                return grid
            # A numeração ainda é palpite: mais peças podem cair em casas confirmadas
    if grid and len(placed) >= ALIGN_PLACED_ENOUGH:
        return None  # trocar a 1ª coluna ou linha no palpite desencontraria o mapa das casas já confirmadas
    return grid


def _numbered_grid(box_rect, cols, rows, spots, mine, seen, pairs, placed):
    """Resultado do align_grid para as peças já procuradas: o reticulado delas e qual é a 1ª coluna e a 1ª linha."""
    found = _lattice(spots)
    if found is None:
        return None
    hom, index, keep = found
    flats = [rotate_sides(piece_flats(p.get("upright_mask")), s[2]) for p, s in zip(mine, spots)]
    back = np.linalg.inv(hom)
    near = [(*np.round(at).astype(int), s[2]) for s in seen if placed for at in [_at(back, s[0], s[1])]
            if np.abs(at - np.round(at)).max() < 0.2]
    options = []
    base = np.round(_at(back, 0.5, 0.5)).astype(int)
    k = min(1.0, 16 * cols / box_rect.shape[1])
    small = cv2.resize(box_rect, None, fx=k, fy=k, interpolation=cv2.INTER_AREA) if pairs else None
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            first = base + (dc, dr)
            cells = index[keep] - first
            if (cells < 0).any() or (cells >= (cols, rows)).any():
                continue
            corners = [_at(hom, *(first - 0.5 + (c, r))) / (cols, rows) for c, r in ((0, 0), (cols, 0), (cols, rows), (0, rows))]
            off = np.abs(np.array(corners) - ((0, 0), (1, 0), (1, 1), (0, 1))) * (cols, rows)
            proof = 0.0
            for (c, r), f in zip(cells, (f for f, k in zip(flats, keep) if k)):
                proof += 0 if not f else 2.0 if f == expected_flats(cols, rows, c, r) else -2.0
            for c, r, turn in near:
                c, r = c - first[0], r - first[1]
                if 0 <= c < cols and 0 <= r < rows and placed.get(int(r * cols + c)) == turn:
                    proof += 2.0
            if pairs:
                proof += 2.0 * _pair_votes(warp_grid(small, corners), cols, rows, pairs)
            options.append((proof - 0.5 * float((off ** 2).mean()), corners, float(off.max())))
    if not options:
        return None
    options.sort(key=lambda o: o[0], reverse=True)
    score, corners, off = options[0]
    return {"corners": [[float(x), float(y)] for x, y in corners], "moved": off > ALIGN_TOLERANCE,
            "sure": len(options) == 1 or score - options[1][0] >= 3.0, "pieces": int(keep.sum())}


def warp_grid(box_rect, corners):
    """A arte recortada de novo pelos cantos dados (frações da arte); fora da foto repete a beirada."""
    h, w = box_rect.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = np.float32([[x * w, y * h] for x, y in corners])
    return cv2.warpPerspective(box_rect, cv2.getPerspectiveTransform(src, dst), (w, h),
                               flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)


class FitTable:
    """
    Comparação pronta de todas as peças de um lote com todas as células (fit_pieces). Ela não depende da célula procurada,
    então serve às próximas buscas com as mesmas fotos. Guarda só números (cerca de 5 MB por 300 peças em 2000 células).
    """

    def __init__(self, used, dist, flats_ok):
        self.used = used
        self.cells = dist.shape[2]
        self.dist = dist.astype(np.float16)
        self.flats = np.packbits(flats_ok, axis=2)
        self.shapes = None   # formato dos lados, medido só quando uma busca traz o formato do buraco
        self.nbytes = self.dist.nbytes + self.flats.nbytes


def match_cell(box_rect, cols, rows, col, row, pieces, top_k=5, hole=None, color_tf=None, scan_map=None):
    """Compara as peças com a arte e ordena para a célula (col, row): ver rank_cell."""
    used, dist, idx, flats_ok = fit_pieces(box_rect, cols, rows, pieces, scan_map, color_tf)
    return rank_cell(FitTable(used, dist, flats_ok), idx, row * cols + col, pieces, top_k, hole)


def rank_cell(table, idx, cell, pieces, top_k=5, hole=None, outline=None):
    """
    Ordena as peças da mesa para a célula `cell` (índice na arte), com a comparação pronta. `idx`: ver missing_cells.
    `hole`: formato do buraco no tabuleiro (hole_shapes), se conhecido — cada lado que não bate com
    a peça naquela rotação pesa HOLE_MISMATCH (filtro suave: a medida dos lados pode errar).
    `outline`: (nº de peças, 4) com o peso do contorno da peça, em cada giro, na foto de perto do buraco
    (local_search.outline_weights). Vale no lugar de `hole`.
    Retorna lista (melhor primeiro) de dict(piece, rotation, score, distance, flats_ok, shape_ok).
    """
    used = table.used
    if not used:
        return []
    dist = table.dist.astype(np.float32)
    flats_ok = (table.flats[:, :, cell // 8] >> (7 - cell % 8)) & 1
    best = dist.min(1)
    near = best[:, cell] - _relative(best, idx)[:, cell]
    use_hole = outline is None and bool(hole) and any(v is not None for v in hole.values())
    if use_hole and table.shapes is None:
        table.shapes = [side_shapes(pieces[i].get("upright_mask")) for i in used]
    results = []
    for n, i in enumerate(used):
        shapes = table.shapes[n] if use_hole else None
        options = []
        for k in range(4):
            miss = shape_mismatches(shapes, hole, k * 90) if use_hole else None
            factor = 1.0 if miss is None else HOLE_MISMATCH ** min(miss, HOLE_MAX_MISMATCHES)
            if outline is not None:
                factor = float(outline[i, k])
            rel = float(dist[n, k, cell] - near[n])
            options.append((factor / (1.0 + np.exp((rel - FIT_MID) / FIT_SOFT)), k, factor))
        score, k, factor = max(options)
        results.append({"piece": pieces[i], "rotation": k * 90, "score": float(score), "distance": float(dist[n, k, cell]),
                        "flats_ok": bool(flats_ok[n, k]), "shape_ok": factor >= OUTLINE_OK if outline is not None else factor == 1.0 if use_hole else None})
    results.sort(key=lambda x: x["score"], reverse=True)
    return results[:top_k]


def is_confident(ranked):
    if not ranked:
        return False
    margin = ranked[0]["score"] - (ranked[1]["score"] if len(ranked) > 1 else 0.0)
    return (ranked[0]["score"] >= MIN_CELL_SCORE and margin >= MIN_CELL_MARGIN and ranked[0]["flats_ok"]
            and ranked[0].get("shape_ok") is not False)


def draw_candidates(table_bgr, ranked, confident, ranks=None):
    """
    Circula os candidatos numerados: 1 em verde (ou âmbar se incerto), os demais em cinza-claro.
    `ranks`: posição (0 = melhor) de cada candidato na lista geral, quando a foto tem só alguns deles.
    """
    out = table_bgr.copy()
    ranks = list(range(len(ranked))) if ranks is None else ranks
    for i, cand in reversed(list(zip(ranks, ranked))):
        x, y, w, h = cand["piece"]["bbox"]
        cx, cy = cand["piece"]["centroid"]
        radius = int(max(w, h) * 0.75)
        if i == 0:
            color, thick = ((0, 220, 0) if confident else (0, 200, 255)), 6
        else:
            color, thick = (230, 230, 230), 3
        cv2.circle(out, (cx, cy), radius, color, thick, cv2.LINE_AA)
        label = str(i + 1)
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.9, 2)
        lx, ly = int(cx + radius * 0.7), int(cy - radius * 0.7)
        cv2.circle(out, (lx, ly), int(max(tw, th) * 0.9), (0, 0, 0), -1, cv2.LINE_AA)
        cv2.putText(out, label, (lx - tw // 2, ly + th // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, 2, cv2.LINE_AA)
    return out


# ---------- Busca inversa: cada peça solta → células onde ela pode ir ----------
# Assinatura de cor guardada com as peças confirmadas (e a arte da célula no mesmo formato), para calibrar a cor
REV_GRID = 16
REV_WIN = 1.3
# Nota (0..1) a partir da qual a 1ª célula é dada como certa ("vai aqui"): no bench, 2/3 das peças
# passam e 90% delas estão certas
LOCATE_CONFIDENT = 0.9


def _rev_cell_descs(box_rect, cols, rows):
    """Descritor de cada célula da arte: (rows, cols, G, G, 3) em Lab."""
    lab = cv2.cvtColor(box_rect, cv2.COLOR_BGR2LAB).astype(np.float32)
    step = REV_GRID / REV_WIN
    W, H = int(round(cols * step)), int(round(rows * step))
    small = cv2.resize(lab, (W, H), interpolation=cv2.INTER_AREA)
    pad = REV_GRID
    sp = cv2.copyMakeBorder(small, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    out = np.zeros((rows, cols, REV_GRID, REV_GRID, 3), np.float32)
    for r in range(rows):
        y0 = int(round((r + 0.5) * H / rows + pad - REV_GRID / 2))
        for c in range(cols):
            x0 = int(round((c + 0.5) * W / cols + pad - REV_GRID / 2))
            out[r, c] = sp[y0:y0 + REV_GRID, x0:x0 + REV_GRID]
    return out


def _rev_piece_desc(piece, color_tf=None):
    """Descritor da peça endireitada (Lab, peso da máscara) centrado no corpo, ou None."""
    up, m = piece.get("upright"), piece.get("upright_mask")
    if up is None or m is None:
        return None
    box = _body(piece)
    if box is None:
        return None
    cx, cy, side = box
    lab = cv2.cvtColor(up, cv2.COLOR_BGR2LAB)
    if color_tf is not None:
        lab = color_tf(lab)
    w = cv2.erode((m > 127).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(np.float32)
    half = REV_WIN * side / 2
    k = REV_GRID / (2 * half)
    M = np.float32([[k, 0, -(cx - half) * k], [0, k, -(cy - half) * k]])
    d = cv2.warpAffine(lab.astype(np.float32), M, (REV_GRID, REV_GRID), flags=cv2.INTER_AREA)
    wt = cv2.warpAffine(w, M, (REV_GRID, REV_GRID), flags=cv2.INTER_AREA)
    return (d, wt) if wt.sum() > 1 else None


def piece_signature(piece):
    """
    Assinatura de cor da peça endireitada, ANTES da correção de cor: o descritor 16×16 em Lab e o peso
    da máscara, em base64 (1 KB). O app guarda a das peças confirmadas para calibrar a cor depois.
    """
    desc = _rev_piece_desc(piece)
    if desc is None:
        return None
    d, w = desc
    arr = np.dstack([np.clip(d, 0, 255), np.clip(w * 255, 0, 255)]).round().astype(np.uint8)
    return base64.b64encode(arr.tobytes()).decode("ascii")


def parse_signature(sig):
    """(descritor Lab float32 G×G×3, peso G×G) ou None se a assinatura não for válida."""
    try:
        raw = base64.b64decode(sig, validate=True)
    except (ValueError, TypeError):
        return None
    if len(raw) != REV_GRID * REV_GRID * 4:
        return None
    arr = np.frombuffer(raw, np.uint8).reshape(REV_GRID, REV_GRID, 4)
    return arr[..., :3].astype(np.float32), arr[..., 3].astype(np.float32) / 255.0


# Aprendizado com as confirmações: peso das peças confirmadas na correção de cor = k / (k + CALIB_K0)
CALIB_K0 = 3


def _mkl(ms, cs, mt, ct, lam):
    """Transferência MKL entre duas distribuições (médias e covariâncias), com encolhimento para a diagonal."""
    cs = (1 - lam) * cs + lam * np.diag(np.diag(cs))
    ct = (1 - lam) * ct + lam * np.diag(np.diag(ct))
    rs = _sqrtm(cs)
    rs_inv = np.linalg.inv(rs)
    t = rs_inv @ _sqrtm(rs @ ct @ rs) @ rs_inv
    w, v = np.linalg.eigh((t + t.T) / 2)
    t = v @ np.diag(np.clip(w, 1 / COLOR_MAX_STRETCH, COLOR_MAX_STRETCH)) @ v.T
    return t, mt - t @ ms


def _wstats(x, w):
    w = w / max(w.sum(), 1e-9)
    m = (x * w[:, None]).sum(0)
    xc = x - m
    return m, (xc * w[:, None]).T @ xc


def calibrated_normalizer(base_tf, box_rect, cols, rows, pairs):
    """
    Correção de cor aprendida com as peças que o usuário confirmou: para cada par sabemos a peça
    (assinatura 16×16 antes da correção) e a arte exata da célula, já no mesmo giro. Isso tira a
    adivinhação do normalizador automático (que só sabe "as células que faltam"). Com poucas
    confirmações o resultado é misturado ao automático: peso k / (k + CALIB_K0).
    Devolve (transformação, nº de pares usados).
    """
    if not pairs:
        return base_tf, 0
    cells = _rev_cell_descs(box_rect, cols, rows)
    xs, ys, ws = [], [], []
    for p in pairs:
        d, w = p["desc"]
        k = p["rotation"] // 90
        xs.append(np.rot90(d, -k).reshape(-1, 3))
        ws.append(np.rot90(w, -k).reshape(-1))
        ys.append(cells[p["row"], p["col"]].reshape(-1, 3))
    x = np.concatenate(xs).astype(np.float64)
    y = np.concatenate(ys).astype(np.float64)
    w = np.concatenate(ws).astype(np.float64)
    if w.sum() < 1:
        return base_tf, 0
    n = len(pairs)
    ms, cs = _wstats(x, w)
    mt, ct = _wstats(y, w)
    t, c = _mkl(ms, cs, mt, ct, COLOR_SHRINK_PIECES / (COLOR_SHRINK_PIECES + n))
    if base_tf is None:
        return LabAffine(t, c), n
    a = n / (n + CALIB_K0)
    return LabAffine(a * t + (1 - a) * base_tf.a, a * c + (1 - a) * base_tf.c), n


def locate_pieces(box_rect, cols, rows, pieces, scan_map=None, color_tf=None, top_k=5, table=None):
    """
    Para cada peça, as `top_k` células mais prováveis (entre as que faltam no mapa, se houver):
    lista paralela a `pieces` de [dict(col, row, rotation, distance, score)] ou None (peça sem silhueta).
    `score` 0..1 relativo: 1 = bem melhor que a 2ª opção daquela peça; `rotation`: quanto girar a peça
    (sentido horário, como no match_cell). `table`: comparação já pronta (FitTable) destas peças com esta arte.
    """
    if table is None:
        used, dist, idx, _ = fit_pieces(box_rect, cols, rows, pieces, scan_map, color_tf)
    else:
        used, dist, idx = table.used, table.dist, missing_cells(cols, rows, scan_map)
    results = [None] * len(pieces)
    for n, i in enumerate(used):
        near = dist[n].astype(np.float32)
        best = near.min(0)[idx]
        order = np.argsort(best)[:max(2, top_k)]
        d1 = float(best[order[0]])
        d2 = float(best[order[1]]) if len(order) > 1 else d1 * 2
        out = []
        for j in order[:top_k]:
            cell, d = int(idx[j]), float(best[j])
            out.append({
                "col": cell % cols, "row": cell // cols,
                # rotação no sentido horário que leva a peça endireitada à orientação da arte
                "rotation": int(near[:, cell].argmin()) * 90,
                "distance": d,
                "score": float(np.clip((d2 - d) / max(d2, 1e-6) * 4 + 0.5, 0, 1)) if j == order[0]
                else float(np.clip(0.5 - (d - d1) / max(d1, 1e-6), 0, 1)),
            })
        results[i] = out
    return results
