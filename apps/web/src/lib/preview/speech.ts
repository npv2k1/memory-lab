/** "Nghe" in the side panel: a document spoken piece by piece, without gaps between the pieces (UC18). */
import { apiFetch, apiBase, authHeaders } from '../core/api';

type Info = { available: boolean; pieces: number; language: string | null; voice: { name: string } | null };
type SpeechHost = { fileId: string; version: () => string };

const LEAD_S = 0.05;

export function createSpeech(host: SpeechHost) {
  const base = `/drive/files/${encodeURIComponent(host.fileId)}/speech`;
  const el = document.createElement('div');
  el.className = 'fp-section fp-speech';
  el.hidden = true;
  // Built once: replacing the buttons would drop the keyboard focus.
  el.innerHTML = `<h3 class="ml-section-label">Nghe</h3>
    <div class="fp-speech__actions">
      <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-play>Nghe</button>
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm" data-stop hidden>Dừng</button>
    </div>
    <p class="ds-text-callout ds-fg-secondary" role="status" data-status></p>`;
  const play = el.querySelector<HTMLButtonElement>('[data-play]')!;
  const stop = el.querySelector<HTMLButtonElement>('[data-stop]')!;
  const status = el.querySelector<HTMLElement>('[data-status]')!;
  let info: Info | null = null;
  let audio: AudioContext | null = null; // set while playing or paused
  let timers: number[] = [];
  let dead = false;
  let seq = 0;
  let pending: AbortController | null = null; // the request under way

  const say = (text: string, alert = false) => {
    status.classList.toggle('fp-danger', alert);
    status.textContent = text;
  };

  function halt(message = '') {
    for (const timer of timers) window.clearTimeout(timer);
    timers = [];
    void audio?.close().catch(() => {});
    audio = null;
    if (document.activeElement === stop) play.focus();
    play.textContent = 'Nghe';
    stop.hidden = true;
    say(message || (info?.voice ? `Giọng ${info.voice.name}` : ''));
  }

  async function piece(number: number, context: AudioContext): Promise<AudioBuffer> {
    const response = await fetch(`${apiBase()}${base}/${number}?version=${encodeURIComponent(host.version())}`, { headers: authHeaders() });
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      throw new Error(typeof body?.detail === 'string' ? body.detail : `HTTP ${response.status}`);
    }
    return context.decodeAudioData(await response.arrayBuffer());
  }

  /** Waits in the audio clock, which stands still while paused. */
  const until = (context: AudioContext, at: number) =>
    new Promise<void>((resolve) => {
      const check = () => {
        if (context !== audio) return;
        if (context.currentTime >= at) return resolve();
        timers.push(window.setTimeout(check, 200));
      };
      check();
    });

  /** Each piece is asked for when the one before it starts, and begins where that one ends. */
  async function read(context: AudioContext, pieces: number) {
    let end = 0;
    try {
      for (let number = 0; number < pieces; number++) {
        if (number === 0) say('Đang tạo giọng đọc…');
        const buffer = await piece(number, context);
        if (context !== audio) return;
        const at = Math.max(end, context.currentTime + LEAD_S);
        const source = context.createBufferSource();
        source.buffer = buffer;
        source.connect(context.destination);
        source.start(at);
        end = at + buffer.duration;
        await until(context, at);
        say(`Đang đọc phần ${number + 1}/${pieces}`);
      }
      await until(context, end);
      halt('Đã đọc xong.');
    } catch (err) {
      if (context !== audio) return;
      halt();
      say(`Không đọc được: ${(err as Error).message}`, true);
    }
  }

  play.addEventListener('click', () => {
    if (!info) return;
    if (!audio) {
      audio = new AudioContext(); // made in the click, or the browser keeps it silent
      play.textContent = 'Tạm dừng';
      stop.hidden = false;
      void read(audio, info.pieces);
    } else if (audio.state === 'suspended') {
      void audio.resume();
      play.textContent = 'Tạm dừng';
    } else {
      void audio.suspend();
      play.textContent = 'Tiếp tục';
      say('Đã tạm dừng.');
    }
  });
  stop.addEventListener('click', () => halt());

  async function load() {
    const request = ++seq;
    if (audio) return; // a refresh of the file does not cut off what is being read
    // Without swift-ml, a voice or an index there is nothing to show; neither on an older server.
    pending?.abort();
    pending = new AbortController();
    const url = `${base}?version=${encodeURIComponent(host.version())}`;
    const next = await apiFetch<Info>(url, { signal: pending.signal }).catch(() => null);
    if (dead || request !== seq || audio) return;
    info = next;
    el.hidden = !info?.available;
    if (info?.available) say(`Giọng ${info.voice?.name ?? info.language ?? ''}`);
  }

  return {
    el,
    reload: load,
    destroy() {
      dead = true;
      pending?.abort();
      halt();
    },
  };
}
