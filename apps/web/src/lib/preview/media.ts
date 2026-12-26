/** Video and audio players, with the "Chép lời" box. */
import { ApiError, apiFetch, authHeaders } from '../core/api';
import { esc } from '../core/dom';
import { links } from '../core/router';
import { refreshSummary } from '../core/store';
import { driveApi, type DriveSettings, type Job } from '../core/types';
import { icon } from '../ui/icons';
import { skeleton } from '../ui/states';
import { download, mediaSource } from './fallback';
import type { Host, Viewer } from './types';

const WAVE_LIMIT = 20 * 1024 * 1024; // decoding holds the whole recording in memory
const BARS = 64;
const RATES = [1, 1.25, 1.5, 2, 0.75];
const POLL_MS = 1500;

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

  function paint(text: string, { button = '', disabled = false, progress = -1, link = '', alert = false } = {}) {
    box.innerHTML = `<div class="fp-transcribe__text ds-text-callout ${alert ? 'fp-danger' : 'ds-fg-secondary'}" role="${alert ? 'alert' : 'status'}">${esc(text)}
        ${progress >= 0 ? `<progress max="100" value="${progress}" aria-label="Tiến độ chép lời">${progress}%</progress>` : ''}
        ${link ? `<a href="${esc(link)}">Mở bản chép lời</a>` : ''}</div>
      ${button ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" ${disabled ? 'disabled' : ''}>${esc(button)}</button>` : ''}`;
    box.querySelector('button')?.addEventListener('click', start);
  }
  const offer = () => paint('Chưa tìm theo nội dung được. Chép lời sẽ đưa bản ghi này vào tìm kiếm.', { button: 'Chép lời' });

  function follow(job: Job) {
    const progress = Number(job.progress) || 0;
    if (job.status === 'completed') {
      const id = (job.result as { document_id?: string } | null)?.document_id;
      paint('Đã chép lời.', { link: id ? links.preview(id) : '' });
      refreshSummary();
      return;
    }
    if (job.status === 'failed') return paint(`Chép lời thất bại: ${job.error || 'lỗi không xác định'}`, { button: 'Thử lại', alert: true });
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
      const job = await driveApi.transcribe(host.file.id);
      if (!stopped) follow(job);
    } catch (err) {
      if (stopped) return;
      const reason = err instanceof ApiError && err.status === 403 ? 'Bạn không có quyền chép lời tệp này.' : (err as Error).message;
      paint(reason, { button: 'Thử lại', alert: true });
    }
  }

  settings.then(
    ({ transcription }) => {
      if (stopped) return;
      if (!transcription) {
        paint('Chưa bật chép lời trên máy chủ: quản trị viên cần đặt TRANSCRIBE_BASE_URL và TRANSCRIBE_MODEL.', { button: 'Chép lời', disabled: true });
      } else if (host.file.my_access !== 'edit') {
        paint('Bạn chỉ có quyền xem nên không chép lời được tệp này.', { button: 'Chép lời', disabled: true });
      } else if (host.version !== host.file.version) {
        paint('Chỉ chép lời được phiên bản mới nhất.', { button: 'Chép lời', disabled: true });
      } else offer();
    },
    (err) => !stopped && paint(`Không đọc được cài đặt chép lời: ${err.message}`, { alert: true }),
  );

  return () => {
    stopped = true;
    window.clearTimeout(timer);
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
    <div class="fp-transcribe"></div>
  </div>`;
  const box = host.stage.querySelector<HTMLElement>('.fp-media__player')!;
  const error = host.stage.querySelector<HTMLElement>('.fp-media__error')!;
  const stopTranscribe = transcribeBox(host.stage.querySelector<HTMLElement>('.fp-transcribe')!, host, settings);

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
    destroy() {
      dead = true;
      stopTranscribe();
      player.pause();
      player.removeAttribute('src');
      player.load(); // stops the download
      source.release();
    },
  };
}
