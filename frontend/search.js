// ==========================================
// BUSCA EM LOTES
// Manda as fotos das peças ao servidor de 3 em 3 (memória do plano gratuito), junta os resultados,
// pode parar cedo quando a peça já é "muito provável" e continuar de onde parou depois de uma queda.
// Usa tablePhotos, PHOTOS_PER_REQUEST e os helpers de rede de app.js (carregado antes deste arquivo).
// ==========================================
const Search = (() => {
  const idxOf = (photo) => tablePhotos.indexOf(photo);

  // Conexão caída no meio (servidor reiniciando ou acordando): espera o servidor voltar e tenta mais uma vez
  async function fetchWithRetry(url, options, timeoutMs) {
    try {
      return await fetchWithTimeout(url, options, timeoutMs);
    } catch (err) {
      if (err.name === 'AbortError') throw err;
      try {
        await fetchWithTimeout(`${getApiUrl()}/healthz`, {}, 75000);
        return await fetchWithTimeout(url, options, timeoutMs);
      } catch (err2) {
        if (err2.name === 'AbortError') throw err2;
        throw new Error('O servidor de análise não respondeu. Ele pode ter reiniciado: tente de novo, com menos fotos de uma vez se continuar.');
      }
    }
  }

  // Fila do servidor: com várias pessoas buscando, cada análise espera a sua vez. Enquanto o pedido não responde,
  // pergunta a posição e avisa na tela ("2 buscas na sua frente").
  function queueBanner() {
    let el = document.getElementById('queueBanner');
    if (!el) {
      el = document.createElement('div');
      el.id = 'queueBanner';
      el.setAttribute('role', 'status');
      el.className = 'hidden fixed left-1/2 -translate-x-1/2 bottom-4 z-[60] max-w-[92vw] px-4 py-2.5 rounded-xl bg-slate-900 text-sm text-amber-200 ring-1 ring-inset ring-amber-400/40 shadow-lg';
      document.body.appendChild(el);
    }
    return el;
  }

  function watchQueue(rid) {
    let alive = true;
    const poll = async () => {
      if (!alive) return;
      try {
        const r = await fetch(`${getApiUrl()}/api/queue/${rid}`);
        const q = r.ok ? await r.json() : null;
        const el = queueBanner();
        if (alive && q && q.state === 'waiting') {
          el.textContent = q.ahead === 1 ? 'Na fila do servidor: 1 busca na sua frente (outra pessoa está buscando).' : `Na fila do servidor: ${q.ahead} buscas na sua frente (outras pessoas estão buscando).`;
          el.classList.remove('hidden');
        } else el.classList.add('hidden');
      } catch (_) { /* sem resposta: não atrapalha a busca */ }
      if (alive) setTimeout(poll, 2000);
    };
    const t = setTimeout(poll, 2500);
    return () => { alive = false; clearTimeout(t); const el = document.getElementById('queueBanner'); if (el) el.classList.add('hidden'); };
  }

  // Monta as fotos de um pedido. Foto que o servidor já separou (tem `key`) vai só como referência, sem reenviar o
  // arquivo; as outras vão como arquivo. Aceita também Blobs soltos (quadro da câmera ao vivo).
  function appendPhotos(form, photos) {
    const refs = [];
    let uploads = 0;
    for (const p of photos) {
      if (!(p instanceof Blob) && p.key) {
        refs.push({ key: p.key });
      } else {
        form.append('table_files', p instanceof Blob ? p : p.blob, `pecas-${uploads + 1}.jpg`);
        refs.push({ upload: uploads++ });
      }
    }
    form.append('photo_refs', JSON.stringify(refs));
  }

  // Arte da caixa: depois da 1ª resposta o servidor devolve a chave dela e o app só manda a chave
  function appendArt(form) {
    if (grid.artKey) form.append('box_key', grid.artKey);
    else form.append('box_file', grid.artBlob, 'art.jpg');
  }

  /**
   * Envia as fotos em lotes, um depois do outro.
   * `parts`: acumulador [{ photos, data }]. Ele é preenchido lote a lote, então depois de uma falha (ou de uma
   * parada antecipada) basta chamar de novo com o mesmo array para continuar sem refazer os lotes prontos.
   * `data === null`: lote sem nenhuma peça aproveitável (o servidor respondeu 404).
   * `background`: preparação sem ninguém esperando; as buscas do usuário passam na frente dela.
   * `stopWhen(parts)`: devolve true para parar antes do fim; o resultado traz as fotos que sobraram em `remaining`.
   */
  async function run(path, photos, buildForm, opts = {}) {
    const parts = opts.parts || [];
    if (!opts.background) return Prepare.hold(() => runPasses(path, photos, buildForm, opts, parts));
    return runPasses(path, photos, buildForm, opts, parts);
  }

  async function runPasses(path, photos, buildForm, opts, parts) {
    for (let pass = 0; ; pass++) {
      const found = { fix: null }; // correção da grade que veio nesta busca
      let redo = false;
      let result;
      try {
        result = await runBatches(path, photos, buildForm, { ...opts, parts, found });
      } finally {
        // Só depois do último lote: todos usam a mesma arte. Espera a arte nova ficar pronta, senão a tela de
        // comparação abriria com o desenho da grade antiga
        if (found.fix) redo = await adoptGrid(found.fix, parts);
      }
      if (!redo || pass >= 2) return result;
    }
  }

  // Este lote já foi comparado na grade nova? (o servidor manda a mesma correção em todos os lotes feitos com ela)
  const onGrid = (part, fix) => !part.data
    || Boolean(part.data.grid_fix) && JSON.stringify(part.data.grid_fix.corners) === JSON.stringify(fix.corners);

  // Tira de `parts`, no próprio array, os lotes comparados na grade antiga. Devolve quantos saíram
  function dropOldGrid(parts, fix) {
    const keep = parts.filter((part) => onGrid(part, fix));
    const dropped = parts.length - keep.length;
    if (dropped) parts.splice(0, parts.length, ...keep);
    return dropped;
  }

  // Passa a usar a grade nova. Devolve true quando algum lote precisa ser comparado de novo
  async function adoptGrid(fix, parts) {
    try {
      if (!(await applyGridFix(fix))) return false;
    } catch (err) {
      console.warn('Ajuste da grade falhou', err);
      return false;
    }
    const stale = dropOldGrid(parts, fix) > 0;
    Workspace.gridChanged(fix);
    Multi.gridChanged();
    return stale;
  }

  async function runBatches(path, photos, buildForm, { parts = [], timeoutMs = 120000, errorText, onBatch, onPart, stopWhen, found = {}, background = false } = {}) {
    if (!parts.searchMetrics) {
      // Preserva o mesmo grupo quando o usuário continua um resultado parcial.
      parts.searchMetrics = {
        searchId: newId(),
        requestCount: 0,
        batchCount: 0,
        requestMs: 0,
        serverTimingMs: {},
        batchDiagnostics: [],
      };
    }
    const metrics = parts.searchMetrics;
    const puzzleId = currentPuzzle && currentPuzzle.id;
    const artBlob = grid.artBlob;
    const done = new Set(parts.flatMap((p) => p.photos));
    const todo = photos.filter((p) => !done.has(p));
    let skipped = 0, lastError = null;
    for (let start = 0; start < todo.length; start += PHOTOS_PER_REQUEST) {
      const chunk = todo.slice(start, start + PHOTOS_PER_REQUEST);
      if (onBatch) onBatch({ from: done.size + start, to: done.size + start + chunk.length, total: photos.length });
      metrics.batchCount++;
      const batchStarted = performance.now();
      const send = async () => {
        const rid = newId();
        const stop = background ? () => {} : watchQueue(rid);
        try {
          const response = await fetchWithRetry(`${getApiUrl()}${path}`, {
            method: 'POST', headers: {
              ...(await authHeaders()),
              'X-Request-Id': rid,
              ...(currentPuzzle ? { 'X-Puzzle-Id': currentPuzzle.id } : {}),
            }, body: await buildForm(chunk),
          }, timeoutMs);
          metrics.requestCount++;
          Prepare.seen(response);
          return response;
        } finally { stop(); }
      };
      let res = await send();
      for (let again = 0; res.status === 409 && again < 2; again++) {
        // O servidor não guardava mais essas fotos (reiniciou, ou o cache encheu): reenvia o arquivo delas. Até 2 vezes,
        // porque ele confere primeiro as fotos e só depois a arte
        let missing = [];
        let missingBox = false;
        try {
          const detail = (await res.json()).detail || {};
          missing = detail.missing || [];
          missingBox = Boolean(detail.missing_box);
        } catch (_) { /* resposta sem lista */ }
        if (missingBox) grid.artKey = null;
        chunk.forEach((p) => { if (!p.key || missing.includes(p.key)) p.key = null; });
        res = await send();
      }
      metrics.requestMs += performance.now() - batchStarted;
      if (res.status === 404) {
        skipped += chunk.length;
        lastError = new Error(await apiErrorMessage(res, errorText));
        parts.push({ photos: chunk, data: null, requestMs: performance.now() - batchStarted });
        if (onPart) onPart(parts);
        continue;
      }
      if (!res.ok) throw Object.assign(new Error(await apiErrorMessage(res, errorText)), { status: res.status });
      const data = await res.json();
      for (const [name, value] of Object.entries(data.timing || {})) {
        if (typeof value === 'number' && Number.isFinite(value)) {
          metrics.serverTimingMs[name] = (metrics.serverTimingMs[name] || 0) + value;
        }
      }
      metrics.batchDiagnostics.push({
        batch: metrics.batchCount,
        photo_count: chunk.length,
        pieces_detected: Number(data.pieces_detected) || 0,
        color_normalizer_used: data.calibration && data.calibration.color_normalizer_used,
        calibration_pairs: data.calibration && Number(data.calibration.pairs) || 0,
      });
      if (data.box_key && grid.artBlob === artBlob) grid.artKey = data.box_key;
      if (data.grid_checked && !data.grid_fix && grid.artBlob === artBlob) markGridChecked();
      if (data.grid_fix) found.fix = { ...data.grid_fix, puzzleId, artBlob };
      chunk.forEach((p, i) => {
        const info = (data.photos || [])[i];
        if (!info) return;
        p.pieceCount = info.pieces;
        if (info.key) p.key = info.key; // da próxima vez o app manda só a chave
      });
      parts.push({ photos: chunk, data, requestMs: performance.now() - batchStarted });
      if (onPart) onPart(parts);
      const rest = todo.slice(start + PHOTOS_PER_REQUEST);
      if (rest.length && stopWhen && stopWhen(parts)) return { parts, stopped: true, remaining: rest, skipped };
    }
    if (!parts.some((p) => p.data)) throw lastError || new Error(errorText);
    if (!background && (skipped > 1 || (skipped && photos.length > PHOTOS_PER_REQUEST))) {
      notify(`${skipped} ${skipped === 1 ? 'foto não teve' : 'fotos não tiveram'} peças aproveitáveis e ${skipped === 1 ? 'ficou' : 'ficaram'} de fora.`, 'info', 6000);
    }
    return { parts, stopped: false, remaining: [], skipped };
  }

  function searchMetrics(parts) {
    const metrics = parts.searchMetrics;
    if (!metrics) return null;
    return {
      search_id: metrics.searchId,
      batch_count: metrics.batchCount,
      request_count: metrics.requestCount,
      request_ms: Math.round(metrics.requestMs),
      batch_diagnostics: metrics.batchDiagnostics,
      server_timing_ms: Object.fromEntries(
        Object.entries(metrics.serverTimingMs).map(([name, value]) => [name, Math.round(value * 10) / 10]),
      ),
    };
  }

  // ---------- Juntar os lotes ----------
  const okParts = (parts) => parts.filter((p) => p.data);
  const detected = (parts) => okParts(parts).reduce((n, p) => n + (p.data.pieces_detected || 0), 0);

  // Resumo de cada foto na posição dela em tablePhotos (foto sem resultado fica null)
  function photosSummary(parts) {
    const out = tablePhotos.map(() => null);
    for (const part of okParts(parts)) {
      (part.data.photos || []).forEach((ph, i) => {
        const g = idxOf(part.photos[i]);
        if (g >= 0) out[g] = ph;
      });
    }
    return out;
  }

  const localToGlobal = (part, local) => idxOf(part.photos[local] || part.photos[0]);

  // Buraco → peça: junta as candidatas de todos os lotes e refaz a confiança na lista geral
  function mergeFindCell(parts, { complete = true, allowPartialConfidence = false } = {}) {
    const ok = okParts(parts);
    if (!ok.length) return null;
    const cands = [];
    for (const part of ok) {
      part.data.candidates.forEach((c, i) => {
        cands.push({ ...c, photo: localToGlobal(part, c.photo), batchConfident: i === 0 && part.data.confident });
      });
    }
    cands.sort((a, b) => b.score - a.score);
    const top = cands.slice(0, 5).map((c, i) => ({ ...c, rank: i + 1 }));
    // Mesmo critério do servidor (margem de 12 pontos sobre a 2ª), agora contra as candidatas de todos os lotes
    const confident = Boolean((complete || allowPartialConfidence) && top[0] && top[0].batchConfident
      && (top.length < 2 || top[0].score - top[1].score >= 12));
    return {
      ...ok[0].data,
      candidates: top,
      confident,
      partial: !complete,
      pieces_detected: detected(parts),
      photos: photosSummary(parts),
      search_metrics: { ...searchMetrics(parts), partial: !complete },
      annotated_tables: ok.flatMap((part) => (part.data.annotated_tables || []).map((x) => ({ ...x, photo: localToGlobal(part, x.photo) }))),
    };
  }

  // Modo sem mapa: fica o lote com a peça mais parecida
  function mergeFindPiece(parts) {
    const ok = okParts(parts);
    if (!ok.length) return null;
    const best = ok.reduce((a, b) => ((b.data.score || 0) > (a.data.score || 0) ? b : a));
    const d = best.data;
    const images = d.annotated_tables || [{ photo: d.photo || 0, image_base64: d.annotated_table_base64 }];
    return {
      ...d,
      photo: localToGlobal(best, d.photo || 0),
      annotated_tables: images.map((x) => ({ ...x, photo: localToGlobal(best, x.photo) })),
      // No modo sem mapa o servidor não manda `candidates`: o campo continua ausente (lista vazia mudaria o fluxo)
      candidates: d.candidates ? d.candidates.map((c) => ({ ...c, photo: localToGlobal(best, c.photo) })) : undefined,
      pieces_detected: detected(parts),
      photos: photosSummary(parts),
      search_metrics: searchMetrics(parts),
    };
  }

  // Foto do buraco: junta os lotes pelo custo da comparação (a nota de cada lote é relativa ao próprio lote)
  function mergeLocal(parts) {
    const ok = okParts(parts);
    if (!ok.length) return null;
    if (ok.every((p) => p.data.art_used)) return mergeFindCell(parts); // escolhidas pela arte: a mesma nota da busca normal
    const all = [];
    for (const part of ok) {
      for (const c of part.data.candidates) all.push({ ...c, photo: localToGlobal(part, c.photo) });
    }
    all.sort((a, b) => a.cost - b.cost);
    const top = all.slice(0, 5);
    const c1 = top[0].cost;
    const c2 = top.length > 1 ? top[1].cost : c1 * 2;
    // Mesma nota do servidor: 1 = muito melhor que a 2ª opção; as demais, quão perto ficaram da 1ª
    const clip = (v) => Math.max(0, Math.min(1, v));
    top.forEach((c, i) => {
      const score = i === 0 ? clip(((c2 - c1) / Math.max(c2, 1e-6)) * 4 + 0.5) : clip(0.5 - (c.cost - c1) / Math.max(c1, 1e-6));
      c.score = Math.round(score * 1000) / 10;
      c.rank = i + 1;
    });
    return {
      ...ok[0].data,
      candidates: top,
      confident: top[0].score >= 90,
      pieces_detected: detected(parts),
      photos: photosSummary(parts),
      search_metrics: searchMetrics(parts),
    };
  }

  // Peças → mapa: todas as peças de todos os lotes. O id carrega o id da foto (estável ao salvar a sessão)
  function mergeLocate(parts) {
    const ok = okParts(parts);
    if (!ok.length) return null;
    return {
      ...ok[0].data,
      pieces: ok.flatMap((part) => part.data.pieces.map((pc) => {
        const photo = part.photos[pc.photo] || part.photos[0];
        return { ...pc, id: `${photo.id}-${pc.id}`, photoId: photo.id, photo: idxOf(photo) };
      })),
      pieces_detected: detected(parts),
      photos: photosSummary(parts),
      search_metrics: searchMetrics(parts),
    };
  }

  // ---------- Contagem das peças achadas em cada foto ----------
  // Só separa e conta (rota leve, que também deixa as fotos no cache do servidor para as buscas seguintes).
  // Preenche em cada foto: pieceCount, boxes (onde está cada peça, no quadro da foto), frame e key.
  async function count(photos, { pieceMm, onBatch, onPart } = {}) {
    const parts = [];
    const buildForm = (chunk) => {
      const form = new FormData();
      appendPhotos(form, chunk);
      if (pieceMm) form.append('piece_mm', String(pieceMm));
      return form;
    };
    await run('/api/count-pieces', photos, buildForm, {
      parts, timeoutMs: 180000, errorText: 'Não foi possível contar as peças.', onBatch,
      onPart: (ps) => {
        const last = ps[ps.length - 1];
        if (last && last.data) {
          last.photos.forEach((photo, i) => {
            const info = (last.data.photos || [])[i];
            if (!info) return;
            photo.pieceCount = info.count;
            photo.boxes = info.found || [];
            photo.frame = info.frame_size;
            photo.whiteRef = info.white_ref;
            photo.counted = true;
          });
        }
        if (onPart) onPart(ps);
      },
    });
    return parts;
  }

  // ---------- Fotos: identidade e conclusão ----------
  const newId = () => (window.crypto && crypto.randomUUID ? crypto.randomUUID() : `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`);

  function newPhoto(blob, issues = []) {
    return {
      id: newId(), blob, url: URL.createObjectURL(blob), issues, confirmed: [], done: false, key: null,
      pieceCount: 0, boxes: [], frame: null, counted: false, // contagem do servidor
      userCount: null, countOk: false,                       // o que o usuário confirmou
    };
  }

  // Foto concluída: todas as peças dela já foram encaixadas. Ela sai das próximas buscas (dá para voltar a incluir).
  // `placedIn`: quantas peças da foto o localizador já deu como encaixadas, `locatedIn`: quantas ele localizou.
  // Quantas peças a foto tem: o número que o usuário confirmou, senão a contagem do servidor
  const expected = (photo) => (photo.userCount != null ? photo.userCount : photo.pieceCount);

  function updateDone(photo, { placedIn = 0, locatedIn = 0 } = {}) {
    const total = expected(photo);
    if (photo.done || !total) return false;
    const placed = Math.max(photo.confirmed.length, placedIn);
    const byCount = placed >= total;
    // Peças sem silhueta não entram no localizador: sobram até 2 sem que a foto deixe de estar concluída
    const byLocate = locatedIn > 0 && placedIn >= locatedIn && total - locatedIn <= 2;
    if (!(byCount || byLocate)) return false;
    photo.done = true;
    return true;
  }

  return { dropOldGrid, run, count, expected, appendPhotos, appendArt, mergeLocal, mergeFindCell, mergeFindPiece, mergeLocate, newPhoto, updateDone, idxOf };
})();
