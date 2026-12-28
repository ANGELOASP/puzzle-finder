// ==========================================
// PREPARAÇÃO DA BUSCA
// A comparação das fotos com a arte é a parte demorada da 1ª busca e não depende da peça procurada. Depois de contar as
// peças, o app pede ao servidor para adiantar essa conta, um lote de fotos por vez, enquanto o usuário escolhe a peça.
// Qualquer busca do usuário passa na frente: só o lote em andamento termina (o servidor já está nele, e a busca o usa).
// ==========================================
const Prepare = (() => {
  const RETRY_MS = 20000, MAX_RETRIES = 6;
  let timer = null;
  let current = null;      // promessa do lote em andamento
  let looping = false;
  let holds = 0;           // buscas do usuário em andamento
  let retries = 0;
  let art = null;          // arte para a qual os lotes de `ready` foram preparados
  const ready = new Set();  // lotes prontos: ids das fotos
  const failed = new Set(); // lotes que deram erro: não insiste; a busca normal mostra o erro, se ele continuar

  // Os mesmos lotes que a busca vai pedir: fotos não concluídas, na ordem, de PHOTOS_PER_REQUEST em PHOTOS_PER_REQUEST
  function batches() {
    const active = tablePhotos.filter((p) => !p.done);
    const out = [];
    for (let i = 0; i < active.length; i += PHOTOS_PER_REQUEST) out.push(active.slice(i, i + PHOTOS_PER_REQUEST));
    return out;
  }
  const idOf = (chunk) => chunk.map((p) => p.id).join('|');

  function pending() {
    if (!gridActive()) return null;
    if (art !== grid.artBlob) { art = grid.artBlob; ready.clear(); failed.clear(); }
    if (tablePhotos.some((p) => !p.done && !p.counted)) return null; // ainda separando as peças
    return batches().find((chunk) => !ready.has(idOf(chunk)) && !failed.has(idOf(chunk))) || null;
  }

  function status() {
    if (!gridActive() || !tablePhotos.some((p) => !p.done)) return null;
    if (current) return 'working';
    return art === grid.artBlob && batches().every((chunk) => ready.has(idOf(chunk))) ? 'ready' : null;
  }

  function schedule(delay = 1500) {
    clearTimeout(timer);
    timer = setTimeout(loop, delay);
  }

  async function loop() {
    if (looping) return;
    looping = true;
    try {
      for (let chunk = pending(); chunk && !holds && !document.hidden; chunk = pending()) {
        const usedArt = grid.artBlob;
        const task = Search.run('/api/prepare', chunk, (photos) => buildGridForm(photos), {
          background: true, timeoutMs: 240000, errorText: 'Não foi possível preparar a busca.',
        });
        current = task.catch(() => {});
        Workspace.renderPrepare();
        try {
          await task;
          retries = 0;
          if (grid.artBlob === usedArt && art === usedArt) ready.add(idOf(chunk));
        } catch (err) {
          if (err.status === 503) { // servidor ocupado com outra pessoa: tenta mais tarde
            if (retries++ < MAX_RETRIES) schedule(RETRY_MS);
            break;
          }
          failed.add(idOf(chunk));
        } finally {
          current = null;
        }
      }
    } finally {
      looping = false;
      Workspace.renderPrepare();
    }
  }

  // Busca do usuário: espera só o lote em andamento, roda, e depois a preparação continua
  async function hold(fn) {
    holds++;
    try {
      if (current) await current;
      return await fn();
    } finally {
      holds--;
      if (!holds) schedule();
    }
  }

  document.addEventListener('visibilitychange', () => { if (!document.hidden) schedule(); });

  return { schedule, hold, status };
})();
