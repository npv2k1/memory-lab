/** Video and audio players, with the "Chép lời" box and, for a video, its key frame and highlights. */
import { ApiError, apiFetch, authHeaders } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
import { refreshSummary } from '../core/store';
import { driveApi, type DriveSettings, type Job, type SpeechOptions, type VideoState } from '../core/types';
import { icon } from '../ui/icons';
import { skeleton } from '../ui/states';
import { download, mediaSource } from './fallback';
import type { Chunk, Host, Viewer } from './types';

const WAVE_LIMIT = 20 * 1024 * 1024; // decoding holds the whole recording in memory
const BARS = 64;
const RATES = [1, 1.25, 1.5, 2, 0.75];
const POLL_MS = 1500;

/** The reason of a failed job, without the name of the exception. */
const reasonOf = (job: Job) => String(job.error ?? '').replace(/^\w+(Error|Exception|Conflict): /, '') || 'lỗi không xác định';

function serviceLabel({ locale, service }: SpeechOptions['options'][number]): string {
  if (service === 'transcribe') return 'Tiếng Việt và ngôn ngữ khác · dịch vụ chép lời';
  let name = locale;
  try {
    name = new Intl.DisplayNames(['vi'], { type: 'language' }).of(locale) ?? locale;
  } catch {
    // An identifier the browser does not know is shown as it is.
  }
  return `${name} (${locale}) · Apple swift-ml`;
}

export function clock(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '--:--';
  const s = Math.floor(seconds);
  const tail = `${String(Math.floor(s / 60) % 60).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
  return s < 3600 ? tail : `${Math.floor(s / 3600)}:${tail}`;
}

async function peaks(url: string): Promise<number[]> {
  const response = await fetch(url, { headers: url.startsWith('blob:') ? {} : authHeaders() });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  // An offline context decodes without needing a click first.
  const audio = await new OfflineAudioContext(1, 1, 22050).decodeAudioData(await response.arrayBuffer());
  const samples = audio.getChannelData(0);
  const size = Math.max(1, Math.floor(samples.length / BARS));
  const found = Array.from({ length: BARS }, (_, i) => {
    let max = 0;
    for (let j = i * size; j < Math.min(samples.length, (i + 1) * size); j++) max = Math.max(max, Math.abs(samples[j]));
    return max;
  });
  const top = Math.max(...found) || 1;
  return found.map((value) => Math.max(0.08, value / top));
}

/** Audio with its own controls around a clickable waveform. */
function wavePlayer(box: HTMLElement, audio: HTMLAudioElement, levels: number[]) {
  let rate = 0;
  box.innerHTML = `
    <div class="fp-wave" role="slider" tabindex="0" aria-label="Vị trí phát" aria-valuemin="0">
      ${levels.map((v) => `<span style="height:${Math.round(v * 100)}%"></span>`).join('')}
    </div>
    <div class="fp-audio__row">
      <button type="button" class="ds-btn ds-btn--primary ds-btn--icon fp-audio__play" aria-label="Phát">${icon('play')}</button>
      <span class="ds-text-body-em fp-audio__time"></span>
      <button type="button" class="ds-btn ds-btn--ghost ds-btn--sm fp-audio__rate">Tốc độ 1×</button>
    </div>`;
  const wave = box.querySelector<HTMLElement>('.fp-wave')!;
  const bars = [...wave.children] as HTMLElement[];
  const play = box.querySelector<HTMLButtonElement>('.fp-audio__play')!;
  const time = box.querySelector<HTMLElement>('.fp-audio__time')!;

  const update = () => {
    const length = Number.isFinite(audio.duration) ? audio.duration : 0;
    const done = length ? audio.currentTime / length : 0;
    bars.forEach((bar, i) => bar.classList.toggle('is-played', i / bars.length < done));
    time.textContent = `${clock(audio.currentTime)} / ${clock(audio.duration)}`;
    wave.setAttribute('aria-valuemax', String(Math.round(length)));
    wave.setAttribute('aria-valuenow', String(Math.round(audio.currentTime)));
    wave.setAttribute('aria-valuetext', time.textContent);
  };
  const playing = () => {
    play.setAttribute('aria-label', audio.paused ? 'Phát' : 'Tạm dừng');
    play.innerHTML = audio.paused ? icon('play') : '<span class="fp-pause" aria-hidden="true"></span>';
  };
  for (const name of ['timeupdate', 'durationchange', 'seeked']) audio.addEventListener(name, update);
  for (const name of ['play', 'pause', 'ended']) audio.addEventListener(name, playing);
  play.addEventListener('click', () => (audio.paused ? void audio.play() : audio.pause()));
  box.querySelector('.fp-audio__rate')!.addEventListener('click', (ev) => {
    rate = (rate + 1) % RATES.length;
    audio.playbackRate = RATES[rate];
    (ev.currentTarget as HTMLElement).textContent = `Tốc độ ${String(RATES[rate]).replace('.', ',')}×`;
  });
  const seek = (to: number) => {
    if (Number.isFinite(audio.duration)) audio.currentTime = Math.min(audio.duration, Math.max(0, to));
  };
  wave.addEventListener('click', (ev) => {
    const rect = wave.getBoundingClientRect();
    seek(((ev.clientX - rect.left) / rect.width) * audio.duration);
  });
  wave.addEventListener('keydown', (ev) => {
    const to = ({ ArrowLeft: audio.currentTime - 5, ArrowRight: audio.currentTime + 5, Home: 0, End: audio.duration } as Record<string, number>)[ev.key];
    if (ev.key === ' ' || ev.key === 'Enter') {
      ev.preventDefault();
      return play.click();
    }
    if (to === undefined) return;
    ev.preventDefault(); // the arrows seek here instead of changing file
    seek(to);
  });
  update();
}

/** Job progress under the player. Returns stop(). */
function transcribeBox(box: HTMLElement, host: Host, settings: Promise<DriveSettings>): () => void {
  let stopped = false;
  let timer = 0;
  let choice: SpeechOptions | null = null; // only when swift-ml adds languages to choose from
  let picked: string | undefined; // undefined: the server decides, as without swift-ml

  const chooser = () =>
    choice
      ? `<label class="fp-transcribe__choice ds-text-callout">Chép lời bằng
          <select class="ds-input" data-locale>${picked === undefined ? '<option value="-" selected disabled>Chọn ngôn ngữ…</option>' : ''}${choice.options
            .map((o) => `<option value="${esc(o.locale)}"${o.locale === picked ? ' selected' : ''}>${esc(serviceLabel(o))}</option>`)
            .join('')}</select></label>`
      : '';

  function paint(text: string, { button = '', disabled = false, progress = -1, link = '', alert = false } = {}) {
    const pick = button && !disabled ? chooser() : '';
    box.innerHTML = `<div class="fp-transcribe__text ds-text-callout ${alert ? 'fp-danger' : 'ds-fg-secondary'}" role="${alert ? 'alert' : 'status'}">${esc(text)}
        ${progress >= 0 ? `<progress max="100" value="${progress}" aria-label="Tiến độ chép lời">${progress}%</progress>` : ''}
        ${link ? `<a href="${esc(link)}">Mở bản chép lời</a>` : ''}</div>
      ${pick}
      ${button ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-start ${disabled || (pick && picked === undefined) ? 'disabled' : ''}>${esc(button)}</button>` : ''}`;
    box.querySelector('[data-start]')?.addEventListener('click', start);
    box.querySelector<HTMLSelectElement>('[data-locale]')?.addEventListener('change', (ev) => {
      picked = (ev.target as HTMLSelectElement).value;
      box.querySelector<HTMLButtonElement>('[data-start]')!.disabled = false;
    });
  }
  const offer = () =>
    paint(
      [
        host.file.search.state === 'searchable' ? 'Chép lời sẽ đưa cả lời nói vào tìm kiếm.' : 'Chưa tìm theo nội dung được. Chép lời sẽ đưa bản ghi này vào tìm kiếm.',
        choice?.note ? `Chưa hỏi được ngôn ngữ của swift-ml: ${choice.note}` : '',
      ].join(' ').trim(),
      { button: 'Chép lời' },
    );

  function follow(job: Job) {
    const progress = Number(job.progress) || 0;
    if (job.status === 'completed') {
      const id = (job.result as { document_id?: string } | null)?.document_id;
      // With a choice of languages the recording can be done again in another one.
      paint('Đã chép lời.', { link: id ? links.preview(id) : '', button: choice && choice.options.length > 1 ? 'Chép lại' : '' });
      refreshSummary();
      return;
    }
    if (job.status === 'failed') return paint(`Chép lời thất bại: ${reasonOf(job)}`, { button: 'Thử lại', alert: true });
    paint(job.status === 'queued' ? 'Đang chờ chép lời…' : `Đang chép lời… ${progress}%`, { progress });
    timer = window.setTimeout(async () => {
      try {
        const next = await apiFetch<Job>(`/jobs/${encodeURIComponent(job.id)}`);
        if (!stopped) follow(next);
      } catch (err) {
        if (stopped) return;
        // A lost connection does not stop the job; asking again returns the same one.
        paint(`Không theo dõi được tiến độ: ${(err as Error).message}`, { button: 'Thử lại', alert: true });
      }
    }, POLL_MS);
  }

  async function start() {
    paint('Đang gửi yêu cầu…', { button: 'Chép lời', disabled: true });
    try {
      const job = await driveApi.transcribe(host.file.id, picked);
      if (!stopped) follow(job);
    } catch (err) {
      if (stopped) return;
      const reason = err instanceof ApiError && err.status === 403 ? 'Bạn không có quyền chép lời tệp này.' : (err as Error).message;
      paint(reason, { button: 'Thử lại', alert: true });
    }
  }

  const unavailable = (text: string) => paint(text, { button: 'Chép lời', disabled: true });

  settings.then(
    async ({ transcription, swift_ml }) => {
      if (stopped) return;
      const off = 'Chưa bật chép lời trên máy chủ: quản trị viên cần đặt TRANSCRIBE_BASE_URL và TRANSCRIBE_MODEL.';
      if (!transcription && !swift_ml) return unavailable(off);
      if (host.file.my_access !== 'edit') return unavailable('Bạn chỉ có quyền xem nên không chép lời được tệp này.');
      if (host.version !== host.file.version) return unavailable('Chỉ chép lời được phiên bản mới nhất.');
      if (swift_ml) {
        const found = await driveApi.transcribeOptions(host.file.id).catch(() => null); // an older server
        if (stopped) return;
        if (found) {
          if (!found.options.length) return unavailable(found.note ? `Không hỏi được ngôn ngữ của swift-ml: ${found.note}` : off);
          choice = found;
          picked = found.default ?? undefined;
        } else if (!transcription) return unavailable(off);
      }
      offer();
    },
    (err) => !stopped && paint(`Không đọc được cài đặt chép lời: ${err.message}`, { alert: true }),
  );

  return () => {
    stopped = true;
    window.clearTimeout(timer);
  };
}

/** The key frame and highlights of a video (UC17), as times that start playback there. */
function videoBox(box: HTMLElement, host: Host, player: HTMLVideoElement) {
  let stopped = false;
  let timer = 0;
  let found: VideoState | null = null;
  let wanted: string | null = null; // the chunk of a search hit, until the key frame time is known
  let shown: string | null = null;
  let following = ''; // the job being waited for

  const seek = (ms: number) => {
    const apply = () => {
      player.currentTime = ms / 1000;
    };
    if (player.readyState > 0) apply();
    else player.addEventListener('loadedmetadata', apply, { once: true });
  };
  const jump = () => {
    if (!wanted || !found?.video) return;
    shown = wanted;
    wanted = null;
    seek(found.video.key_frame_ms);
  };
  const time = (ms: number, label: string) =>
    `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-seek="${ms}">${esc(label)}</button>`;

  function draw() {
    const video = found?.video;
    const job = found?.job;
    const parts: string[] = [];
    if (video) {
      const times = [time(video.key_frame_ms, `Khung hình ${clock(video.key_frame_ms / 1000)}`)].concat(
        video.highlights.map((h) => time(h.start_ms, `Nổi bật ${clock(h.start_ms / 1000)}–${clock((h.start_ms + h.duration_ms) / 1000)}`)),
      );
      parts.push(`<div class="fp-video__times" role="group" aria-label="Mốc thời gian trong video">${times.join('')}</div>`);
      if (video.note) parts.push(`<p class="ds-text-callout fp-danger" role="status">${esc(video.note)}</p>`);
    }
    if (job?.status === 'queued' || job?.status === 'running') {
      parts.push('<p class="ds-text-callout ds-fg-secondary" role="status">Đang đọc khung hình của video…</p>');
    } else {
      if (job?.status === 'failed') parts.push(`<p class="ds-text-callout fp-danger" role="alert">Không đọc được video: ${esc(reasonOf(job))}</p>`);
      const wantsRead = !video || video.note || job?.status === 'failed' || host.file.search.state === 'storage_only';
      if (wantsRead && found?.available && host.file.my_access === 'edit' && host.version === host.file.version) {
        parts.push(`<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-read>${job ? 'Thử đọc lại video' : 'Đọc khung hình để tìm kiếm'}</button>`);
      }
    }
    box.innerHTML = parts.join('');
  }

  async function load() {
    window.clearTimeout(timer);
    // An older server has no such endpoint: show nothing.
    const next = await driveApi.videoInfo(host.file.id, host.version).catch(() => null);
    if (stopped) return;
    found = next?.applicable ? next : null;
    draw();
    jump();
    const job = found?.job;
    if (job?.status === 'queued' || job?.status === 'running') {
      following = job.id;
      timer = window.setTimeout(load, POLL_MS);
    } else if (following && job?.id === following) {
      following = '';
      if (job.status === 'completed') host.changed?.(); // the file became searchable
    }
  }

  box.addEventListener('click', async (ev) => {
    const target = (ev.target as Element).closest<HTMLButtonElement>('button');
    if (!target) return;
    if (target.dataset.seek !== undefined) {
      seek(Number(target.dataset.seek));
      void player.play().catch(() => {});
      return;
    }
    target.disabled = true;
    try {
      following = (await driveApi.analyzeVideo(host.file.id)).id;
    } catch (err) {
      if (!stopped) box.insertAdjacentHTML('beforeend', `<p class="ds-text-callout fp-danger" role="alert">${esc((err as Error).message)}</p>`);
      target.disabled = false;
      return;
    }
    if (!stopped) await load();
  });
  void load();

  return {
    /** A search hit: every chunk of a video comes from its key frame. */
    select(chunk: Chunk | null, asked: boolean) {
      if (!chunk || (!asked && chunk.id === shown)) return;
      wanted = chunk.id;
      jump();
    },
    stop() {
      stopped = true;
      window.clearTimeout(timer);
    },
  };
}

export function mediaViewer(host: Host, kind: 'video' | 'audio', settings: Promise<DriveSettings>): Viewer {
  let dead = false;
  const source = mediaSource(host);
  const player = document.createElement(kind);
  player.controls = true;
  player.preload = 'metadata';
  player.setAttribute('aria-label', host.file.filename);
  if (player instanceof HTMLVideoElement) player.playsInline = true;

  host.stage.innerHTML = `<div class="fp-scroll fp-media fp-media--${kind}">
    <div class="fp-media__player">${skeleton(1)}</div>
    <p class="fp-note fp-media__error" role="alert" hidden></p>
    ${kind === 'video' ? '<div class="fp-video"></div>' : ''}
    <div class="fp-transcribe"></div>
  </div>`;
  const box = host.stage.querySelector<HTMLElement>('.fp-media__player')!;
  const error = host.stage.querySelector<HTMLElement>('.fp-media__error')!;
  const stopTranscribe = transcribeBox(host.stage.querySelector<HTMLElement>('.fp-transcribe')!, host, settings);
  const times = player instanceof HTMLVideoElement ? videoBox(host.stage.querySelector<HTMLElement>('.fp-video')!, host, player) : null;

  const fail = (reason: string) => {
    if (dead) return;
    error.hidden = false;
    error.innerHTML = `${esc(reason)} <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm">Tải xuống</button>`;
    error.querySelector('button')!.addEventListener('click', () => download(host));
  };
  player.addEventListener('error', () => fail('Trình duyệt không phát được tệp này.'));
  player.addEventListener('loadedmetadata', () => {
    if (dead) return;
    const size = player instanceof HTMLVideoElement && player.videoHeight ? `${player.videoWidth} × ${player.videoHeight}` : '';
    host.meta([kind === 'video' ? 'Video' : 'Âm thanh', size, Number.isFinite(player.duration) ? clock(player.duration) : ''].filter(Boolean));
  });

  source.url.then(
    async (url) => {
      if (dead) return;
      player.src = url;
      if (kind === 'audio' && host.file.size_bytes <= WAVE_LIMIT) {
        try {
          const levels = await peaks(url);
          if (!dead) return wavePlayer(box, player as HTMLAudioElement, levels);
        } catch {
          // No waveform for a codec Web Audio cannot decode: the native player may still play it.
        }
      }
      if (!dead) box.replaceChildren(player);
    },
    (err) => {
      box.replaceChildren();
      fail(`Không tải được tệp: ${err.message}`);
    },
  );

  return {
    select: (chunk, asked = false) => times?.select(chunk, asked),
    destroy() {
      dead = true;
      times?.stop();
      stopTranscribe();
      player.pause();
      player.removeAttribute('src');
      player.load(); // stops the download
      source.release();
    },
  };
}
