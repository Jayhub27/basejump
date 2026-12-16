// Skydive Linux UI: SSE live state + real browser mirror + commands + voice loop + TTS.
(() => {
  const $ = (id) => document.getElementById(id);
  const ICONS = { user: 'You', thought: '✦', action: '➤', result: '✓', done: '★', error: '!', warn: '!', approval: '◈', system: '●' };
  let appState = {
    status: 'idle', goal: '', task_id: 0, step: 0, thought: '', action: '',
    approval_enabled: true, tts_enabled: true, pending: null, page: { url: '', title: '' }, latency_ms: 0, model: '',
  };
  let logs = [];
  let prevPendingKey = '';
  let frameTs = 0;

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
      label.textContent = mic.busy ? 'Transcribing…' : 'Listening';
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

  function onStateChange(prevStatus) {
    const st = appState.status;
    $('approval-toggle').checked = !!appState.approval_enabled;
    $('tts-toggle').checked = !!appState.tts_enabled;
    const busy = isBusy(st);
    document.body.classList.toggle('busy', busy);
    $('stop-btn').classList.toggle('hidden', !busy);
    $('cmd-send').disabled = busy;
    $('cmd-input').placeholder = busy ? 'Skydive is working — press Stop to interrupt' : 'Tell Skydive what to do on this computer…';

    const chip = $('status-chip');
    if (chip) {
      chip.className = `status-chip ${st}`;
      chip.textContent = st === 'acting' && appState.action ? `Working: ${appState.action.length > 34 ? appState.action.slice(0, 32) + '…' : appState.action}` : statusLabel(st);
    }
    const step = $('step-chip');
    if (step) {
      if (busy && appState.step > 0) { step.textContent = `Step ${appState.step}`; step.classList.remove('hidden'); }
      else step.classList.add('hidden');
    }
    const page = appState.page || {};
    if ($('mirror-url')) $('mirror-url').textContent = page.url || 'connecting…';
    if ($('page-title')) $('page-title').textContent = page.title || 'Skydive Computer';
    if ($('page-url')) $('page-url').textContent = page.url || 'http://127.0.0.1:4180/lab/';
    document.title = page.title ? `Skydive — ${page.title}` : 'Skydive — Computer Use for Linux';

    renderApproval();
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
    body.append(txt, meta);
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

  // ---------- mirror ----------
  function setMirrorFrame(ts) {
    const img = $('mirror');
    const view = $('mirror-view');
    const url = `/api/screen.jpg?ts=${encodeURIComponent(ts || Date.now())}`;
    const loader = new Image();
    loader.onload = () => {
      img.src = url;
      view.classList.add('ready');
      $('live-dot')?.classList.remove('off');
    };
    loader.onerror = () => { $('live-dot')?.classList.add('off'); };
    loader.src = url;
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

  // ---------- local TTS playback ----------
  let ttsUrl = null;
  let ttsPlaying = false;
  async function speakText(text) {
    if (!text || listening) return;
    if (ttsPlaying) return;
    ttsPlaying = true;
    try {
      const r = await fetch('/api/tts', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ text }) });
      if (!r.ok) return;
      const blob = await r.blob();
      if (!blob.size) return;
      if (ttsUrl) URL.revokeObjectURL(ttsUrl);
      ttsUrl = URL.createObjectURL(blob);
      const audio = $('tts-audio');
      audio.src = ttsUrl;
      await audio.play().catch(() => {});
    } catch { /* speech is optional */ }
    finally { ttsPlaying = false; }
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
        toast(data.message || 'Skydive could not start that.', r.status === 409 ? 'warn' : 'error', 4200);
        return { ok: false, ...data };
      }
      return { ok: true, ...data };
    } catch (err) {
      toast(`Cannot reach the Skydive backend: ${err.message || err}`, 'error', 4600);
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
        toast(val ? 'Skydive will ask before risky clicks like Send.' : 'Risky clicks will run without asking.', 'info', 2400);
      } catch { e.target.checked = !val; toast('Could not save that setting.', 'error'); }
    });
    $('tts-toggle').addEventListener('change', async (e) => {
      const val = e.target.checked;
      try {
        const r = await fetch('/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ tts_enabled: val }) });
        if (!r.ok) throw new Error('failed');
      } catch { e.target.checked = !val; toast('Could not save that setting.', 'error'); }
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
        showSubtitle('Opened Skydive Lab home.', 2400);
      } catch (err) { toast(err.message || 'Could not reset the browser.', 'error'); }
      finally { btn.disabled = false; }
    });
    document.querySelectorAll('.suggest').forEach(btn => btn.addEventListener('click', async () => {
      if (isBusy(appState.status)) return;
      const cmd = btn.dataset.cmd || '';
      if (cmd) await submitCommand(cmd, 'suggestion');
    }));

    // Keyboard: Space toggles listening when not typing.
    window.addEventListener('keydown', (e) => {
      const tgt = e.target;
      if (tgt && tgt.closest && tgt.closest('input, textarea, [contenteditable="true"]')) return;
      if (e.code === 'Space' && !e.repeat && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        toggleListening();
      }
    });

    // Orb + mic buttons.
    $('orb').addEventListener('click', toggleListening);
    $('cmd-mic').addEventListener('click', toggleListening);
    $('orb-stop').addEventListener('click', (e) => { e.stopPropagation(); stopListening(); });
  }

  // ---------- voice capture (local WebM -> local Cohere transcription) ----------
  let listening = false;
  const mic = {
    stream: null, ctx: null, analyser: null, data: null, recorder: null, chunks: [],
    timer: null, speechStarted: false, lastSpeechAt: 0, startedAt: 0, busy: false,
  };

  function toggleListening() { if (listening) stopListening(); else startListening(); }

  async function startListening() {
    if (listening) return;
    listening = true;
    $('command-dock')?.classList.add('listening');
    updateOrb();
    hideSubtitle();
    const ok = await ensureMic();
    if (!ok) { stopListening(); return; }
    if (listening) beginRecLoop();
  }

  function stopListening() {
    if (!listening) { updateOrb(); return; }
    listening = false;
    clearTimeout(mic.timer); mic.timer = null;
    try { if (mic.recorder && mic.recorder.state !== 'inactive') { mic.recorder.onstop = null; mic.recorder.stop(); } } catch {}
    mic.recorder = null; mic.chunks = []; mic.speechStarted = false;
    if (mic.stream) { try { mic.stream.getTracks().forEach(t => t.stop()); } catch {} mic.stream = null; }
    if (mic.ctx) { try { mic.ctx.close(); } catch {} mic.ctx = null; }
    mic.analyser = null;
    $('command-dock')?.classList.remove('listening');
    updateOrb();
  }

  async function ensureMic() {
    if (mic.stream) return true;
    if (!navigator.mediaDevices?.getUserMedia) {
      toast('Microphone API is not available in this browser. You can type commands below.', 'warn', 4200);
      return false;
    }
    try {
      mic.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      mic.ctx = new (window.AudioContext || window.webkitAudioContext)();
      if (mic.ctx.state === 'suspended') await mic.ctx.resume().catch(() => {});
      const src = mic.ctx.createMediaStreamSource(mic.stream);
      mic.analyser = mic.ctx.createAnalyser();
      mic.analyser.fftSize = 1024;
      mic.analyser.smoothingTimeConstant = 0.25;
      mic.data = new Uint8Array(mic.analyser.fftSize);
      src.connect(mic.analyser);
      return true;
    } catch (err) {
      toast('Microphone permission was not granted. You can still type a command below.', 'warn', 4200);
      return false;
    }
  }

  function rms() {
    if (!mic.analyser) return 0;
    mic.analyser.getByteTimeDomainData(mic.data);
    let sum = 0;
    for (let i = 0; i < mic.data.length; i++) { const v = (mic.data[i] - 128) / 128; sum += v * v; }
    return Math.sqrt(sum / mic.data.length);
  }
  function pickMime() {
    for (const t of ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4']) {
      if (window.MediaRecorder?.isTypeSupported?.(t)) return t;
    }
    return '';
  }

  function beginRecLoop() {
    clearInterval(mic.timer); mic.timer = null;
    if (!listening || mic.busy || !mic.stream) return;
    let recorder;
    try {
      const mime = pickMime();
      recorder = mime ? new MediaRecorder(mic.stream, { mimeType: mime }) : new MediaRecorder(mic.stream);
    } catch (err) {
      console.warn('MediaRecorder unavailable', err);
      return;
    }
    mic.recorder = recorder; mic.chunks = []; mic.speechStarted = false; mic.lastSpeechAt = 0; mic.startedAt = performance.now();
    recorder.ondataavailable = (e) => { if (e.data && e.data.size > 0) mic.chunks.push(e.data); };
    recorder.onstop = () => {
      clearInterval(mic.timer); mic.timer = null;
      const hadSpeech = mic.speechStarted;
      const chunks = mic.chunks.slice(); mic.chunks = []; mic.recorder = null;
      if (!hadSpeech || !chunks.length) {
        if (listening && !mic.busy) setTimeout(beginRecLoop, 80);
        return;
      }
      const blob = new Blob(chunks, { type: recorder.mimeType || 'audio/webm' });
      transcribeAndHandle(blob);
    };
    recorder.start();
    let noiseFloor = 0.006;
    mic.timer = setInterval(() => {
      if (!listening || !mic.analyser) return;
      const level = rms();
      const now = performance.now();
      const threshold = Math.max(0.014, noiseFloor * 2.6);
      if (level > threshold) {
        mic.speechStarted = true; mic.lastSpeechAt = now;
      } else {
        noiseFloor = noiseFloor * 0.965 + level * 0.035;
        if (mic.speechStarted && now - mic.lastSpeechAt > 950) { try { recorder.stop(); } catch {} return; }
      }
      if (mic.speechStarted && now - mic.startedAt > 16000) { try { recorder.stop(); } catch {} }
      else if (!mic.speechStarted && now - mic.startedAt > 24000) { mic.startedAt = now; try { recorder.stop(); } catch {} }
    }, 70);
  }

  async function transcribeAndHandle(blob) {
    if (mic.busy) return;
    mic.busy = true;
    updateOrb();
    showTranscript('Transcribing on this machine…', true);
    try {
      const fd = new FormData();
      fd.append('audio', blob, 'utterance.webm');
      const r = await fetch('/api/transcribe', { method: 'POST', body: fd });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || data.ok === false) throw new Error(data.error || `HTTP ${r.status}`);
      const text = String(data.text || '').trim();
      if (!text) { showTranscript('I heard only silence — try again.', true); }
      else {
        showTranscript(text, false);
        const res = await submitCommand(text, 'voice');
        if (res && res.ok && res.result === 'approved') hideSubtitle();
      }
    } catch (err) {
      showTranscript('Voice failed', true);
      toast(`Local transcription failed: ${err.message || err}`, 'error', 4800);
    } finally {
      mic.busy = false;
      if (listening) { updateOrb(); setTimeout(beginRecLoop, 180); }
    }
  }

  // ---------- init ----------
  function init() {
    bindControls();
    updateOrb();
    connectEvents();
    // Recover gracefully if the tab was backgrounded and SSE reconnects.
    window.addEventListener('online', () => { if (es && es.readyState === 2) connectEvents(); });
  }
  init();
})();
