import { EmbeddingAtlasCanvas, type AtlasPayload, type AtlasPoint } from '../atlas';
import { apiFetch, onIdentityChange } from '../core/api';
import { $, $select, esc } from '../core/dom';
import type { Route } from '../core/router';
import { emptyState, skeleton } from '../ui/states';
import { showError } from './devCommon';

let engine: EmbeddingAtlasCanvas | null = null;
let seq = 0;

/** Loading, empty and error blocks cover the canvas; '' uncovers it. */
function setState(html: string) {
  $('dev-atlas-state').innerHTML = html;
  $('dev-atlas-state').hidden = !html;
}

function showSelected(point: AtlasPoint | null) {
  const box = $('dev-atlas-selected');
  box.hidden = !point;
  if (!point) return;
  box.innerHTML = `<div class="ml-dev__selected-head">
      <strong class="ds-text-body-em">${esc(point.title)}</strong>
      <span class="ds-badge ds-badge--neutral">${esc(point.cluster_label)}</span>
    </div>
    <p class="ds-text-callout" tabindex="0">${esc(point.text)}</p>`;
}

async function loadAtlas() {
  const mine = ++seq;
  const source = $select('dev-atlas-source').value;
  setState(skeleton(3));
  try {
    const payload: AtlasPayload = await apiFetch(`/knowledge/atlas?source=${encodeURIComponent(source)}&limit=500`);
    if (mine !== seq) return;
    setState(
      payload.points.length
        ? ''
        : emptyState({ title: 'Chưa có điểm embedding nào', description: 'Hãy xử lý tài liệu hoặc lưu ký ức để dựng Embedding Atlas.', iconName: 'grid' }),
    );
    showSelected(null);
    engine!.setData(payload);
  } catch (err) {
    if (mine !== seq) return;
    showSelected(null);
    showError($('dev-atlas-state'), 'Không tải được Embedding Atlas', err, loadAtlas);
    $('dev-atlas-state').hidden = false;
  }
}

export function init() {
  engine = new EmbeddingAtlasCanvas($<HTMLCanvasElement>('dev-atlas-canvas'), $('dev-atlas-tooltip'), {
    onSelectPoint: showSelected,
    onBrushChange: () => {},
    onClusterClick: () => {},
  });
  onIdentityChange(() => {
    seq++;
    showSelected(null);
    $('dev-atlas-selected').replaceChildren();
    engine!.clear();
    setState('');
    if (!$('screen-dev-atlas').hidden) loadAtlas();
  });
  $('btn-dev-atlas-reload').addEventListener('click', loadAtlas);
  $('dev-atlas-source').addEventListener('change', loadAtlas);
  document.querySelectorAll<HTMLButtonElement>('[data-atlas-zoom]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const action = btn.dataset.atlasZoom;
      if (action === 'reset') engine!.resetView();
      else engine!.zoomBy(action === 'in' ? 1.2 : 0.83);
    });
  });
}

export function show(_route: Route) {
  loadAtlas();
}

export function hide() {
  seq++;
  $('dev-atlas-tooltip').hidden = true;
}
