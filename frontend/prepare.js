// ==========================================
// PREPARAÇÃO DA BUSCA
// A comparação das fotos com a arte é a parte demorada da 1ª busca e não depende da peça procurada. Depois de contar as
// peças, o app pede ao servidor para adiantar essa conta, um lote de fotos por vez, enquanto o usuário escolhe a peça.
// Qualquer busca do usuário passa na frente: só o lote em andamento termina (o servidor já está nele, e a busca o usa).
// O servidor guarda a comparação só na memória: quando ele reinicia ou hiberna, ela se perde. Cada resposta traz o
// número do início do servidor (X-Server-Start); se ele muda, os lotes são preparados de novo.
// ==========================================
const Prepare = (() => {
  const RETRY_MS = 20000, MAX_RETRIES = 6;
  const CHECK_MS = 2 * 60000;   // sem falar com o servidor há mais que isso: confere quando o usuário volta a mexer no app
  const ASLEEP_MS = 14 * 60000; // o plano gratuito hiberna com 15 min parado: "busca pronta" deixa de valer
  let timer = null;
  let current = null;      // promessa do lote em andamento
  let looping = false;
  let holds = 0;           // buscas do usuário em andamento
  let retries = 0;
  let server = null;       // início do servidor que preparou os lotes de `ready`
  let lastSeen = Date.now(); // última resposta do servidor
  let checking = false;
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
    if (Date.now() - lastSeen > ASLEEP_MS) return checking ? 'waking' : null;
    return art === grid.artBlob && batches().every((chunk) => ready.has(idOf(chunk))) ? 'ready' : null;
  }

  // Toda resposta do servidor passa por aqui
  function seen(res) {
    const id = res.headers.get('X-Server-Start');
    lastSeen = Date.now();
    if (!id || id === server) return;
    if (server) { ready.clear(); failed.clear(); retries = 0; schedule(); }
    server = id;
  }

  // Não consulta de tempos em tempos (isso impediria o servidor de hibernar): só quando há alguém usando o app
  async function check() {
    if (checking || current || document.hidden || Date.now() - lastSeen < CHECK_MS) return;
    if (!gridActive() || !tablePhotos.some((p) => !p.done)) return;
    checking = true;
    Workspace.renderPrepare();
    try {
      seen(await fetchWithTimeout(`${getApiUrl()}/healthz`, {}, 75000));
    } catch (_) { /* sem conexão: confere no próximo toque; a busca mostra o erro, se ele continuar */ } finally {
      checking = false;
      Workspace.renderPrepare();
    }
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

  document.addEventListener('visibilitychange', () => { if (!document.hidden) { check(); schedule(); } });
  for (const type of ['pointerdown', 'keydown']) document.addEventListener(type, check, { passive: true, capture: true });
  setInterval(() => { if (!document.hidden && Date.now() - lastSeen > ASLEEP_MS) Workspace.renderPrepare(); }, 60000);

  return { schedule, hold, status, seen };
})();
