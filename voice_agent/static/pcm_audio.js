// Browser audio for the Gemini voice provider, used by overlay.js (local mode) and index.html
// (hosted mode). The OpenAI provider doesn't need it: WebRTC carries the audio both ways there.
//   capture(stream, onChunk): microphone -> 16 kHz 16-bit mono PCM, 100 ms (3200 bytes) per chunk.
//   player(onEvent): plays the guide's 24 kHz PCM back to back and reports, per turn, when it
//     started, finished or was cleared. The server waits for "finished" before it clicks.
window.__vaPcm = window.__vaPcm || (() => {
  const TAP = `registerProcessor('va-tap', class extends AudioWorkletProcessor {
    process(inputs) { const ch = inputs[0] && inputs[0][0]; if (ch) this.port.postMessage(ch.slice(0)); return true; }
  });`;

  async function capture(stream, onChunk) {
    const ctx = new AudioContext();
    const url = URL.createObjectURL(new Blob([TAP], { type: 'text/javascript' }));
    try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
    const tap = new AudioWorkletNode(ctx, 'va-tap');
    const silent = ctx.createGain();
    silent.gain.value = 0;
    ctx.createMediaStreamSource(stream).connect(tap);
    tap.connect(silent).connect(ctx.destination);  // some browsers only run nodes that lead to an output
    const step = ctx.sampleRate / 16000;
    const out = new Int16Array(1600);
    let n = 0, pos = 0, rest = new Float32Array(0);
    tap.port.onmessage = (e) => {
      const buf = new Float32Array(rest.length + e.data.length);
      buf.set(rest);
      buf.set(e.data, rest.length);
      // Each 16 kHz sample is the average of the input samples it covers: a simple low-pass.
      while (pos + step <= buf.length) {
        const a = Math.floor(pos), b = Math.max(a + 1, Math.floor(pos + step));
        let s = 0;
        for (let k = a; k < b; k++) s += buf[k];
        const v = Math.max(-1, Math.min(1, s / (b - a)));
        out[n++] = v < 0 ? v * 0x8000 : v * 0x7fff;
        if (n === out.length) { onChunk(out.buffer.slice(0)); n = 0; }
        pos += step;
      }
      const keep = Math.floor(pos);
      rest = buf.slice(keep);
      pos -= keep;
    };
    return { close() { tap.port.onmessage = null; ctx.close().catch(() => {}); } };
  }

  // Chrome's echo cancellation only removes sound that arrives over WebRTC. Sending the guide's
  // voice through a peer connection inside this page lets the microphone filter it out, so the
  // guide doesn't hear itself on laptop speakers. Falls back to plain playback if it can't connect.
  async function loopback(ctx) {
    let a, b;
    try {
      const dest = ctx.createMediaStreamDestination();
      a = new RTCPeerConnection();
      b = new RTCPeerConnection();
      a.onicecandidate = (e) => e.candidate && b.addIceCandidate(e.candidate).catch(() => {});
      b.onicecandidate = (e) => e.candidate && a.addIceCandidate(e.candidate).catch(() => {});
      const el = new Audio();
      const track = new Promise((res) => { b.ontrack = (e) => res(e.streams[0]); });
      a.addTrack(dest.stream.getAudioTracks()[0], dest.stream);
      await a.setLocalDescription(await a.createOffer());
      await b.setRemoteDescription(a.localDescription);
      await b.setLocalDescription(await b.createAnswer());
      await a.setRemoteDescription(b.localDescription);
      const connected = new Promise((res, rej) => {
        const check = () => {
          if (b.connectionState === 'connected') res();
          else if (['failed', 'closed'].includes(b.connectionState)) rej(new Error(b.connectionState));
        };
        b.onconnectionstatechange = check;
        check();
      });
      const timeout = new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 3000));
      el.srcObject = await Promise.race([track, timeout]);
      await Promise.race([connected, timeout]);
      await Promise.race([el.play(), timeout]);
      return { input: dest, close() { a.close(); b.close(); el.srcObject = null; } };
    } catch (_) {
      try { a && a.close(); b && b.close(); } catch (_) {}
      return null;
    }
  }

  function player(onEvent) {
    const ctx = new AudioContext();
    let out = ctx.destination, loop = null, next = 0, cur = null, isReady = false, closed = false;
    const live = new Set(), left = new Map(), ended = new Set(), early = [];
    const emit = (type, id) => onEvent({ type: 'output_audio_buffer.' + type, response_id: id });
    // Audio that arrives before the loopback is ready waits, so a turn never switches outputs midway.
    loopback(ctx).then((l) => {
      if (l && closed) l.close();
      else if (l) { loop = l; out = l.input; }
      isReady = true;
      early.splice(0).forEach((f) => f());
    });

    function play(id, b64) {
      if (!isReady) return void early.push(() => play(id, b64));
      if (ctx.state === 'suspended') ctx.resume().catch(() => {});
      const bin = atob(b64), len = bin.length >> 1, f = new Float32Array(len);
      for (let i = 0; i < len; i++) {
        const v = bin.charCodeAt(2 * i) | (bin.charCodeAt(2 * i + 1) << 8);
        f[i] = (v > 0x7fff ? v - 0x10000 : v) / 0x8000;
      }
      const buf = ctx.createBuffer(1, len, 24000);
      buf.copyToChannel(f, 0);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(out);
      const at = Math.max(next, ctx.currentTime + 0.05);
      src.start(at);
      next = at + buf.duration;
      if (cur !== id) { cur = id; emit('started', id); }
      live.add(src);
      left.set(id, (left.get(id) || 0) + 1);
      src.onended = () => { live.delete(src); left.set(id, left.get(id) - 1); check(id); };
    }
    function check(id) {
      if (ended.has(id) && !left.get(id)) { ended.delete(id); left.delete(id); emit('stopped', id); }
    }
    // The server sent all of this turn's audio; "stopped" follows once it has played.
    function end(id) {
      if (!isReady) return void early.push(() => end(id));
      ended.add(id);
      check(id);
    }
    function clear() {
      early.length = 0;
      for (const s of live) { s.onended = null; try { s.stop(); } catch (_) {} }
      for (const id of left.keys()) emit('cleared', id);
      live.clear(); left.clear(); ended.clear();
      next = 0; cur = null;
    }
    function close() { closed = true; clear(); if (loop) loop.close(); ctx.close().catch(() => {}); }
    return { play, end, clear, close };
  }

  const b64 = (buf) => {
    const u = new Uint8Array(buf);
    let s = '';
    for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000));
    return btoa(s);
  };

  return { capture, player, b64 };
})();
