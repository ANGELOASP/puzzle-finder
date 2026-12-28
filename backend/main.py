import base64, contextvars, gc, hashlib, json, os, threading, time, urllib.error, urllib.request, uuid
# Uma thread só, definida ANTES de carregar o numpy: o servidor tem uma fração de processador e as threads do OpenBLAS
# (uma por núcleo da máquina) disputam entre si e multiplicam o gasto: medir a grade foi de 8 s para 1600 s de processador
for _name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
import cv2, numpy as np
from collections import OrderedDict
from typing import List, Optional
from fastapi import Depends, FastAPI, UploadFile, File, Form, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
import grid_engine
import local_search
import piece_cache
import piece_look
import piece_bank
import hole_ring
from paper import TablePhoto, balance_pieces_on_background
from puzzle_engine import PuzzleEngine

cv2.setNumThreads(1)

# A foto da mesa vai em alta resolução (centenas de peças pequenas): até ~3000 px ≈ 2-5 MB
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
# Lado máximo processado da foto da mesa. O plano gratuito do Render tem 512 MB e o servidor era
# reiniciado por falta de memória (OOM) com fotos de 3000 px: a 2000 px o pico cai de ~470 para ~260 MB
# por foto e o resultado praticamente não muda (a peça tem ~120 px, e a busca usa 16×16)
MAX_TABLE_SIDE = int(os.environ.get("MAX_TABLE_SIDE", "2000"))
# Fotos de peças por busca (ex.: uma folha A4 cheia por foto). O app manda em lotes de PHOTOS_PER_REQUEST
MAX_TABLE_PHOTOS = int(os.environ.get("MAX_TABLE_PHOTOS", "4"))
# Lado (px) da miniatura de cada peça na busca inversa
LOCATE_THUMB = 120

def release_memory():
    """Devolve ao sistema a memória que o Python liberou (o pico das fotos grandes ficaria retido)."""
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass  # fora do Linux/glibc: segue sem


class JobQueue:
    """
    Fila das análises pesadas. O plano gratuito tem pouca memória: várias pessoas buscando ao mesmo tempo não podem
    rodar juntas. Cada análise espera a sua vez (ordem de chegada) e o app mostra a posição (GET /api/queue/{id}).
    """

    def __init__(self, slots):
        self.slots = max(1, slots)
        self.cond = threading.Condition()
        self.waiting = []   # [(ticket, request_id)] na ordem de chegada
        self.running = []

    def run(self, rid, fn):
        ticket = object()
        with self.cond:
            self.waiting.append((ticket, rid))
            self.cond.wait_for(lambda: self.waiting[0][0] is ticket and len(self.running) < self.slots)
            self.waiting.pop(0)
            self.running.append((ticket, rid))
            self.cond.notify_all()
        try:
            return fn()
        finally:
            with self.cond:
                self.running = [t for t in self.running if t[0] is not ticket]
                self.cond.notify_all()

    def busy(self):
        with self.cond:
            return bool(self.waiting or self.running)

    def status(self, rid):
        with self.cond:
            ids = [r for _, r in self.waiting]
            if rid in ids:
                ahead = ids.index(rid) + len(self.running)
                return {"state": "waiting", "ahead": ahead, "waiting": len(ids), "running": len(self.running)}
            running = any(r == rid for _, r in self.running)
            return {"state": "running" if running else "unknown", "ahead": 0, "waiting": len(ids), "running": len(self.running)}


JOB_QUEUE = JobQueue(int(os.environ.get("JOB_SLOTS", "1")))
request_id_var = contextvars.ContextVar("request_id", default=None)


def heavy(fn):
    """Roda a análise na fila (uma por vez) e libera a memória no fim, mesmo se der erro."""
    def run(*args, **kwargs):
        queued_at = time.perf_counter()
        def job():
            started_at = time.perf_counter()
            try:
                result = fn(*args, **kwargs)
                if isinstance(result, dict):
                    timing = dict(result.get("timing") or {})
                    timing["queue_wait_ms"] = round((started_at - queued_at) * 1000, 1)
                    timing["compute_ms"] = round((time.perf_counter() - started_at) * 1000, 1)
                    result["timing"] = timing
                return result
            finally:
                release_memory()
        return JOB_QUEUE.run(request_id_var.get(), job)
    run.__name__ = fn.__name__
    return run


app = FastAPI(title="PuzzleFinder API")

# Muda a cada início do servidor (publicação, falta de memória, volta da hibernação). Vai em toda resposta: por ele o app
# percebe que as comparações guardadas em memória se perderam e as prepara de novo
SERVER_START = uuid.uuid4().hex[:12]


@app.middleware("http")
async def remember_request_id(request, call_next):
    # O app manda um id por pedido para perguntar a posição na fila enquanto espera
    request_id_var.set(request.headers.get("x-request-id"))
    auth = request.headers.get("authorization") or ""
    piece_bank.token_var.set(auth[7:] if auth.lower().startswith("bearer ") else None)
    piece_bank.puzzle_var.set((request.headers.get("x-puzzle-id") or "").lower() or None)
    response = await call_next(request)
    response.headers["X-Server-Start"] = SERVER_START
    return response


@app.get("/api/bank-stats")
async def bank_stats():
    return {**piece_bank.stats, "enabled": piece_bank.ENABLED, "cache": piece_cache.cache.stats()}


@app.get("/api/queue/{request_id}")
async def queue_status(request_id: str):
    return JOB_QUEUE.status(request_id)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
    expose_headers=["X-Server-Start"],
)
engine = PuzzleEngine()

# Login: a API só atende quem tem sessão válida no Supabase Auth (mesmo projeto do frontend).
# URL e anon key são públicas; REQUIRE_AUTH=false desliga a checagem (desenvolvimento local).
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
REQUIRE_AUTH = os.environ.get("REQUIRE_AUTH", "true").lower() != "false"
piece_bank.configure(SUPABASE_URL, SUPABASE_ANON_KEY)
# O scanner manda vários quadros por segundo: guarda tokens já validados por alguns minutos
TOKEN_CACHE_SECONDS = 300
_token_cache = {}
_token_cache_lock = threading.Lock()

def fetch_supabase_user(token: str) -> Optional[dict]:
    req = urllib.request.Request(
        f"{SUPABASE_URL}/auth/v1/user",
        headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None
        raise HTTPException(status_code=503, detail="Não foi possível validar o login agora. Tente de novo.")
    except (urllib.error.URLError, TimeoutError):
        raise HTTPException(status_code=503, detail="Não foi possível validar o login agora. Tente de novo.")

def require_user(authorization: Optional[str] = Header(None)) -> Optional[str]:
    """Dependência: devolve o id do usuário logado (ou None com REQUIRE_AUTH=false)."""
    if not REQUIRE_AUTH:
        return None
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise HTTPException(status_code=503, detail="A autenticação do Supabase não está configurada.")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Faça login para usar o PuzzleFinder.")
    token = authorization[7:].strip()
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with _token_cache_lock:
        cached = _token_cache.get(key)
        if cached and cached[1] > now:
            return cached[0]

    user = fetch_supabase_user(token)
    if not user or not user.get("id"):
        raise HTTPException(status_code=401, detail="Sessão expirada. Entre de novo.")

    with _token_cache_lock:
        if len(_token_cache) > 1000:
            _token_cache.clear()
        _token_cache[key] = (user["id"], now + TOKEN_CACHE_SECONDS)
    return user["id"]

async def read_upload(upload: Optional[UploadFile]) -> Optional[bytes]:
    if upload is None:
        return None
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Imagem muito grande (máx. 12 MB).")
    return data or None

def img_bytes_to_cv2(image_bytes: bytes, max_side: Optional[int] = None):
    np_arr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(status_code=400, detail="Erro ao decodificar a imagem.")
    if max_side and max(img.shape[:2]) > max_side:
        f = max_side / float(max(img.shape[:2]))
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    return img

def parse_points(raw: Optional[str]):
    """'[[x,y],...]' normalizado 0..1 → lista de tuplas (ignora valores inválidos)."""
    if not raw:
        return None
    try:
        pts = [(float(p[0]), float(p[1])) for p in json.loads(raw)]
    except (ValueError, TypeError, IndexError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Pontos inválidos.")
    return [p for p in pts if 0 <= p[0] <= 1 and 0 <= p[1] <= 1] or None

def check_grid(cols: int, rows: int):
    if not (2 <= cols <= 200 and 2 <= rows <= 200):
        raise HTTPException(status_code=400, detail="Grade inválida: colunas e linhas entre 2 e 200.")

def cv2_to_base64_jpeg(cv2_img, quality=85):
    _, buffer = cv2.imencode('.jpg', cv2_img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return base64.b64encode(buffer).decode('utf-8')

@app.get("/")
@app.get("/healthz")
def health():
    return {"status": "online", "message": "PuzzleFinder API online na nuvem!"}

class PhotoRef:
    """Foto que o app não reenviou porque o servidor já separou as peças dela (chave devolvida antes)."""

    def __init__(self, key):
        self.key = key


async def read_tables(table_file, table_files, photo_refs=None):
    """
    Fotos das peças: `table_file` (uma) e/ou `table_files` (várias). Com `photo_refs` (JSON), a ordem das fotos vem
    dele: [{"upload": i}] pega o i-ésimo arquivo enviado e [{"key": "..."}] usa uma foto já guardada no cache.
    """
    uploads = ([table_file] if table_file is not None else []) + list(table_files or [])
    refs = None
    if photo_refs:
        try:
            refs = json.loads(photo_refs)
            assert isinstance(refs, list) and all(isinstance(r, dict) for r in refs)
        except (ValueError, AssertionError):
            raise HTTPException(status_code=400, detail="Referência de fotos inválida.")
    if (len(refs) if refs is not None else len(uploads)) > MAX_TABLE_PHOTOS:
        raise HTTPException(status_code=400, detail=f"Envie no máximo {MAX_TABLE_PHOTOS} fotos de peças por busca.")
    data = [await read_upload(u) for u in uploads]
    if refs is None:
        tables = [b for b in data if b]
    else:
        tables = []
        for r in refs:
            if isinstance(r.get("key"), str):
                tables.append(PhotoRef(r["key"]))
            elif isinstance(r.get("upload"), int) and 0 <= r["upload"] < len(data) and data[r["upload"]]:
                tables.append(data[r["upload"]])
            else:
                raise HTTPException(status_code=400, detail="Referência de fotos inválida.")
    if not tables:
        raise HTTPException(status_code=400, detail="Envie ao menos uma foto das peças.")
    return tables


async def read_art(box_file, box_key):
    """
    Arte da caixa: o arquivo, ou a chave de uma arte que o servidor já recebeu (o app a reenviava em todo lote).
    Devolve (bytes, chave); chave desconhecida → 409 e o app manda o arquivo.
    """
    data = await read_upload(box_file) if box_file is not None else None
    if data is not None:
        return data, piece_cache.art_cache.put(data)
    if box_key:
        data = piece_cache.art_cache.get(box_key)
        if data is None:
            raise HTTPException(status_code=409, detail={"missing": [], "missing_box": box_key})
        return data, box_key
    raise HTTPException(status_code=400, detail="Envie a arte.")


def segment_tables(tables, piece_mm=None, need_image=False, allow_empty=False):
    """
    Cada foto: acha a folha A4 (endireita, balanço de branco, escala) e separa as peças.
    Cada peça ganha "photo" (índice da foto) e, com folha e tamanho da peça conhecidos, "body_px".
    Foto já separada antes vem do cache (piece_cache) e não é segmentada de novo. `need_image`: quem vai desenhar
    na foto precisa da imagem, que o cache não guarda (nesse caso o cache só é preenchido, nunca lido).
    """
    suffix = "-" + ("x" if not piece_mm else f"{piece_mm:.2f}") + f"-{MAX_TABLE_SIDE}"
    # Antes de qualquer trabalho: as fotos que o app não reenviou precisam estar no cache (senão ele reenvia)
    def known(t):
        # Foto que o app não reenviou: está no cache em memória ou, depois de um reinício, no banco de peças
        return piece_cache.cache.has(t.key) or piece_bank.load(t.key)

    missing = [t.key for t in tables if isinstance(t, PhotoRef) and (need_image or not t.key.endswith(suffix) or not known(t))]
    if missing:
        raise HTTPException(status_code=409, detail={"missing": missing})
    photos, pieces = [], []
    for i, data in enumerate(tables):
        hit = None
        if isinstance(data, PhotoRef):
            hit = piece_cache.cache.get(data.key)
            if hit is None:  # saiu do cache entre a checagem e agora
                raise HTTPException(status_code=409, detail={"missing": [data.key]})
        else:
            key = piece_cache.photo_key(data, piece_mm, MAX_TABLE_SIDE)
            if not need_image:
                hit = piece_cache.cache.get(key)
                if hit is None and piece_bank.load(key):  # já separada antes (outro aparelho, ou antes de um reinício)
                    hit = piece_cache.cache.get(key)
        if hit is not None:
            photo, found = hit
        else:
            photo = TablePhoto(img_bytes_to_cv2(data, MAX_TABLE_SIDE))
            found = engine.segment_table_pieces(photo.image)
            # Branco de referência: a folha A4 inteira (já corrigida na foto endireitada) ou o papel/mesa
            # clara em volta das peças quando a folha ocupa a foto toda (o padrão)
            photo.white_ref = photo.on_paper or balance_pieces_on_background(photo.image, found) is not None
            for p in found:
                if photo.px_per_mm and piece_mm:
                    p["body_px"] = piece_mm * photo.px_per_mm
            photo.pieces = len(found)
            photo.key = key
            piece_cache.cache.put(key, photo, found)
            if not need_image:
                piece_bank.save_async(key)
            if not need_image:
                # Usa a mesma versão (comprimida) que as próximas buscas vão ler do cache: o resultado de uma busca
                # não depende de a foto já estar guardada ou não
                again = piece_cache.cache.get(key)
                if again is not None:
                    photo, found = again
        for p in found:
            p["photo"] = i
        photos.append(photo)
        pieces += found
    if not pieces and not allow_empty:
        raise HTTPException(status_code=404, detail="Nenhuma peça encontrada nas fotos. Espalhe as peças sobre uma folha A4 branca, sem encostar umas nas outras.")
    return photos, pieces


def piece_location(photos, piece):
    """bbox e centro da peça na foto ORIGINAL (o scanner ao vivo desenha sobre o vídeo)."""
    photo = photos[piece["photo"]]
    (cx, cy), = photo.to_original([piece["centroid"]])
    return photo.bbox_to_original(piece["bbox"]), [int(round(cx)), int(round(cy))]


# Pares peça ↔ célula confirmados que o app manda para calibrar a cor (os mais recentes valem)
CALIB_MAX = 80


def parse_calib(calib, cols, rows):
    """Lista de dict(col, row, rotation, desc) a partir do JSON do app; entradas inválidas são ignoradas."""
    if not calib:
        return []
    try:
        items = json.loads(calib)
    except ValueError:
        raise HTTPException(status_code=400, detail="Calibração de cor inválida.")
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="Calibração de cor inválida.")
    out = []
    for it in items[-CALIB_MAX:]:
        if not isinstance(it, dict):
            continue
        col, row, rot, sig = it.get("col"), it.get("row"), it.get("rotation"), it.get("sig")
        if not (isinstance(col, int) and isinstance(row, int) and 0 <= col < cols and 0 <= row < rows
                and rot in (0, 90, 180, 270) and isinstance(sig, str)):
            continue
        desc = grid_engine.parse_signature(sig)
        if desc is not None:
            out.append({"col": col, "row": row, "rotation": rot, "desc": desc})
    return out


def parse_placed(placed, cols, rows):
    """Casas já confirmadas, "célula:giro" separadas por vírgula → {célula: giro}; entradas inválidas são ignoradas."""
    out = {}
    for item in (placed or "").split(",")[:cols * rows]:
        cell, _, turn = item.partition(":")
        if cell.isdecimal() and int(cell) < cols * rows and turn in ("0", "90", "180", "270"):
            out[int(cell)] = int(turn)
    return out


# Grade já medida de cada arte (ver grid_engine.align_grid): os lotes da mesma busca usam a mesma, sem medir de novo
ALIGN_TRIES = 4
_grids = OrderedDict()


def aligned_art(box, art_key, cols, rows, pieces, pairs, photo_keys=None, placed=None, checked=False):
    """
    (arte na grade real, correção para o app ou None, grade conferida?). Os cantos que o usuário marcou raramente batem
    com as peças; o app recebe os cantos corrigidos e passa a usá-los no mapa e nos recortes também. `checked`: o app
    avisa que esta grade já foi conferida numa busca anterior, e ela não é medida de novo (era 40% da 1ª busca). `photo_keys`: fotos deste lote; as que
    já não serviram para medir a grade não são tentadas de novo.
    """
    if checked:
        return box, None, True
    key = (art_key, cols, rows, bool(pairs), bool(placed))
    known = _grids.get(key)
    tried = known["tried"] if known else []
    if known is None or known["grid"] is None and len(tried) < ALIGN_TRIES and (photo_keys is None or photo_keys not in tried):
        known = {"grid": grid_engine.align_grid(box, cols, rows, pieces, pairs, placed), "tried": tried + [photo_keys]}
        if art_key:
            _grids[key] = known
            while len(_grids) > 16:
                _grids.popitem(last=False)
    grid = known["grid"]
    if not grid or not grid["moved"]:
        return box, None, bool(grid and grid["sure"])
    return grid_engine.warp_grid(box, grid["corners"]), {"corners": grid["corners"], "sure": grid["sure"]}, grid["sure"]


# Comparações prontas (grid_engine.FitTable) das últimas buscas. A comparação de um lote de fotos vale para qualquer célula:
# sem isto, cada "Achar uma peça" refazia a conta inteira (quase todo o tempo da busca no servidor gratuito).
FIT_CACHE_MB = float(os.environ.get("FIT_CACHE_MB", "40"))
# Cada peça confirmada muda uma célula do mapa e um par da calibração, o que quase não mexe na comparação: só depois de
# tantas mudanças ela é refeita
FIT_MAX_CHANGES = 10
_fits = OrderedDict()


def fit_key(art_key, cols, rows, grid_fix, photos):
    """Chave da comparação guardada, ou None quando não dá para reconhecer a arte ou as fotos."""
    keys = tuple(getattr(p, "key", None) for p in photos)
    if not art_key or None in keys:
        return None
    return art_key, cols, rows, repr(grid_fix and grid_fix["corners"]), keys


def pair_ids(pairs):
    return {(p["col"], p["row"], p["rotation"]) for p in pairs or []}


def stored_fit(key, scan_map, pairs):
    """Comparação guardada que ainda vale para este mapa e estas confirmações, ou None."""
    known = _fits.get(key) if key else None
    if known is None:
        return None
    before, now = known["map"] or "", scan_map or ""
    pairs = pair_ids(pairs)
    if len(before) != len(now) or known["pairs"] and not pairs:  # não: o usuário mandou esquecer o ajuste de cor
        return None
    if sum(a != b for a, b in zip(before, now)) > FIT_MAX_CHANGES or len(known["pairs"] ^ pairs) > FIT_MAX_CHANGES:
        return None
    _fits.move_to_end(key)
    return known


def store_fit(key, table, scan_map, pairs, calib_used, color_used):
    known = {"table": table, "map": scan_map, "pairs": pair_ids(pairs), "calib_used": calib_used, "color_used": color_used}
    if key and table.nbytes <= FIT_CACHE_MB * 1e6:
        _fits.pop(key, None)
        _fits[key] = known
        while sum(k["table"].nbytes for k in _fits.values()) > FIT_CACHE_MB * 1e6:
            _fits.popitem(last=False)
    return known


def ready_fit(box, art_key, cols, rows, photos, pieces, scan_map, pairs, placed, checked, timing, reuse=True):
    """
    Comparação de todas as peças destas fotos com a arte, guardada de uma busca (ou preparação) anterior ou feita agora.
    Devolve (comparação, correção da grade, grade conferida?). `reuse=False`: peças que não vieram do cache.
    """
    started = time.perf_counter()
    box, grid_fix, grid_checked = aligned_art(box, art_key, cols, rows, pieces, pairs, [p.key for p in photos], placed, checked)
    timing["align_grid_ms"] = round((time.perf_counter() - started) * 1000, 1)
    started = time.perf_counter()
    key = fit_key(art_key, cols, rows, grid_fix, photos) if reuse else None
    fit = stored_fit(key, scan_map, pairs)
    timing["fit_reused"] = fit is not None
    if fit is None:
        color_tf = grid_engine.color_normalizer(pieces, box, cols, rows, scan_map)
        color_tf, calib_used = grid_engine.calibrated_normalizer(color_tf, box, cols, rows, pairs)
        used, dist, _, flats_ok = grid_engine.fit_pieces(box, cols, rows, pieces, scan_map, color_tf)
        fit = store_fit(key, grid_engine.FitTable(used, dist, flats_ok), scan_map, pairs, calib_used, color_tf is not None)
    timing["compare_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return fit, grid_fix, grid_checked


def piece_thumb(piece):
    """Miniatura JPEG (base64) da peça endireitada, com o fundo da foto em volta."""
    img = piece["upright"] if piece.get("upright") is not None else piece["crop"]
    s = LOCATE_THUMB / float(max(img.shape[:2]))
    img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return cv2_to_base64_jpeg(img, quality=80)


def photos_summary(photos):
    # `key`: com ela o app pode pedir a mesma foto de novo sem reenviá-la (ver piece_cache)
    return [{"frame_size": list(p.original_size), "on_paper": p.on_paper, "white_ref": p.white_ref,
             "pieces": p.pieces, "key": getattr(p, "key", None)} for p in photos]


def fit_jpeg(img, max_side=2000):
    if max(img.shape[:2]) > max_side:
        f = max_side / float(max(img.shape[:2]))
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    return cv2_to_base64_jpeg(img)


@app.post("/api/find-piece")
async def find_piece(
    table_file: Optional[UploadFile] = File(None),
    table_files: Optional[List[UploadFile]] = File(None),
    box_file: Optional[UploadFile] = File(None),
    board_file: Optional[UploadFile] = File(None),
    target_x_ratio: Optional[float] = Form(None),
    target_y_ratio: Optional[float] = Form(None),
    board_x_ratio: Optional[float] = Form(None),
    board_y_ratio: Optional[float] = Form(None),
    total_pieces: Optional[int] = Form(None),
    annotate: bool = Form(True),
    user_id: Optional[str] = Depends(require_user),
):
    tables = await read_tables(table_file, table_files)
    board_bytes = await read_upload(board_file)
    box_bytes = await read_upload(box_file)

    # OpenCV é CPU-bound: roda fora do event loop para não travar outras requisições
    return await run_in_threadpool(
        heavy(process_find_piece), tables, box_bytes, board_bytes,
        target_x_ratio, target_y_ratio, board_x_ratio, board_y_ratio, total_pieces, annotate,
    )

def process_find_piece(tables, box_bytes, board_bytes,
                       target_x_ratio, target_y_ratio, board_x_ratio, board_y_ratio,
                       total_pieces, annotate):
    timing = {}
    stage_started = time.perf_counter()
    # 1. Separa as peças soltas de todas as fotos
    photos, pieces = segment_tables(tables, need_image=True)
    timing["segment_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)

    box_patch = None
    slot_contour = None
    slot_roi_b64 = None

    # 2. Se o usuário enviou a foto do tabuleiro montado: extrai o formato do buraco
    if board_bytes is not None and board_x_ratio is not None and board_y_ratio is not None:
        board_bgr = img_bytes_to_cv2(board_bytes)
        hb, wb = board_bgr.shape[:2]
        slot_contour, roi_vis = engine.extract_slot_from_board(
            board_bgr, int(board_x_ratio * wb), int(board_y_ratio * hb))
        if roi_vis is not None and annotate:
            slot_roi_b64 = cv2_to_base64_jpeg(roi_vis)

    # 3. Se enviou a imagem da caixa com o ponto marcado: recorta a região correspondente da arte
    if box_bytes is not None and target_x_ratio is not None and target_y_ratio is not None:
        box_bgr = img_bytes_to_cv2(box_bytes)
        box_patch = engine.extract_box_patch(box_bgr, target_x_ratio, target_y_ratio, total_pieces)

    if box_patch is None and slot_contour is None:
        raise HTTPException(status_code=400, detail="Marque o buraco no tabuleiro ou o ponto na imagem da caixa.")

    # 4. Encontra a melhor peça combinando Formato das Bordas + Textura da Arte
    stage_started = time.perf_counter()
    match = engine.match_target(box_patch, pieces, slot_contour=slot_contour)
    timing["match_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    if not match:
        raise HTTPException(status_code=404, detail="Não foi possível identificar a peça procurada.")

    best_piece = match["piece"]
    shape_sim = match["shape_similarity"]
    bbox, centroid = piece_location(photos, best_piece)
    result = {
        "piece_id": best_piece["id"],
        "pieces_detected": len(pieces),
        "rotation_deg": match["rotation"],
        "confident": match["confident"],
        "score": round(match["score"] * 100, 1),
        "shape_similarity": round(shape_sim * 100, 1) if shape_sim else None,
        "photo": best_piece["photo"],
        "centroid": centroid,
        "bbox": bbox,
        "frame_size": list(photos[best_piece["photo"]].original_size),
        "photos": photos_summary(photos),
        "timing": timing,
    }
    # O scanner em tempo real só precisa das coordenadas: pular as imagens economiza banda a cada quadro
    if annotate:
        annotated_table = engine.draw_highlight(
            photos[best_piece["photo"]].image, best_piece, match["rotation"], confident=match["confident"])
        result["piece_crop_base64"] = cv2_to_base64_jpeg(best_piece["crop"])
        result["annotated_table_base64"] = fit_jpeg(annotated_table)
        result["slot_roi_base64"] = slot_roi_b64
    return result


@app.post("/api/scan-board")
async def scan_board(
    box_file: UploadFile = File(...),
    board_file: UploadFile = File(...),
    cols: int = Form(...),
    rows: int = Form(...),
    margin: float = Form(0.0),
    mat_points: Optional[str] = Form(None),
    user_id: Optional[str] = Depends(require_user),
):
    """
    Mapa do tabuleiro: recebe a arte e o tabuleiro já retificados pelo app (cols × rows células;
    o tabuleiro com `margin` células de mesa em volta) e diz quais células estão montadas.
    """
    check_grid(cols, rows)
    box_bytes, board_bytes = await read_upload(box_file), await read_upload(board_file)
    if box_bytes is None or board_bytes is None:
        raise HTTPException(status_code=400, detail="Envie a arte e a foto do tabuleiro.")
    points = parse_points(mat_points)
    return await run_in_threadpool(heavy(process_scan), box_bytes, board_bytes, cols, rows, max(0.0, min(3.0, margin)), points)

def process_scan(box_bytes, board_bytes, cols, rows, margin, points):
    box = img_bytes_to_cv2(box_bytes)
    board = img_bytes_to_cv2(board_bytes)
    res = grid_engine.scan_board(box, board, cols, rows, margin, mat_points=points)
    placed = res["placed"]
    overlay = grid_engine.draw_scan(board, cols, rows, margin, placed)
    if max(overlay.shape[:2]) > 1600:
        f = 1600.0 / max(overlay.shape[:2])
        overlay = cv2.resize(overlay, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    n_placed = int(placed.sum())
    return {
        "cols": cols,
        "rows": rows,
        # Linha por linha, de cima para baixo: '1' montada, '0' vazia
        "placed_map": "".join("1" if v else "0" for v in placed.reshape(-1)),
        "placed": n_placed,
        "missing": cols * rows - n_placed,
        "total": cols * rows,
        "mat_found": res["mat_found"],
        "confidence": round(float(res["confidence"].mean()), 3),
        "overlay_base64": cv2_to_base64_jpeg(overlay),
    }


@app.post("/api/locate-pieces")
async def locate_pieces(
    table_files: Optional[List[UploadFile]] = File(None),
    table_file: Optional[UploadFile] = File(None),
    box_file: Optional[UploadFile] = File(None),
    box_key: Optional[str] = Form(None),
    cols: int = Form(...),
    rows: int = Form(...),
    scan_map: Optional[str] = Form(None),
    piece_mm: Optional[float] = Form(None),
    top_k: int = Form(5),
    calib: Optional[str] = Form(None),
    placed: Optional[str] = Form(None),
    grid_checked: bool = Form(False),
    photo_refs: Optional[str] = Form(None),
    user_id: Optional[str] = Depends(require_user),
):
    """
    Busca inversa: para CADA peça solta das fotos, as células (entre as que faltam no `scan_map`)
    onde ela mais provavelmente vai, com a rotação. É o caminho "fotografei estas peças: onde vão?".
    """
    check_grid(cols, rows)
    tables = await read_tables(table_file, table_files, photo_refs)
    box_bytes, art_key = await read_art(box_file, box_key)
    if piece_mm is not None and not (3.0 <= piece_mm <= 100.0):
        piece_mm = None
    pairs = parse_calib(calib, cols, rows)
    result = await run_in_threadpool(heavy(process_locate_pieces), tables, box_bytes, cols, rows, scan_map, piece_mm,
                                     max(1, min(10, top_k)), pairs, art_key, parse_placed(placed, cols, rows), grid_checked)
    result["box_key"] = art_key
    return result


@app.post("/api/prepare")
async def prepare(
    table_files: Optional[List[UploadFile]] = File(None),
    box_file: Optional[UploadFile] = File(None),
    box_key: Optional[str] = Form(None),
    cols: int = Form(...),
    rows: int = Form(...),
    scan_map: Optional[str] = Form(None),
    piece_mm: Optional[float] = Form(None),
    calib: Optional[str] = Form(None),
    placed: Optional[str] = Form(None),
    grid_checked: bool = Form(False),
    photo_refs: Optional[str] = Form(None),
    user_id: Optional[str] = Depends(require_user),
):
    """
    Adianta a comparação destas fotos enquanto o usuário ainda escolhe a peça: a busca seguinte já a encontra pronta.
    Nunca entra na fila: com o servidor ocupado responde 503 e o app tenta mais tarde.
    """
    check_grid(cols, rows)
    if JOB_QUEUE.busy():
        raise HTTPException(status_code=503, detail="Servidor ocupado com outra busca.")
    tables = await read_tables(None, table_files, photo_refs)
    box_bytes, art_key = await read_art(box_file, box_key)
    if piece_mm is not None and not (3.0 <= piece_mm <= 100.0):
        piece_mm = None
    result = await run_in_threadpool(heavy(process_prepare), tables, box_bytes, cols, rows, scan_map, piece_mm,
                                     parse_calib(calib, cols, rows), art_key, parse_placed(placed, cols, rows), grid_checked)
    result["box_key"] = art_key
    return result


def process_prepare(tables, box_bytes, cols, rows, scan_map, piece_mm, pairs, art_key, placed, checked):
    timing = {}
    photos, pieces = segment_tables(tables, piece_mm)
    _, grid_fix, sure = ready_fit(img_bytes_to_cv2(box_bytes), art_key, cols, rows, photos, pieces, scan_map, pairs, placed,
                                  checked, timing)
    return {"pieces_detected": len(pieces), "photos": photos_summary(photos), "grid_fix": grid_fix, "grid_checked": sure,
            "timing": timing}


def process_locate_pieces(tables, box_bytes, cols, rows, scan_map, piece_mm, top_k, pairs=None, art_key=None,
                          placed=None, checked=False):
    box = img_bytes_to_cv2(box_bytes)
    photos, pieces = segment_tables(tables, piece_mm)
    timing = {}
    fit, grid_fix, grid_checked = ready_fit(box, art_key, cols, rows, photos, pieces, scan_map, pairs, placed, checked, timing)
    located = grid_engine.locate_pieces(box, cols, rows, pieces, scan_map, top_k=top_k, table=fit["table"])
    out = []
    for i, (p, cands) in enumerate(zip(pieces, located)):
        if not cands:
            continue
        bbox, centroid = piece_location(photos, p)
        shapes = grid_engine.side_shapes(p.get("upright_mask"))
        out.append({
            "id": i,
            "photo": p["photo"],
            "bbox": bbox,
            "centroid": centroid,
            # Peça endireitada (é ela que a rotação dos candidatos gira)
            "thumb_base64": piece_thumb(p),
            # Assinatura de cor: o app guarda a das peças confirmadas e manda de volta em `calib`
            "sig": grid_engine.piece_signature(p),
            "sides": shapes,
            # Aparência para o banco de peças: cores com nome, claro/escuro, liso/desenho e tamanho do corpo na miniatura
            "look": piece_look.describe(p),
            "candidates": [{
                "col": c["col"], "row": c["row"], "rotation_deg": c["rotation"],
                "score": round(c["score"] * 100, 1),
                # Diferença média de cor (Lab) com a célula: o app usa para dar cada célula a uma peça só
                "distance": round(c["distance"], 2),
            } for c in cands],
            "confident": cands[0]["score"] >= grid_engine.LOCATE_CONFIDENT,
        })
    return {
        "pieces": out,
        "grid_fix": grid_fix,
        "grid_checked": grid_checked,
        "timing": timing,
        "pieces_detected": len(pieces),
        "calibration": {"pairs": fit["calib_used"], "color_normalizer_used": fit["color_used"]},
        "photos": photos_summary(photos),
        "missing_cells": scan_map.count("0") if scan_map and len(scan_map) == cols * rows else cols * rows,
    }


@app.post("/api/count-pieces")
async def count_pieces(
    table_file: Optional[UploadFile] = File(None),
    table_files: Optional[List[UploadFile]] = File(None),
    photo_refs: Optional[str] = Form(None),
    piece_mm: Optional[float] = Form(None),
    user_id: Optional[str] = Depends(require_user),
):
    """
    Conta as peças achadas em cada foto e devolve onde está cada uma (caixa e centro na foto ORIGINAL), para o app
    desenhar a contagem sobre a foto e o usuário conferir com as peças que ele pôs na folha.
    """
    tables = await read_tables(table_file, table_files, photo_refs)
    if piece_mm is not None and not (3.0 <= piece_mm <= 100.0):
        piece_mm = None
    return await run_in_threadpool(heavy(process_count), tables, piece_mm)


def process_count(tables, piece_mm):
    photos, pieces = segment_tables(tables, piece_mm, allow_empty=True)
    boxes = [[] for _ in photos]
    for p in pieces:
        bbox, centroid = piece_location(photos, p)
        boxes[p["photo"]].append({"bbox": bbox, "centroid": centroid, "area": round(float(p.get("area") or 0))})
    summary = photos_summary(photos)
    for info, found in zip(summary, boxes):
        info["count"] = len(found)
        info["found"] = found
    return {"photos": summary, "total": len(pieces)}


@app.post("/api/hole-shape")
async def hole_shape(
    hole_file: UploadFile = File(...),
    seed_x: float = Form(0.5),
    seed_y: float = Form(0.5),
    box_file: Optional[UploadFile] = File(None),
    box_key: Optional[str] = Form(None),
    cols: Optional[int] = Form(None),
    rows: Optional[int] = Form(None),
    col: Optional[int] = Form(None),
    row: Optional[int] = Form(None),
    scan_map: Optional[str] = Form(None),
    aspect: float = Form(1.0),
    user_id: Optional[str] = Depends(require_user),
):
    """Mede só o buraco (formato dos 4 lados e onde ele está na imagem): resposta na hora, sem comparar com as peças."""
    data = await read_upload(hole_file)
    if data is None:
        raise HTTPException(status_code=400, detail="Envie a foto do buraco.")
    # Com a arte e a célula, devolve também as vizinhas reais como pares de calibração de cor (hole_ring)
    box_bytes, new_key = None, None
    if None not in (cols, rows, col, row) and (box_file is not None or box_key):
        check_grid(cols, rows)
        box_bytes, new_key = await read_art(box_file, box_key)
    return await run_in_threadpool(process_hole_shape, data, (seed_x, seed_y), box_bytes, new_key, cols, rows, col, row, scan_map,
                                   max(0.5, min(2.0, aspect)))


def process_hole_shape(data, seed, box_bytes=None, box_key=None, cols=None, rows=None, col=None, row=None, scan_map=None, aspect=1.0):
    img = img_bytes_to_cv2(data, 1600)
    try:
        hole = local_search.segment_hole(img, seed)
    except local_search.HoleError as err:
        raise HTTPException(status_code=422, detail=str(err))
    ys, xs = np.nonzero(hole["mask"])
    h, w = hole["mask"].shape[:2]
    ring = None
    if box_bytes is not None:
        try:
            ring = hole_ring.neighbour_pairs(hole, img_bytes_to_cv2(box_bytes), cols, rows, col, row, scan_map, aspect)
        except Exception:  # a calibração é um extra: nunca derruba a medição do buraco
            ring = None
    return {
        "ring": ring,
        "box_key": box_key,
        "shapes": hole["shapes"],
        "box": [float(xs.min()) / w, float(ys.min()) / h, float(xs.max() + 1) / w, float(ys.max() + 1) / h],
        "preview_base64": cv2_to_base64_jpeg(local_search.draw_hole(hole), quality=80),
    }


@app.post("/api/local-search")
async def local_search_endpoint(
    hole_file: UploadFile = File(...),
    table_file: Optional[UploadFile] = File(None),
    table_files: Optional[List[UploadFile]] = File(None),
    photo_refs: Optional[str] = Form(None),
    piece_mm: Optional[float] = Form(None),
    seed_x: Optional[float] = Form(None),
    seed_y: Optional[float] = Form(None),
    top_k: int = Form(5),
    box_file: Optional[UploadFile] = File(None),
    box_key: Optional[str] = Form(None),
    cols: Optional[int] = Form(None),
    rows: Optional[int] = Form(None),
    col: Optional[int] = Form(None),
    row: Optional[int] = Form(None),
    scan_map: Optional[str] = Form(None),
    calib: Optional[str] = Form(None),
    placed: Optional[str] = Form(None),
    grid_checked: bool = Form(False),
    turn: Optional[int] = Form(None),
    user_id: Optional[str] = Depends(require_user),
):
    """
    Busca local: a foto de perto de UM buraco (com as peças vizinhas em volta) contra as peças soltas das fotos. Mede o
    formato exato do buraco e compara as cores da borda das vizinhas com as da borda de cada peça (ver local_search).
    `seed_x`/`seed_y` (0..1): ponto dentro do buraco; sem eles, o centro da foto.
    Com a arte e a célula (`box_file`/`box_key`, `cols`, `rows`, `col`, `row`, como em /api/find-cell), a arte escolhe a peça
    e o contorno do buraco desempata; o giro das candidatas passa a ser em relação à arte (`art_used`). `turn`: giro horário
    que põe a foto na posição da arte (0/90/180/270), se conhecido (ver /api/hole-shape).
    """
    tables = await read_tables(table_file, table_files, photo_refs)
    hole_bytes = await read_upload(hole_file)
    if hole_bytes is None:
        raise HTTPException(status_code=400, detail="Envie a foto do buraco.")
    if piece_mm is not None and not (3.0 <= piece_mm <= 100.0):
        piece_mm = None
    seed = (seed_x, seed_y) if seed_x is not None and seed_y is not None else None
    art = None
    if None not in (cols, rows, col, row) and (box_file is not None or box_key):
        check_grid(cols, rows)
        if not (0 <= col < cols and 0 <= row < rows):
            raise HTTPException(status_code=400, detail="Peça fora da grade.")
        box_bytes, art_key = await read_art(box_file, box_key)
        art = dict(box_bytes=box_bytes, art_key=art_key, cols=cols, rows=rows, col=col, row=row, scan_map=scan_map,
                   pairs=parse_calib(calib, cols, rows), placed=parse_placed(placed, cols, rows), checked=grid_checked,
                   turn=turn if turn in (0, 90, 180, 270) else None)
    return await run_in_threadpool(heavy(process_local_search), tables, hole_bytes, seed, piece_mm,
                                   max(1, min(10, top_k)), art)


def rank_hole_with_art(hole, photos, pieces, top_k, art, timing):
    """
    Candidatas ao buraco escolhidas pela arte, com o contorno como desempate. Devolve (candidatas, campos da resposta);
    cada candidata traz `rotation` (na foto do buraco, para desenhar o encaixe) e `art_rotation`.
    """
    cols, rows = art["cols"], art["rows"]
    fit, grid_fix, checked = ready_fit(img_bytes_to_cv2(art["box_bytes"]), art["art_key"], cols, rows, photos, pieces,
                                       art["scan_map"], art["pairs"], art["placed"], art["checked"], timing)
    ref = local_search.HoleReference(hole)
    ious = local_search.outline_ious(ref, pieces)
    ranked = grid_engine.rank_cell(fit["table"], grid_engine.missing_cells(cols, rows, art["scan_map"]),
                                   art["row"] * cols + art["col"], pieces, top_k=top_k,
                                   outline=local_search.outline_weights(ious, art["turn"]))
    index = {id(p): i for i, p in enumerate(pieces)}
    out = []
    for c in ranked:
        i = index[id(c["piece"])]
        on_photo = int(ious[i].argmax()) * 90 if art["turn"] is None else (c["rotation"] - art["turn"]) % 360
        out.append({"index": i, "rotation": on_photo, "art_rotation": c["rotation"], "score": c["score"],
                    "shape_ok": c["shape_ok"], "flats_ok": c["flats_ok"], "iou": float(ious[i, on_photo // 90]), "edge": None,
                    "cost": 1.0 - c["score"], "offset": local_search.light_offset(ref, pieces[i], on_photo)})
    return out, {"art_used": True, "confident": grid_engine.is_confident(ranked), "box_key": art["art_key"],
                 "grid_fix": grid_fix, "grid_checked": checked,
                 "calibration": {"pairs": fit["calib_used"], "color_normalizer_used": fit["color_used"]}}


def process_local_search(tables, hole_bytes, seed, piece_mm, top_k, art=None):
    timing = {}
    stage_started = time.perf_counter()
    hole_img = img_bytes_to_cv2(hole_bytes, 1600)
    timing["decode_hole_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    stage_started = time.perf_counter()
    try:
        hole = local_search.segment_hole(hole_img, seed)
    except local_search.HoleError as err:
        raise HTTPException(status_code=422, detail=str(err))
    timing["segment_hole_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    stage_started = time.perf_counter()
    photos, pieces = segment_tables(tables, piece_mm)
    timing["segment_tables_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    stage_started = time.perf_counter()
    extra = {}
    if art is None:
        ranked = local_search.search(hole, pieces, top_k=top_k)
    else:
        ranked, extra = rank_hole_with_art(hole, photos, pieces, top_k, art, timing)
    timing["rank_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    if not ranked:
        raise HTTPException(status_code=404, detail="Nenhuma peça das fotos coube nesse buraco. Confira se o buraco está bem enquadrado.")
    stage_started = time.perf_counter()
    candidates = []
    for i, c in enumerate(ranked):
        piece = pieces[c["index"]]
        bbox, centroid = piece_location(photos, piece)
        candidates.append({
            "rank": i + 1,
            "photo": piece["photo"],
            "bbox": bbox,
            "centroid": centroid,
            "rotation_deg": c.get("art_rotation", c["rotation"]),
            "score": round(c["score"] * 100, 1),
            "shape_ok": c["shape_ok"],
            "edge_ok": c.get("flats_ok"),
            "overlap": round(c["iou"] * 100, 1),
            "edge": None if c["edge"] is None else round(c["edge"], 2),
            # Custo da comparação: com mais de um lote de fotos, o app junta os lotes por ele
            "cost": round(c["cost"], 4),
            "thumb_base64": piece_thumb(piece),
            "sig": grid_engine.piece_signature(piece),
            # A peça desenhada dentro da foto do buraco, no giro certo: dá para conferir com os olhos
            "fit_base64": cv2_to_base64_jpeg(local_search.render_fit(hole, piece, c["rotation"], c["offset"]), quality=82),
        })
    timing["serialize_candidates_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    return {
        "candidates": candidates,
        "confident": ranked[0]["score"] >= local_search_confident(),
        "hole": {"shapes": hole["shapes"]},
        "hole_preview_base64": cv2_to_base64_jpeg(local_search.draw_hole(hole), quality=80),
        "pieces_detected": len(pieces),
        "photos": photos_summary(photos),
        "timing": timing,
        **extra,
    }


def local_search_confident():
    """Nota (0..1) da 1ª colocada a partir da qual ela vem como "muito provável" (medido no gabarito sintético)."""
    return 0.9


@app.post("/api/find-cell")
async def find_cell(
    table_file: Optional[UploadFile] = File(None),
    table_files: Optional[List[UploadFile]] = File(None),
    box_file: Optional[UploadFile] = File(None),
    box_key: Optional[str] = Form(None),
    cols: int = Form(...),
    rows: int = Form(...),
    col: int = Form(...),
    row: int = Form(...),
    top_k: int = Form(5),
    annotate: bool = Form(True),
    hole_file: Optional[UploadFile] = File(None),
    scan_map: Optional[str] = Form(None),
    piece_mm: Optional[float] = Form(None),
    calib: Optional[str] = Form(None),
    placed: Optional[str] = Form(None),
    grid_checked: bool = Form(False),
    photo_refs: Optional[str] = Form(None),
    user_id: Optional[str] = Depends(require_user),
):
    """
    Busca a peça da célula (col, row) da arte retificada entre as peças soltas das fotos.
    - `table_file`/`table_files`: uma ou várias fotos das peças (de preferência sobre folha A4).
    - `hole_file` (opcional): o tabuleiro endireitado em volta da célula vazia (3 × 3 células, ela no
      meio) — o formato do buraco filtra as peças pelas abas e encaixes.
    - `scan_map` (opcional): mapa do último escaneamento ('1' montada, '0' faltando) — as cores da
      arte das células que faltam viram a referência para normalizar as cores das fotos.
    - `piece_mm` (opcional): largura de uma peça em mm (largura do quebra-cabeça / colunas); com a
      folha A4 na foto, dá o tamanho exato de cada peça em px.
    """
    check_grid(cols, rows)
    if not (0 <= col < cols and 0 <= row < rows):
        raise HTTPException(status_code=400, detail="Peça fora da grade.")
    tables = await read_tables(table_file, table_files, photo_refs)
    box_bytes, art_key = await read_art(box_file, box_key)
    hole_bytes = await read_upload(hole_file)
    if piece_mm is not None and not (3.0 <= piece_mm <= 100.0):
        piece_mm = None
    pairs = parse_calib(calib, cols, rows)
    result = await run_in_threadpool(heavy(process_find_cell), tables, box_bytes, cols, rows, col, row,
                                     max(1, min(10, top_k)), annotate, hole_bytes, scan_map, piece_mm, pairs, art_key,
                                     parse_placed(placed, cols, rows), grid_checked)
    result["box_key"] = art_key
    return result

def process_find_cell(tables, box_bytes, cols, rows, col, row, top_k, annotate,
                      hole_bytes=None, scan_map=None, piece_mm=None, pairs=None, art_key=None, placed=None, checked=False):
    timing = {}
    stage_started = time.perf_counter()
    box = img_bytes_to_cv2(box_bytes)
    timing["decode_box_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    stage_started = time.perf_counter()
    photos, pieces = segment_tables(tables, piece_mm, need_image=annotate)
    timing["segment_tables_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    stage_started = time.perf_counter()
    hole = None
    if hole_bytes:
        hole = grid_engine.hole_shapes(img_bytes_to_cv2(hole_bytes), 3, 3, 0, 1, 1,
                                       flats=grid_engine.expected_flats(cols, rows, col, row))
    timing["hole_shape_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    # Com `annotate` as peças vêm da foto inteira, não do cache, e a comparação guardada pode ser de outra separação
    fit, grid_fix, grid_checked = ready_fit(box, art_key, cols, rows, photos, pieces, scan_map, pairs, placed, checked,
                                            timing, reuse=not annotate)
    stage_started = time.perf_counter()
    ranked = grid_engine.rank_cell(fit["table"], grid_engine.missing_cells(cols, rows, scan_map), row * cols + col, pieces,
                                   top_k=top_k, hole=hole)
    timing["rank_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    if not ranked:
        raise HTTPException(status_code=404, detail="Não foi possível comparar as peças das fotos.")
    stage_started = time.perf_counter()
    confident = grid_engine.is_confident(ranked)
    candidates = []
    for i, c in enumerate(ranked):
        bbox, centroid = piece_location(photos, c["piece"])
        candidates.append({
            "rank": i + 1,
            "photo": c["piece"]["photo"],
            "bbox": bbox,
            "centroid": centroid,
            "rotation_deg": c["rotation"],
            "score": round(c["score"] * 100, 1),
            "edge_ok": c["flats_ok"],
            "shape_ok": c["shape_ok"],
            # Peça endireitada: a tela de comparação gira esta imagem por rotation_deg
            "thumb_base64": piece_thumb(c["piece"]),
            "sig": grid_engine.piece_signature(c["piece"]),
        })
    timing["serialize_candidates_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    best_photo = ranked[0]["piece"]["photo"]
    result = {
        "pieces_detected": len(pieces),
        "confident": confident,
        # Tamanho da foto da melhor candidata (o scanner ao vivo usa para desenhar sobre o vídeo)
        "frame_size": list(photos[best_photo].original_size),
        "photos": photos_summary(photos),
        "calibration": {"pairs": fit["calib_used"], "color_normalizer_used": fit["color_used"]},
        "candidates": candidates,
        # Cantos da grade real (frações da arte enviada), quando os marcados não batem com as peças
        "grid_fix": grid_fix,
        "grid_checked": grid_checked,
        # Formato do buraco usado no filtro (lado → "tab"/"blank"/"flat"/None), ou None
        "hole": hole,
        "timing": timing,
    }
    if annotate:
        stage_started = time.perf_counter()
        # Uma imagem por foto que tem candidatas (folha endireitada, quando há folha), numeradas
        # pela posição na lista geral
        images = []
        for i, photo in enumerate(photos):
            mine = [(k, c) for k, c in enumerate(ranked) if c["piece"]["photo"] == i]
            if mine:
                ranks, cands = zip(*mine)
                img = grid_engine.draw_candidates(photo.image, list(cands), confident, ranks=list(ranks))
                images.append({"photo": i, "image_base64": fit_jpeg(img)})
        result["annotated_tables"] = images
        result["annotated_table_base64"] = next(im["image_base64"] for im in images if im["photo"] == best_photo)
        x, y, w, h = ranked[0]["piece"]["bbox"]
        result["piece_crop_base64"] = cv2_to_base64_jpeg(photos[best_photo].image[y:y + h, x:x + w])
        timing["annotate_ms"] = round((time.perf_counter() - stage_started) * 1000, 1)
    return result
