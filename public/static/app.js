// Basejump UI: SSE live state + real browser mirror + commands + voice loop + TTS.
(() => {
  const $ = (id) => document.getElementById(id);
  const ICONS = { user: 'You', thought: '✦', action: '➤', result: '✓', done: '★', error: '!', warn: '!', approval: '◈', system: '●' };
  let appState = {
    status: 'idle', goal: '', task_id: 0, step: 0, thought: '', action: '',
    approval_enabled: true, tts_enabled: true, pending: null, page: { url: '', title: '' }, tabs: [], mode: 'browser', latency_ms: 0, model: '', code_model: '', mouse_speed: 'normal', overlay: null, overlay_bg: '#0b1020', overlay_fg: '#eaf3ff',
  };
  let logs = [];
  let prevPendingKey = '';
  let frameTs = 0;
  let modelCatalog = [];

  const PRICE_TIERS = ['Free', 'Low cost', 'Mid-range', 'Premium'];

  function fmtPrice(v) {
    const n = Number(v || 0);
    if (n === 0) return '0';
    const s = String(Math.round(n * 1000) / 1000);
    if (!s.includes('.')) return s + '.00';
    return s.split('.')[1].length === 1 ? s + '0' : s;
  }

  function modelPriceShort(m) {
    if (!m) return '';
    if (m.price_short) return m.price_short;
    if (m.free || (Number(m.input_price || 0) === 0 && Number(m.output_price || 0) === 0)) return 'Free';
    return `$${fmtPrice(m.input_price)}/$${fmtPrice(m.output_price)}`;
  }

  function modelPriceFull(m) {
    if (!m) return '';
    if (m.free || (Number(m.input_price || 0) === 0 && Number(m.output_price || 0) === 0)) return 'Free';
    return `$${fmtPrice(m.input_price)} in / $${fmtPrice(m.output_price)} out per 1M tokens`;
  }

  function modelOptionText(m) {
    const label = m.label || String(m.id || '').replace(/^opencode-go\//, '');
    return `${label} · ${modelPriceShort(m)}`;
  }

  function sortModelsByPrice(items) {
    const rank = (m) => {
      const idx = PRICE_TIERS.indexOf(m.tier);
      return idx >= 0 ? idx : PRICE_TIERS.length;
    };
    return [...items].sort((a, b) => (rank(a) - rank(b))
      || (Number(a.input_price || 0) - Number(b.input_price || 0))
      || (Number(a.output_price || 0) - Number(b.output_price || 0))
      || String(a.label || a.id).localeCompare(String(b.label || b.id)));
  }

  function setModelSelect(select, items, current) {
    if (!select) return;
    const list = sortModelsByPrice(Array.isArray(items) ? items : []);
    const sig = list.map(m => m.id + ':' + modelPriceShort(m)).join('|');
    if (select.dataset.sig !== sig) {
      select.innerHTML = '';
      const groups = new Map();
      list.forEach(m => {
        const tier = PRICE_TIERS.includes(m.tier) ? m.tier : 'Other';
        if (!groups.has(tier)) groups.set(tier, []);
        groups.get(tier).push(m);
      });
      const ordered = [...PRICE_TIERS, 'Other'].filter(t => groups.has(t));
      ordered.forEach(tier => {
        const parent = document.createElement('optgroup');
        parent.label = tier === 'Free' ? 'Free · $0' : `${tier} (USD per 1M tokens)`;
        groups.get(tier).forEach(m => {
          const opt = document.createElement('option');
          opt.value = m.id;
          opt.textContent = modelOptionText(m);
          const tips = [modelPriceFull(m)];
          if (m.note) tips.push(m.note);
          if (m.context) tips.push(`${Math.round(m.context / 1000)}k context`);
          if (m.peak_note) tips.push(`Peak pricing: ${m.peak_note}`);
          opt.title = tips.join(' · ');
          parent.appendChild(opt);
        });
        select.appendChild(parent);
      });
      select.dataset.sig = sig;
    }
    if (current && !Array.from(select.options).some(o => o.value === current)) {
      const group = document.createElement('optgroup');
      group.label = 'Custom';
      const opt = document.createElement('option');
      opt.value = current;
      opt.textContent = String(current).replace(/^opencode-go\//, '');
      group.appendChild(opt);
      select.appendChild(group);
    }
    if (current && select.value !== current) select.value = current;
  }

  function syncModelSelects() {
    if (!modelCatalog.length) return;
    setModelSelect($('model-select'), modelCatalog.filter(m => m.vision !== false), appState.model);
    setModelSelect($('code-model-select'), modelCatalog, appState.code_model);
  }

  async function loadModels() {
    try {
      const r = await fetch('/api/models');
      const data = await r.json().catch(() => ({}));
      if (Array.isArray(data.models) && data.models.length) {
        modelCatalog = data.models;
        syncModelSelects();
      }
    } catch {}
  }

  // ---------- small helpers ----------
  function toast(text, kind = 'info', ms = 3800) {
    const stack = $('toast-stack');
    if (!stack) return;
    const el = document.createElement('div');
    el.className = `toast ${kind}`;
    el.textContent = text;
    stack.appendChild(el);
    while (stack.children.length > 4) stack.firstElementChild.remove();
    setTimeout(() => { el.classList.add('leaving'); setTimeout(() => el.remove(), 260); }, ms);
  }

  function showSubtitle(text, ms = 4200) {
    const el = $('orb-subtitle');
    if (!text) return;
    el.textContent = text;
    el.classList.remove('hidden');
    clearTimeout(showSubtitle._t);
    if (ms > 0) showSubtitle._t = setTimeout(() => el.classList.add('hidden'), ms);
  }
  function hideSubtitle() { $('orb-subtitle')?.classList.add('hidden'); }

  function showTranscript(text, pending = false) {
    const el = $('orb-transcript');
    if (!el) return;
    if (pending) { el.textContent = text; el.classList.remove('hidden'); return; }
    el.innerHTML = '<span class="you">You</span>';
    el.appendChild(document.createTextNode(text));
    el.classList.remove('hidden');
    clearTimeout(showTranscript._t);
    showTranscript._t = setTimeout(() => el.classList.add('hidden'), 5200);
  }
  function hideTranscript() { $('orb-transcript')?.classList.add('hidden'); }

  function statusLabel(st) {
    return ({ idle: 'Ready', thinking: 'Thinking…', acting: 'Working…', waiting_approval: 'Waiting for approval', stopping: 'Stopping…' })[st] || st || 'Ready';
  }
  function isBusy(st) { return !!st && st !== 'idle'; }

  // ---------- orb / status rendering ----------
  function updateOrb() {
    const st = appState.status;
    const orb = $('orb'), pill = $('orb-pill'), label = $('orb-pill-label');
    if (!orb) return;
    if (listening) {
      orb.className = 'orb listening';
      pill.classList.remove('hidden', 'working');
      pill.classList.add('listening');
      label.textContent = mic.transcribing > 0 ? 'Transcribing…' : 'Listening';
      return;
    }
    if (isBusy(st)) {
      orb.className = 'orb working';
      pill.classList.remove('hidden', 'listening');
      pill.classList.add('working');
      let text = statusLabel(st);
      if (st === 'acting' && appState.action) text = `Working: ${appState.action}`;
      else if (st === 'thinking') text = 'Thinking…';
      else if (st === 'waiting_approval') text = 'Waiting for approval';
      else if (st === 'stopping') text = 'Stopping…';
      if (text.length > 64) text = text.slice(0, 61) + '…';
      label.textContent = text;
    } else {
      orb.className = 'orb idle';
      pill.classList.remove('listening', 'working');
      pill.classList.add('hidden');
    }
  }

  function wrapOverlayText(text, maxChars) {
    const out = [];
    String(text || '').replace(/\r/g, ' ').trim().split('\n').forEach(para => {
      const words = para.split(/\s+/).filter(Boolean);
      if (!words.length) { out.push(''); return; }
      let cur = '';
      words.forEach(word => {
        const cand = (cur + ' ' + word).trim();
        if (cand.length <= maxChars || !cur) cur = cand;
        else { out.push(cur); cur = word; }
      });
      if (cur) out.push(cur);
    });
    return out.slice(0, 5);
  }

  function renderOverlay() {
    const svg = $('mirror-annotations');
    if (!svg) return;
    const ov = appState.overlay;
    if (!ov || !Array.isArray(ov.elements) || !ov.elements.length) {
      if (svg.dataset.sig) { svg.innerHTML = ''; svg.dataset.sig = ''; }
      svg.classList.add('hidden');
      return;
    }
    const sig = JSON.stringify(ov);
    if (svg.dataset.sig === sig) { svg.classList.remove('hidden'); return; }
    svg.dataset.sig = sig;
    const size = Array.isArray(ov.size) ? ov.size : [];
    const w = Number(size[0]) || 1408, h = Number(size[1]) || 777;
    svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
    svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
    const fg = ov.fg || '#eaf3ff', bg = ov.bg || '#0b1020';
    const NS = 'http://www.w3.org/2000/svg';
    const make = (tag, attrs, text) => {
      const el = document.createElementNS(NS, tag);
      Object.entries(attrs || {}).forEach(([k, v]) => el.setAttribute(k, v));
      if (text != null) el.textContent = text;
      return el;
    };
    const addLabel = (text, cx, cy, opts = {}) => {
      const lines = wrapOverlayText(text, opts.chars || 54);
      if (!lines.length) return;
      const size = opts.size || 18, lh = size * 1.32, padX = 14, padY = 10;
      const maxLen = Math.max(...lines.map(l => l.length), 1);
      const boxW = Math.min(780, Math.max(80, maxLen * size * 0.56 + padX * 2));
      const boxH = lh * lines.length + padY * 2;
      let bx, by;
      if (opts.banner) { bx = (w - boxW) / 2; by = 36; }
      else {
        bx = Math.max(12, Math.min(cx - boxW / 2, w - boxW - 12));
        by = Math.max(12, Math.min(cy - boxH / 2, h - boxH - 12));
      }
      const g = make('g');
      g.appendChild(make('rect', { x: bx, y: by, width: boxW, height: boxH, rx: 12, fill: bg, 'fill-opacity': 0.92, stroke: '#ffffff', 'stroke-opacity': 0.22, 'stroke-width': 1.5 }));
      lines.forEach((ln, i) => {
        g.appendChild(make('text', { x: bx + boxW / 2, y: by + padY + size * 0.95 + i * lh, 'text-anchor': 'middle', 'font-family': 'Inter, system-ui, sans-serif', 'font-size': size, 'font-weight': 600, fill: fg }, ln));
      });
      svg.appendChild(g);
    };
    svg.innerHTML = '';
    ov.elements.forEach(el => {
      const kind = String(el.kind || 'text').toLowerCase();
      const color = el.color || '#4f8dff';
      const x = Number(el.x ?? w / 2), y = Number(el.y ?? 80);
      if (kind === 'circle') {
        const r = Number(el.radius || el.r || 48);
        svg.appendChild(make('circle', { cx: x, cy: y, r: r + 7, fill: 'none', stroke: color, 'stroke-opacity': 0.22, 'stroke-width': 12 }));
        svg.appendChild(make('circle', { cx: x, cy: y, r: r, fill: 'none', stroke: color, 'stroke-width': 4 }));
        if (el.text) addLabel(el.text, x, Math.min(h - 70, y + r + 38), { size: 15, chars: 38 });
      } else if (kind === 'box') {
        const bw = Number(el.w || 140), bh = Number(el.h || 52);
        svg.appendChild(make('rect', { x: x - bw / 2, y: y - bh / 2, width: bw, height: bh, rx: 10, fill: 'none', stroke: color, 'stroke-width': 4 }));
        if (el.text) addLabel(el.text, x, Math.min(h - 70, y + bh / 2 + 32), { size: 15, chars: 38 });
      } else if (kind === 'arrow' || kind === 'line') {
        const x1 = Number(el.x1 ?? x - 60), y1 = Number(el.y1 ?? y - 40), x2 = Number(el.x2 ?? x), y2 = Number(el.y2 ?? y);
        svg.appendChild(make('line', { x1, y1, x2, y2, stroke: color, 'stroke-width': 4, 'stroke-linecap': 'round' }));
        if (kind === 'arrow') {
          const ang = Math.atan2(y2 - y1, x2 - x1), hd = 16;
          const p1 = `${x2},${y2}`;
          const p2 = `${x2 - hd * Math.cos(ang - 0.45)},${y2 - hd * Math.sin(ang - 0.45)}`;
          const p3 = `${x2 - hd * Math.cos(ang + 0.45)},${y2 - hd * Math.sin(ang + 0.45)}`;
          svg.appendChild(make('polygon', { points: `${p1} ${p2} ${p3}`, fill: color }));
        }
        if (el.text) addLabel(el.text, (x1 + x2) / 2, Math.max(50, Math.min(y1, y2) - 34), { size: 15, chars: 38 });
      } else {
        const sz = Math.max(12, Math.min(34, Number(el.size || 18)));
        const hasXY = ('x' in el && 'y' in el);
        if (hasXY) addLabel(el.text || '', x, y, { size: sz, chars: 54 });
        else addLabel(el.text || '', w / 2, 0, { size: sz, chars: 54, banner: true });
      }
    });
    svg.classList.remove('hidden');
  }

  function renderTabs() {
    const bar = $('tabs-bar');
    if (!bar) return;
    const tabs = Array.isArray(appState.tabs) ? appState.tabs : [];
    if (appState.mode === 'desktop' || !tabs.length) {
      bar.classList.add('hidden');
      bar.innerHTML = '';
      bar.dataset.sig = '';
      return;
    }
    const sig = tabs.map(t => `${t.index}|${t.active ? 1 : 0}|${t.title || ''}|${t.url || ''}`).join('||');
    if (bar.dataset.sig === sig) { bar.classList.remove('hidden'); return; }
    bar.dataset.sig = sig;
    bar.innerHTML = '';
    tabs.forEach(t => {
      const chip = document.createElement('div');
      chip.className = 'tab-chip' + (t.active ? ' active' : '');
      chip.title = t.url || '';
      const idx = document.createElement('span'); idx.className = 'tab-idx'; idx.textContent = String(t.index || '');
      const title = document.createElement('span'); title.className = 'tab-title'; title.textContent = t.title || t.url || 'Untitled tab';
      chip.append(idx, title);
      bar.appendChild(chip);
    });
    bar.classList.remove('hidden');
  }

  function onStateChange(prevStatus) {
    const st = appState.status;
    $('approval-toggle').checked = !!appState.approval_enabled;
    $('tts-toggle').checked = !!appState.tts_enabled;
    const busy = isBusy(st);
    document.body.classList.toggle('busy', busy);
    $('stop-btn').classList.toggle('hidden', !busy);
    const stopping = st === 'stopping';
    $('cmd-send').disabled = stopping;
    $('cmd-input').disabled = stopping;
    $('cmd-input').placeholder = stopping ? 'Stopping…'
      : (st === 'waiting_approval' ? 'Reply approve / cancel, or steer the task…'
        : (busy ? 'Steer or add to the current task…' : 'Ask Basejump to open an app, use the browser, or do a task…'));
    const speedSel = $('mouse-speed');
    if (speedSel) speedSel.value = appState.mouse_speed || 'normal';

    const chip = $('status-chip');
    if (chip) {
      chip.className = `status-chip ${st}`;
      chip.textContent = st === 'acting' && appState.action ? `Working: ${appState.action.length > 34 ? appState.action.slice(0, 32) + '…' : appState.action}` : statusLabel(st);
    }
    const step = $('step-chip');
    if (step) {
      if (busy && appState.step > 0) {
        let txt = `Step ${appState.step}`;
        if (appState.latency_ms > 0) txt += ` · ${(appState.latency_ms / 1000).toFixed(2)}s`;
        step.textContent = txt;
        step.classList.remove('hidden');
      } else step.classList.add('hidden');
    }
    syncModelSelects();
    const page = appState.page || {};
    const targetChip = $('target-chip');
    if (targetChip) targetChip.textContent = appState.mode === 'desktop' ? 'Native app · X11 desktop window' : 'Basejump Computer · real Brave window';
    renderTabs();
    renderOverlay();
    if ($('mirror-url')) $('mirror-url').textContent = page.url || 'connecting…';
    if ($('page-title')) $('page-title').textContent = page.title || 'Basejump Computer';
    if ($('page-url')) $('page-url').textContent = page.url || 'http://127.0.0.1:4180/lab/';
    document.title = page.title ? `Basejump — ${page.title}` : 'Basejump — Computer Use for Linux';

    if (st === 'acting' && appState.action) showActionMarker(appState.action);
    renderApproval();
    // Hands-free approvals: if the user has already used voice this session, re-arm listening
    // while an approval bar is visible so they can simply say "approve" or "cancel".
    if (st === 'waiting_approval' && prevStatus !== 'waiting_approval' && !listening && mic.ctx && mic.hadUserVoice) {
      startListening({ auto: true });
      showSubtitle('Say “approve” or “cancel” — or use the buttons.', 6000);
    }
    updateOrb();

    // Announce meaningful transitions as compact orb text.
    if (prevStatus && prevStatus !== st) {
      if (st === 'thinking' && prevStatus === 'idle') hideSubtitle();
      else if (st === 'waiting_approval') showSubtitle('Waiting for your approval…', 5000);
      else if (st === 'idle' && prevStatus !== 'thinking') hideSubtitle();
    }
  }

  function renderApproval() {
    const bar = $('approval-bar');
    const p = appState.pending;
    if (!p || appState.status !== 'waiting_approval') {
      bar.classList.add('hidden');
      bar.innerHTML = '';
      prevPendingKey = '';
      return;
    }
    const key = `${p.id}|${p.text}`;
    if (key === prevPendingKey) return;
    prevPendingKey = key;
    bar.classList.remove('hidden');
    bar.innerHTML = '<span class="ap-icon">◈</span><div class="ap-text"></div><button type="button" class="btn ghost" data-ap="cancel">Cancel</button><button type="button" class="btn primary" data-ap="approve">Approve</button>';
    const txt = bar.querySelector('.ap-text');
    txt.textContent = p.text || 'Allow this action?';
    if (p.detail) { const sm = document.createElement('small'); sm.textContent = p.detail; txt.appendChild(sm); }
    bar.querySelector('[data-ap="cancel"]').addEventListener('click', () => sendApproval(false));
    bar.querySelector('[data-ap="approve"]').addEventListener('click', () => sendApproval(true));
  }

  async function sendApproval(approve) {
    const buttons = document.querySelectorAll('#approval-bar .btn');
    buttons.forEach(b => b.disabled = true);
    try {
      const r = await fetch('/api/approval', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ approve: !!approve }) });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.message || `HTTP ${r.status}`);
    } catch (err) {
      toast(`Could not ${approve ? 'approve' : 'cancel'}: ${err.message}`, 'error');
      buttons.forEach(b => b.disabled = false);
    }
  }

  // ---------- activity log ----------
  function appendLog(item, scroll = true) {
    const act = $('activity');
    if (!act) return;
    const el = document.createElement('div');
    el.className = `log-item ${item.kind || 'system'}`;
    const ico = document.createElement('span'); ico.className = 'log-ico'; ico.textContent = ICONS[item.kind] || '•';
    const body = document.createElement('div'); body.className = 'log-body';
    const txt = document.createElement('span'); txt.className = 'log-text'; txt.textContent = item.text || '';
    const meta = document.createElement('span'); meta.className = 'log-meta'; meta.textContent = item.time || '';
    if (item.detail) {
      const det = document.createElement('span'); det.className = 'log-detail'; det.textContent = item.detail;
      body.append(txt, det, meta);
    } else {
      body.append(txt, meta);
    }
    el.append(ico, body);
    act.appendChild(el);
    while (act.children.length > 150) act.firstElementChild.remove();
    if (scroll) act.scrollTop = act.scrollHeight;
  }
  function renderLogs() {
    const act = $('activity');
    if (act) act.innerHTML = '';
    logs.forEach(it => appendLog(it, false));
    if (act) act.scrollTop = act.scrollHeight;
  }

  // ---------- mirror (single-flight, latest-frame-wins) ----------
  let mirrorBusy = false;
  let mirrorPendingTs = null;
  let displaySeq = 0;
  function setMirrorFrame(ts) {
    if (document.hidden) return;
    mirrorPendingTs = ts || Date.now();
    if (!mirrorBusy) pumpMirror();
  }
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && frameTs) setMirrorFrame(frameTs);
  });
  function pumpMirror() {
    if (mirrorBusy || mirrorPendingTs == null) return;
    const ts = mirrorPendingTs;
    mirrorPendingTs = null;
    const img = $('mirror');
    const view = $('mirror-view');
    const url = `/api/screen.jpg?ts=${encodeURIComponent(ts)}`;
    mirrorBusy = true;
    const loader = new Image();
    loader.onload = () => {
      if (img.dataset.src !== url) {
        img.dataset.src = url;
        img.src = url;
        displaySeq++;
      }
      view.classList.add('ready');
      $('live-dot')?.classList.remove('off');
      mirrorBusy = false;
      if (mirrorPendingTs != null) pumpMirror();
    };
    loader.onerror = () => {
      $('live-dot')?.classList.add('off');
      mirrorBusy = false;
      if (mirrorPendingTs != null) pumpMirror();
    };
    loader.src = url;
  }

  // ---------- optimistic action marker over the mirror ----------
  let lastMarkerKey = '';
  function showActionMarker(actionText) {
    const layer = $('action-layer');
    const img = $('mirror');
    const view = $('mirror-view');
    if (!layer || !img || !view || !actionText) return;
    const action = String(actionText);
    const key = `${appState.step || 0}|${action}|${appState.updated_at || ''}`;
    if (key === lastMarkerKey) return;
    lastMarkerKey = key;
    const m = action.match(/\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)/);
    if (!m) return;
    const x = Number(m[1]), y = Number(m[2]);
    const nw = img.naturalWidth || 1408, nh = img.naturalHeight || 777;
    const vw = view.clientWidth || nw, vh = view.clientHeight || nh;
    if (!nw || !nh || !vw || !vh) return;
    const scale = Math.min(vw / nw, vh / nh);
    const ox = (vw - nw * scale) / 2, oy = (vh - nh * scale) / 2;
    const px = ox + x * scale, py = oy + y * scale;
    const el = document.createElement('span');
    el.className = 'action-ripple';
    el.style.left = `${px}px`;
    el.style.top = `${py}px`;
    layer.appendChild(el);
    setTimeout(() => el.remove(), 620);
    while (layer.children.length > 8) layer.firstElementChild.remove();
  }

  // ---------- event stream ----------
  let es = null;
  function connectEvents() {
    es = new EventSource('/api/events');
    es.onopen = () => { $('live-dot')?.classList.remove('off'); };
    es.onerror = () => { $('live-dot')?.classList.add('off'); };
    es.onmessage = (e) => {
      let ev;
      try { ev = JSON.parse(e.data); } catch { return; }
      handleEvent(ev);
    };
  }
  function handleEvent(ev) {
    switch (ev.type) {
      case 'state': {
        const prevStatus = appState.status;
        appState = Object.assign({}, appState, ev.state || {});
        onStateChange(prevStatus);
        break;
      }
      case 'logs':
        logs = Array.isArray(ev.logs) ? ev.logs : [];
        renderLogs();
        break;
      case 'log':
        if (ev.item) {
          logs.push(ev.item);
          if (logs.length > 160) logs = logs.slice(-160);
          appendLog(ev.item, true);
          if (ev.item.kind === 'done') showSubtitle(ev.item.text, 5200);
        }
        break;
      case 'frame':
        frameTs = ev.ts || Date.now();
        setMirrorFrame(frameTs);
        break;
      case 'speak':
        if (appState.tts_enabled && ev.text) speakText(ev.text);
        break;
      default: break;
    }
  }

  // ---------- local TTS playback (with barge-in) ----------
  let tts = { active: false, playing: false, abort: null, url: null, startedAt: 0 };
  function stopTts() {
    if (tts.abort) { try { tts.abort.abort(); } catch {} }
    const audio = $('tts-audio');
    if (audio) {
      audio.onended = null; audio.onerror = null; audio.onplaying = null;
      try { audio.pause(); } catch {}
      audio.removeAttribute('src');
      try { audio.load(); } catch {}
    }
    if (tts.url) { try { URL.revokeObjectURL(tts.url); } catch {} }
    tts = { active: false, playing: false, abort: null, url: null, startedAt: 0 };
  }
  async function speakText(text) {
    if (!text || tts.active) return;
    const ac = new AbortController();
    tts = { active: true, playing: false, abort: ac, url: null, startedAt: 0 };
    try {
      const r = await fetch('/api/tts', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ text }), signal: ac.signal });
      if (!r.ok) { if (tts.abort === ac) stopTts(); return; }
      const blob = await r.blob();
      if (!blob.size || ac.signal.aborted) { if (tts.abort === ac) stopTts(); return; }
      const url = URL.createObjectURL(blob);
      if (tts.abort !== ac) { URL.revokeObjectURL(url); return; }
      tts.url = url;
      const audio = $('tts-audio');
      tts.startedAt = performance.now();
      audio.onplaying = () => { if (tts.abort === ac) tts.playing = true; };
      audio.onended = () => { if (tts.abort === ac) stopTts(); };
      audio.onerror = () => { if (tts.abort === ac) stopTts(); };
      audio.src = url;
      await audio.play().catch(() => { if (tts.abort === ac) stopTts(); });
    } catch (err) {
      if (!ac.signal.aborted && tts.abort === ac) stopTts();
    }
  }
  function bargeIn() {
    if (!tts.active) return;
    stopTts();
    showSubtitle('Listening…', 1400);
  }

  // ---------- commands ----------
  let submitting = false;
  async function submitCommand(text, source = 'text') {
    const clean = String(text || '').trim();
    if (!clean) return { ok: false };
    try {
      const r = await fetch('/api/command', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ text: clean, source }) });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || data.ok === false) {
        toast(data.message || 'Basejump could not start that.', r.status === 409 ? 'warn' : 'error', 4200);
        return { ok: false, ...data };
      }
      if (data.result === 'steered' || data.message === 'steered') {
        toast('Steered the current task.', 'info', 1800);
      }
      return { ok: true, ...data };
    } catch (err) {
      toast(`Cannot reach the Basejump backend: ${err.message || err}`, 'error', 4600);
      return { ok: false };
    }
  }

  function bindControls() {
    const form = $('command-dock'), input = $('cmd-input');
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const text = input.value;
      if (!text.trim()) return;
      if (submitting) return;
      submitting = true;
      const res = await submitCommand(text, 'text');
      submitting = false;
      if (res.ok) input.value = '';
    });

    $('approval-toggle').addEventListener('change', async (e) => {
      const val = e.target.checked;
      try {
        const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ approval_enabled: val }) });
        if (!r.ok) throw new Error('failed');
        toast(val ? 'Basejump will ask before risky clicks like Send.' : 'Risky clicks will run without asking.', 'info', 2400);
      } catch { e.target.checked = !val; toast('Could not save that setting.', 'error'); }
    });
    $('tts-toggle').addEventListener('change', async (e) => {
      const val = e.target.checked;
      try {
        const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ tts_enabled: val }) });
        if (!r.ok) throw new Error('failed');
      } catch { e.target.checked = !val; toast('Could not save that setting.', 'error'); }
    });
    $('mouse-speed')?.addEventListener('change', async (e) => {
      const val = e.target.value;
      try {
        const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ mouse_speed: val }) });
        if (!r.ok) throw new Error('failed');
        toast(`Mouse speed: ${val}.`, 'info', 1800);
      } catch { e.target.value = appState.mouse_speed || 'normal'; toast('Could not save that setting.', 'error'); }
    });
    $('model-select')?.addEventListener('change', async (e) => {
      const val = e.target.value;
      const info = modelCatalog.find(m => m.id === val) || {};
      const label = info.label || val.replace(/^opencode-go\//, '');
      try {
        const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ model: val }) });
        if (!r.ok) throw new Error('failed');
        const price = modelPriceShort(info);
        toast(`Brain model: ${label}${price ? ' · ' + price : ''}`, 'info', 2400);
      } catch { e.target.value = appState.model || ''; toast('Could not switch the brain model.', 'error'); }
    });
    $('code-model-select')?.addEventListener('change', async (e) => {
      const val = e.target.value;
      const info = modelCatalog.find(m => m.id === val) || {};
      const label = info.label || val.replace(/^opencode-go\//, '');
      try {
        const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ code_model: val }) });
        if (!r.ok) throw new Error('failed');
        const price = modelPriceShort(info);
        toast(`Code model: ${label}${price ? ' · ' + price : ''}`, 'info', 2400);
      } catch { e.target.value = appState.code_model || ''; toast('Could not switch the code model.', 'error'); }
    });

    $('stop-btn').addEventListener('click', async () => {
      try { await fetch('/api/stop', { method: 'POST' }); } catch { toast('Could not stop — is the backend running?', 'error'); }
    });
    $('reset-btn').addEventListener('click', async () => {
      if (isBusy(appState.status)) { toast('Press Stop first, then reset to Lab home.', 'warn', 2600); return; }
      const btn = $('reset-btn'); btn.disabled = true;
      try {
        const r = await fetch('/api/reset', { method: 'POST' });
        const data = await r.json().catch(() => ({}));
        if (!r.ok || data.ok === false) throw new Error(data.message || `HTTP ${r.status}`);
        showSubtitle('Opened Basejump Lab home.', 2400);
      } catch (err) { toast(err.message || 'Could not reset the browser.', 'error'); }
      finally { btn.disabled = false; }
    });
    document.querySelectorAll('.suggest').forEach(btn => btn.addEventListener('click', async () => {
      if (isBusy(appState.status)) return;
      const cmd = btn.dataset.cmd || '';
      if (cmd) await submitCommand(cmd, 'suggestion');
    }));

    // Keyboard: tap Space toggles hands-free listening; hold Space = push-to-talk (finalize on release).
    let spaceKey = null;
    const typingTarget = (e) => {
      const tgt = e.target;
      return !!(tgt && tgt.closest && tgt.closest('input, textarea, [contenteditable="true"]'));
    };
    window.addEventListener('keydown', (e) => {
      if (e.code !== 'Space' || e.repeat || e.metaKey || e.ctrlKey || e.altKey || typingTarget(e)) return;
      e.preventDefault();
      if (spaceKey) return;
      if (listening) { spaceKey = { wasListening: true, t: performance.now() }; return; }
      spaceKey = { wasListening: false, t: performance.now() };
      startListening({ ptt: true });
    });
    window.addEventListener('keyup', (e) => {
      if (e.code !== 'Space' || !spaceKey) return;
      const held = performance.now() - spaceKey.t;
      const info = spaceKey; spaceKey = null;
      if (info.wasListening) return;
      if (held < 220) {
        // quick tap = stay listening hands-free
        if (mic.session) mic.session.ptt = false;
      } else {
        releasePtt();
      }
    });
    window.addEventListener('blur', () => {
      if (!spaceKey) return;
      const info = spaceKey; spaceKey = null;
      if (!info.wasListening && performance.now() - info.t >= 220) releasePtt();
    });

    // Escape twice quickly stops the current task (article-style interrupt).
    let escAt = 0;
    window.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || e.repeat) return;
      const now = performance.now();
      if (now - escAt < 700) {
        escAt = 0;
        fetch('/api/stop', { method: 'POST' }).catch(() => {});
      } else {
        escAt = now;
        if (isBusy(appState.status)) showSubtitle('Press Esc again to stop', 1400);
      }
    });

    // Orb + mic buttons.
    $('orb').addEventListener('click', toggleListening);
    $('cmd-mic').addEventListener('click', toggleListening);
    $('orb-stop').addEventListener('click', (e) => { e.stopPropagation(); stopListening(); });
  }

  // ---------- low-latency voice capture: 16 kHz AudioWorklet PCM -> WAV -> local Cohere ----------
  const VAD = {
    threshold: 0.012, noiseFactor: 2.4, onsetFrames: 3,
    silenceMs: 520, pttSilenceMs: 360, preRollChunks: 12, tailChunks: 10,
    maxUtteranceMs: 20000,
  };
  let listening = false;
  const mic = {
    stream: null, ctx: null, node: null, source: null, ready: false,
    ring: [], noiseFloor: 0.008, session: null, nextId: 0,
    transcribing: 0, hadUserVoice: false, lastText: '', lastTextAt: 0,
  };

  function freshSession(ptt = false) {
    return { id: ++mic.nextId, chunks: [], speaking: false, aboveCount: 0, lastVoiceAt: 0, lastVoiceIdx: 0, startedAt: 0, ptt: !!ptt, finalized: false };
  }

  function toggleListening() { if (listening) stopListening(); else startListening(); }

  async function startListening(opts = {}) {
    if (opts.ptt && tts.active) stopTts();
    if (listening) return;
    listening = true;
    mic.hadUserVoice = true;
    mic.session = freshSession(!!opts.ptt);
    mic.ring = [];
    $('command-dock')?.classList.add('listening');
    updateOrb();
    hideSubtitle();
    const ok = await ensureMic();
    if (!ok && listening) stopListening();
  }

  function stopListening() {
    if (!listening) { updateOrb(); return; }
    listening = false;
    mic.session = null;
    mic.ring = [];
    $('command-dock')?.classList.remove('listening');
    updateOrb();
  }

  async function ensureMic() {
    if (mic.ready) {
      if (mic.ctx?.state === 'suspended') await mic.ctx.resume().catch(() => {});
      return true;
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      toast('Microphone API is not available in this browser. You can type commands below.', 'warn', 4200);
      return false;
    }
    try {
      mic.stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const AC = window.AudioContext || window.webkitAudioContext;
      mic.ctx = new AC({ sampleRate: 16000, latencyHint: 'interactive' });
      if (mic.ctx.state === 'suspended') await mic.ctx.resume().catch(() => {});
      if (Math.round(mic.ctx.sampleRate) !== 16000) throw new Error(`AudioContext sampleRate is ${mic.ctx.sampleRate}, need 16000`);
      await mic.ctx.audioWorklet.addModule('/static/pcm-worklet.js');
      mic.source = mic.ctx.createMediaStreamSource(mic.stream);
      mic.node = new AudioWorkletNode(mic.ctx, 'pcm-capture');
      mic.node.port.onmessage = (ev) => onPcmChunk(ev.data);
      const mute = mic.ctx.createGain();
      mute.gain.value = 0;
      mic.source.connect(mic.node);
      mic.node.connect(mute);
      mute.connect(mic.ctx.destination);
      mic.ready = true;
      return true;
    } catch (err) {
      console.warn('mic init failed', err);
      try { mic.stream?.getTracks().forEach(t => t.stop()); } catch {}
      try { mic.ctx?.close(); } catch {}
      mic.stream = mic.ctx = mic.node = mic.source = null; mic.ready = false;
      toast('Microphone could not start here. You can still type a command below.', 'warn', 4200);
      return false;
    }
  }

  function wav16kBlob(chunks) {
    let samples = 0;
    for (const c of chunks) samples += c.length;
    const total = samples * 2;
    const header = new ArrayBuffer(44);
    const v = new DataView(header);
    const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
    w(0, 'RIFF'); v.setUint32(4, 36 + total, true); w(8, 'WAVE'); w(12, 'fmt ');
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, 16000, true); v.setUint32(28, 32000, true); v.setUint16(32, 2, true);
    v.setUint16(34, 16, true); w(36, 'data'); v.setUint32(40, total, true);
    return new Blob([header, ...chunks.map(c => c.buffer)], { type: 'audio/wav' });
  }

  let bargeFrames = 0;
  function onPcmChunk(msg) {
    let pcm;
    try { pcm = new Int16Array(msg.pcm); } catch { return; }
    if (!pcm.length) return;
    const rms = Number(msg.rms) || 0;
    const now = performance.now();
    const chunk = { pcm, rms };

    // Barge-in: sustained loud speech while TTS is audibly playing cancels playback.
    // Ignore the first ~180 ms after play starts so startup click/AEC transients don't self-trigger.
    const audioEl = $('tts-audio');
    const audible = !!(audioEl && tts.playing && (audioEl.currentTime || 0) > 0.06);
    if (tts.active && listening && audible && now - tts.startedAt > 300) {
      const strongGate = Math.max(0.09, mic.noiseFloor * 8.0);
      if (rms > strongGate) bargeFrames++; else bargeFrames = 0;
      if (bargeFrames >= 8) {
        bargeFrames = 0;
        const pre = (mic.ring || []).slice(-VAD.preRollChunks);
        const prior = mic.session && mic.session.chunks ? mic.session.chunks.slice(-2) : [];
        bargeIn();
        mic.session = freshSession(false);
        mic.ring = [];
        if (mic.session) {
          mic.session.speaking = true;
          mic.session.chunks = [...pre, ...prior, chunk];
          mic.session.startedAt = now;
          mic.session.lastVoiceAt = now;
          mic.session.lastVoiceIdx = mic.session.chunks.length - 1;
        }
        return;
      }
    } else {
      bargeFrames = 0;
    }

    if (!listening || !mic.session) {
      mic.ring.push(chunk);
      while (mic.ring.length > VAD.preRollChunks) mic.ring.shift();
      return;
    }
    const s = mic.session;
    if (!s.speaking) {
      mic.ring.push(chunk);
      while (mic.ring.length > VAD.preRollChunks) mic.ring.shift();
      const threshold = Math.max(VAD.threshold, mic.noiseFloor * VAD.noiseFactor);
      if (rms > threshold) {
        s.aboveCount++;
        if (s.aboveCount >= VAD.onsetFrames) {
          s.speaking = true;
          s.chunks = mic.ring.slice();
          s.startedAt = now;
          s.lastVoiceAt = now;
          s.lastVoiceIdx = s.chunks.length - 1;
          mic.ring = [];
        }
      } else {
        s.aboveCount = 0;
        mic.noiseFloor = mic.noiseFloor * 0.965 + rms * 0.035;
      }
      return;
    }
    s.chunks.push(chunk);
    const threshold = Math.max(VAD.threshold, mic.noiseFloor * VAD.noiseFactor);
    if (rms > threshold) { s.lastVoiceAt = now; s.lastVoiceIdx = s.chunks.length - 1; }
    const silenceLimit = appState.status === 'waiting_approval' ? 250 : VAD.silenceMs;
    if ((now - s.lastVoiceAt >= silenceLimit) || (now - s.startedAt >= VAD.maxUtteranceMs)) {
      finalizeSession(s);
    }
  }

  function finalizeSession(s, { stopAfter = false } = {}) {
    if (!s || s.finalized) return;
    s.finalized = true;
    const stop = stopAfter || s.ptt;
    const end = Math.min(s.chunks.length, s.lastVoiceIdx + 1 + VAD.tailChunks);
    const chunks = s.chunks.slice(0, end);
    if (listening) {
      if (stop) stopListening();
      else { mic.session = freshSession(false); mic.ring = []; }
    }
    if (!chunks.length) return;
    let samples = 0; for (const c of chunks) samples += c.pcm.length;
    if (samples < 3200) return; // < 200 ms, not a real utterance
    const blob = wav16kBlob(chunks.map(c => c.pcm));
    transcribeAndHandle(blob, s.id);
  }

  function releasePtt() {
    if (!listening) return;
    const s = mic.session;
    if (s && s.speaking && s.chunks.length) finalizeSession(s, { stopAfter: true });
    else stopListening();
  }

  async function transcribeAndHandle(blob, uttId) {
    mic.transcribing++;
    updateOrb();
    showTranscript('Transcribing on this machine…', true);
    const t0 = performance.now();
    try {
      const fd = new FormData();
      fd.append('audio', blob, 'utterance.wav');
      const r = await fetch('/api/transcribe', { method: 'POST', body: fd });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || data.ok === false) throw new Error(data.error || `HTTP ${r.status}`);
      const text = String(data.text || '').trim();
      if (!text) { showTranscript('I heard only silence — try again.', true); return; }
      const now = performance.now();
      if (text === mic.lastText && now - mic.lastTextAt < 1600) {
        showTranscript(text, false);
        return;
      }
      mic.lastText = text; mic.lastTextAt = now;
      showTranscript(text, false);
      const res = await submitCommand(text, 'voice');
      if (res && res.ok && res.result === 'approved') hideSubtitle();
    } catch (err) {
      showTranscript('Voice failed', true);
      toast(`Local transcription failed: ${err.message || err}`, 'error', 4800);
    } finally {
      mic.transcribing = Math.max(0, mic.transcribing - 1);
      updateOrb();
    }
  }

  window.addEventListener('pagehide', () => {
    try { mic.stream?.getTracks().forEach(t => t.stop()); } catch {}
    try { mic.ctx?.close(); } catch {}
    mic.ready = false; mic.stream = mic.ctx = mic.node = mic.source = null;
  });

  // ---------- init ----------
  function init() {
    bindControls();
    updateOrb();
    loadModels();
    connectEvents();
    // Recover gracefully if the tab was backgrounded and SSE reconnects.
    window.addEventListener('online', () => { if (es && es.readyState === 2) connectEvents(); });
  }
  init();
})();
