// In-page overlay for the EspoCRM voice guide.
// Owns the browser-side audio (WebRTC mic and speaker) and draws the panel, captions,
// cursor and highlights. All agent logic lives in Python. The panel talks to Python through
// window.vaBridge, a Playwright binding; Python calls window.__va.ui(msg) to update it.
// Hosted mode (window.__VA_HOSTED) draws only the cursor and highlight: the panel, audio and
// captions live in the visitor's index.html, and this page is just what gets streamed.
(() => {
  if (window.top !== window || window.__va) return;
  const HOSTED = !!window.__VA_HOSTED;
  const GEMINI = window.__VA_PROVIDER === 'gemini';  // audio over the bridge instead of WebRTC

  const S = {
    pc: null, mic: null, audioEl: null, muted: false, live: false, player: null, cap: null, audioCtx: null,
    lines: new Map(), steps: new Map(), raf: 0, holdTimer: 0, root: null, el: {},
  };
  const bridge = (msg) => (window.vaBridge ? window.vaBridge(msg) : Promise.reject(new Error('bridge not ready')));

  const CSS = `
  :host { all: initial; }
  * { box-sizing: border-box; font-family: Inter, "Segoe UI", system-ui, sans-serif; }
  .layer { position: fixed; inset: 0; pointer-events: none; z-index: 2147483646; }
  .ring { position: fixed; border: 3px solid #f5a623; border-radius: 8px; opacity: 0;
    box-shadow: 0 0 0 4px rgba(245,166,35,.25), 0 0 24px rgba(245,166,35,.55);
    transition: left .35s ease, top .35s ease, width .35s ease, height .35s ease, opacity .2s; }
  .ring.on { opacity: 1; }
  .tag { position: fixed; background: #f5a623; color: #1a1a1a; font-size: 12px; font-weight: 600;
    padding: 3px 8px; border-radius: 6px; opacity: 0; transition: left .35s ease, top .35s ease, opacity .2s;
    white-space: nowrap; }
  .tag.on { opacity: 1; }
  .cursor { position: fixed; left: -40px; top: -40px; width: 26px; height: 26px; opacity: 0;
    transition: left .38s cubic-bezier(.3,.7,.3,1), top .38s cubic-bezier(.3,.7,.3,1), opacity .2s;
    filter: drop-shadow(0 2px 3px rgba(0,0,0,.5)); }
  .cursor.on { opacity: 1; }
  .ripple { position: fixed; width: 14px; height: 14px; margin: -7px 0 0 -7px; border-radius: 50%;
    border: 2px solid #f5a623; animation: rip .55s ease-out forwards; }
  @keyframes rip { to { transform: scale(3.2); opacity: 0; } }

  .panel { position: fixed; right: 16px; bottom: 16px; width: 340px; max-width: calc(100vw - 32px);
    background: rgba(17,20,27,.97); color: #e7e9ee; border: 1px solid #343a46; border-radius: 14px;
    box-shadow: 0 12px 36px rgba(0,0,0,.45); z-index: 2147483647; pointer-events: auto;
    display: flex; flex-direction: column; overflow: hidden; font-size: 13px; }
  .panel.through { pointer-events: none; }
  .panel.min .body { display: none; }
  .hdr { display: flex; align-items: center; gap: 8px; padding: 10px 12px; border-bottom: 1px solid #262b35; }
  .hdr b { font-size: 13px; font-weight: 600; flex: 1; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: #6b7280; flex: none; }
  .st { font-size: 12px; color: #a7adba; }
  .st-listening .dot { background: #22c55e; }
  .st-user .dot { background: #22c55e; animation: pulse 1s infinite; }
  .st-thinking .dot { background: #a78bfa; animation: pulse 1s infinite; }
  .st-speaking .dot { background: #38bdf8; animation: pulse .8s infinite; }
  .st-acting .dot { background: #f5a623; animation: pulse .6s infinite; }
  .st-error .dot { background: #ef4444; }
  @keyframes pulse { 50% { opacity: .35; } }
  .ib { background: none; border: 0; color: #a7adba; cursor: pointer; font-size: 16px; line-height: 1; padding: 2px 4px; }
  .lines { max-height: 190px; overflow-y: auto; padding: 8px 12px; display: flex; flex-direction: column; gap: 6px; }
  .lines:empty::before { content: "Press Start, allow the microphone, then talk. Try: \\"Show me how to add a new contact.\\""; color: #7d8493; }
  .ln { line-height: 1.4; }
  .ln .who { font-weight: 600; margin-right: 4px; }
  .ln.agent .who { color: #38bdf8; } .ln.user .who { color: #22c55e; }
  .ln.cut .tx::after { content: " —"; color: #7d8493; }
  .ln.pending .tx { color: #7d8493; }
  .steps { border-top: 1px solid #262b35; padding: 6px 12px; display: flex; flex-direction: column; gap: 3px; }
  .steps:empty { display: none; }
  .sp { display: flex; gap: 6px; font-size: 12px; color: #c9ced8; }
  .sp i { font-style: normal; width: 14px; text-align: center; flex: none; }
  .sp.running i { color: #f5a623; } .sp.done i { color: #22c55e; } .sp.failed i { color: #ef4444; }
  .sp.cancelled { color: #8b92a0; } .sp small { color: #8b92a0; }
  .ctl { display: flex; gap: 8px; align-items: center; padding: 10px 12px; border-top: 1px solid #262b35; }
  .btn { border: 1px solid #3a4150; background: #232833; color: #e7e9ee; border-radius: 8px; padding: 7px 12px;
    cursor: pointer; font-size: 13px; font-weight: 600; }
  .btn.primary { background: #2563eb; border-color: #2563eb; } .btn.danger { background: #3b1d22; border-color: #7f1d1d; }
  .btn:disabled { opacity: .5; cursor: default; }
  .lvl { flex: 1; height: 6px; background: #262b35; border-radius: 3px; overflow: hidden; }
  .lvl span { display: block; height: 100%; width: 0; background: #22c55e; transition: width .08s; }
  .txt { display: flex; gap: 6px; padding: 0 12px 12px; }
  .txt input { flex: 1; background: #1b1f28; border: 1px solid #343a46; color: #e7e9ee; border-radius: 8px;
    padding: 7px 9px; font-size: 13px; outline: none; }
  .txt input:focus { border-color: #2563eb; }
  .err { color: #fca5a5; padding: 0 12px 8px; font-size: 12px; }
  .err:empty { display: none; }
  `;

  const CURSOR_SVG = `<svg viewBox="0 0 24 24" width="26" height="26"><path d="M4 2l16 9.5-7 1.6-3.6 6.6z"
    fill="#fff" stroke="#111" stroke-width="1.6" stroke-linejoin="round"/></svg>`;

  function mount() {
    if (S.root) return;
    const host = document.createElement('div');
    host.id = 'va-host';
    document.documentElement.appendChild(host);
    const root = host.attachShadow({ mode: 'open' });
    S.root = root;
    const layer = `<div class="layer"><div class="ring"></div><div class="tag"></div><div class="cursor">${CURSOR_SVG}</div></div>`;
    if (HOSTED) {
      root.innerHTML = `<style>${CSS}</style>${layer}`;
      const q = (s) => root.querySelector(s);
      S.el = { ring: q('.ring'), tag: q('.tag'), cursor: q('.cursor'), layer: q('.layer') };
      return;
    }
    root.innerHTML = `<style>${CSS}</style>${layer}
      <div class="panel st-idle">
        <div class="hdr"><span class="dot"></span><b>EspoCRM voice guide</b><span class="st">Not connected</span>
          <button class="ib" data-a="min" title="Minimise">&#8211;</button></div>
        <div class="body">
          <div class="lines"></div>
          <div class="steps"></div>
          <div class="err"></div>
          <div class="ctl">
            <button class="btn primary" data-a="start">Start</button>
            <button class="btn" data-a="mute" disabled>Mute</button>
            <div class="lvl" title="Microphone level"><span></span></div>
          </div>
          <div class="txt"><input placeholder="Or type a message…" /><button class="btn" data-a="send">Send</button></div>
        </div>
      </div>`;
    const q = (s) => root.querySelector(s);
    S.el = {
      panel: q('.panel'), st: q('.st'), lines: q('.lines'), steps: q('.steps'), err: q('.err'),
      start: q('[data-a="start"]'), mute: q('[data-a="mute"]'), lvl: q('.lvl span'), input: q('.txt input'),
      ring: q('.ring'), tag: q('.tag'), cursor: q('.cursor'), layer: q('.layer'),
    };
    q('[data-a="min"]').onclick = () => S.el.panel.classList.toggle('min');
    S.el.start.onclick = () => (S.live ? stopCall() : startCall());
    S.el.mute.onclick = toggleMute;
    q('[data-a="send"]').onclick = sendText;
    // Keep EspoCRM's global keyboard shortcuts away from our text box.
    for (const t of ['keydown', 'keyup', 'keypress']) S.el.input.addEventListener(t, (e) => {
      e.stopPropagation();
      if (t === 'keydown' && e.key === 'Enter') sendText();
    });
    bridge({ type: 'overlay_ready' }).catch(() => {});
  }

  // ---------------------------------------------------------------- audio / WebRTC
  async function startCall() {
    setErr('');
    S.el.start.disabled = true;
    setStatus('thinking', 'Connecting…');
    try {
      const mic = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      S.mic = mic;
      meter(mic);
      if (GEMINI) await startGemini(mic);
      else await startWebRTC(mic);
      S.live = true;
      S.el.start.textContent = 'End';
      S.el.start.classList.remove('primary');
      S.el.start.classList.add('danger');
      S.el.mute.disabled = false;
      setStatus('listening', 'Listening');
    } catch (e) {
      setErr(String(e && e.message ? e.message : e));
      setStatus('error', 'Not connected');
      teardown();
    } finally {
      S.el.start.disabled = false;
    }
  }

  // Gemini: Python streams the voice to this page and gets the microphone back over the bridge.
  async function startGemini(mic) {
    S.player = window.__vaPcm.player((ev) => bridge({ type: 'audio_event', event: ev }).catch(() => {}));
    S.cap = await window.__vaPcm.capture(mic, (buf) => {
      if (S.live) bridge({ type: 'mic', data: window.__vaPcm.b64(buf) }).catch(() => {});
    });
    const res = await bridge({ type: 'start_call' });
    if (!res || res.error) throw new Error(res ? res.error : 'No answer from server');
  }

  // OpenAI: audio goes straight to OpenAI over WebRTC; Python joins the call from the side.
  async function startWebRTC(mic) {
    const pc = new RTCPeerConnection();
    S.pc = pc;
    S.audioEl = new Audio();
    S.audioEl.autoplay = true;
    pc.ontrack = (e) => { S.audioEl.srcObject = e.streams[0]; };
    pc.addTrack(mic.getAudioTracks()[0], mic);
    // Python handles events over the sideband. The browser only forwards playback events as a
    // second source, because they describe what this browser is actually playing.
    const dc = pc.createDataChannel('oai-events');
    dc.onmessage = (e) => {
      try {
        const ev = JSON.parse(e.data);
        if (ev.type && ev.type.startsWith('output_audio_buffer.')) bridge({ type: 'audio_event', event: ev }).catch(() => {});
      } catch (_) {}
    };
    pc.onconnectionstatechange = () => {
      bridge({ type: 'rtc_state', state: pc.connectionState }).catch(() => {});
      if (['failed', 'disconnected'].includes(pc.connectionState)) {
        setErr('Audio connection lost. Press Start to reconnect.');
        stopCall();
      }
    };
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    const res = await bridge({ type: 'start_call', sdp: offer.sdp });
    if (!res || res.error) throw new Error(res ? res.error : 'No answer from server');
    await pc.setRemoteDescription({ type: 'answer', sdp: res.sdp });
  }

  function teardown() {
    try { S.pc && S.pc.close(); } catch (_) {}
    if (S.mic) S.mic.getTracks().forEach((t) => t.stop());
    if (S.cap) S.cap.close();
    if (S.player) S.player.close();
    try { S.audioCtx && S.audioCtx.close(); } catch (_) {}
    cancelAnimationFrame(S.raf);
    S.el.lvl.style.width = '0';
    S.pc = null; S.mic = null; S.cap = null; S.player = null; S.audioCtx = null; S.live = false; S.muted = false;
    S.el.start.textContent = 'Start';
    S.el.start.classList.add('primary');
    S.el.start.classList.remove('danger');
    S.el.mute.disabled = true;
    S.el.mute.textContent = 'Mute';
  }

  function stopCall() {
    teardown();
    setStatus('idle', 'Not connected');
    bridge({ type: 'end_call' }).catch(() => {});
  }

  function toggleMute() {
    if (!S.mic) return;
    S.muted = !S.muted;
    S.mic.getAudioTracks().forEach((t) => { t.enabled = !S.muted; });
    S.el.mute.textContent = S.muted ? 'Unmute' : 'Mute';
  }

  function meter(stream) {
    try {
      const ctx = new AudioContext();
      S.audioCtx = ctx;
      const an = ctx.createAnalyser();
      an.fftSize = 512;
      ctx.createMediaStreamSource(stream).connect(an);
      const buf = new Uint8Array(an.fftSize);
      const tick = () => {
        an.getByteTimeDomainData(buf);
        let sum = 0;
        for (const v of buf) sum += (v - 128) * (v - 128);
        const rms = Math.sqrt(sum / buf.length) / 128;
        S.el.lvl.style.width = (S.muted ? 0 : Math.min(100, rms * 400)) + '%';
        S.raf = requestAnimationFrame(tick);
      };
      tick();
    } catch (_) {}
  }

  async function sendText() {
    const t = S.el.input.value.trim();
    if (!t) return;
    S.el.input.value = '';
    try {
      const r = await bridge({ type: 'text', text: t });
      if (r && r.error) setErr(r.error);
    } catch (e) { setErr(String(e)); }
  }

  // ---------------------------------------------------------------- rendering
  function setStatus(state, text) {
    const p = S.el.panel;
    p.className = p.className.replace(/\bst-\w+/g, '').trim() + ' st-' + state;
    S.el.st.textContent = text || state;
  }
  function setErr(t) { S.el.err.textContent = t || ''; }

  function line(m) {
    let el = S.lines.get(m.id);
    if (!el) {
      el = document.createElement('div');
      el.className = 'ln ' + m.who;
      el.innerHTML = `<span class="who">${m.who === 'agent' ? 'Guide:' : 'You:'}</span><span class="tx"></span>`;
      S.el.lines.appendChild(el);
      S.lines.set(m.id, el);
      while (S.el.lines.children.length > 14) {
        const first = S.el.lines.firstChild;
        for (const [k, v] of S.lines) if (v === first) S.lines.delete(k);
        first.remove();
      }
    }
    const tx = el.querySelector('.tx');
    // The first delta replaces the "…" placeholder; later deltas append.
    if (m.text != null) tx.textContent = m.append && !el.classList.contains('pending') ? tx.textContent + m.text : m.text;
    el.classList.toggle('pending', !!m.pending);
    if (m.cut) el.classList.add('cut');
    S.el.lines.scrollTop = S.el.lines.scrollHeight;
  }

  const ICON = { running: '●', done: '✓', failed: '✕', cancelled: '⏸' };
  function step(m) {
    let el = S.steps.get(m.id);
    if (!el) {
      el = document.createElement('div');
      S.el.steps.appendChild(el);
      S.steps.set(m.id, el);
      while (S.el.steps.children.length > 6) {
        const first = S.el.steps.firstChild;
        for (const [k, v] of S.steps) if (v === first) S.steps.delete(k);
        first.remove();
      }
    }
    el.className = 'sp ' + m.state;
    el.innerHTML = '';
    const i = document.createElement('i');
    i.textContent = ICON[m.state] || '•';
    const s = document.createElement('span');
    s.textContent = m.label;
    el.append(i, s);
    if (m.detail) {
      const d = document.createElement('small');
      d.textContent = ' — ' + m.detail;
      s.appendChild(d);
    }
  }

  function point(m) {
    const b = m.box, pad = 4;
    const { ring, tag, cursor } = S.el;
    Object.assign(ring.style, {
      left: b.x - pad + 'px', top: b.y - pad + 'px', width: b.width + pad * 2 + 'px', height: b.height + pad * 2 + 'px',
    });
    ring.classList.add('on');
    tag.textContent = m.label || '';
    const tagTop = b.y - 30 < 4 ? b.y + b.height + 8 : b.y - 30;
    Object.assign(tag.style, { left: Math.max(4, b.x - pad) + 'px', top: tagTop + 'px' });
    tag.classList.toggle('on', !!m.label);
    Object.assign(cursor.style, { left: b.x + Math.min(b.width * 0.5, 60) + 'px', top: b.y + b.height * 0.55 + 'px' });
    cursor.classList.add('on');
    clearTimeout(S.holdTimer);
    S.holdTimer = setTimeout(clearPoint, m.hold ? 6000 : 2200);
  }
  function clearPoint() {
    S.el.ring.classList.remove('on');
    S.el.tag.classList.remove('on');
    S.el.cursor.classList.remove('on');
  }
  function clickFx() {
    const c = S.el.cursor.getBoundingClientRect();
    const r = document.createElement('div');
    r.className = 'ripple';
    Object.assign(r.style, { left: c.left + 4 + 'px', top: c.top + 3 + 'px' });
    S.el.layer.appendChild(r);
    setTimeout(() => r.remove(), 600);
  }

  window.__va = {
    ui(m) {
      if (!S.root) mount();
      if (HOSTED && !['point', 'clear_point', 'click_fx'].includes(m.kind)) return;  // no panel here
      switch (m.kind) {
        case 'status': return setStatus(m.state, m.text);
        case 'line': return line(m);
        case 'step': return step(m);
        case 'point': return point(m);
        case 'clear_point': return clearPoint();
        case 'click_fx': return clickFx();
        case 'pass_through': return S.el.panel.classList.toggle('through', !!m.on);
        case 'error': return setErr(m.text);
        case 'audio': return S.player && S.player.play(m.id, m.data);
        case 'audio_done': return S.player && S.player.end(m.id);
        case 'audio_clear': return S.player && S.player.clear();
        case 'call_ended': teardown(); setStatus('idle', 'Not connected'); if (m.text) setErr(m.text); return;
      }
    },
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount, { once: true });
  else mount();
})();
