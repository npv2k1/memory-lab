import { EmbeddingAtlasCanvas, type AtlasPayload } from '../atlas';
import { apiFetch } from '../core/api';
import { $, $select, esc } from '../core/dom';
import type { Route } from '../core/router';
import { toast } from '../ui/toast';

let engine: EmbeddingAtlasCanvas | null = null;

async function loadDevAtlas() {
  const source = $select('dev-atlas-source').value;
  try {
    const payload: AtlasPayload = await apiFetch(`/knowledge/atlas?source=${encodeURIComponent(source)}&limit=500`);
    engine ??= new EmbeddingAtlasCanvas($<HTMLCanvasElement>('dev-atlas-canvas'), $('dev-atlas-tooltip'), {
      onSelectPoint: (pt) => {
        const box = $('dev-atlas-selected');
        box.hidden = !pt;
        if (pt) {
          box.innerHTML = `<strong>${esc(pt.title)}</strong> <span class="tag-pill">${esc(pt.cluster_label)}</span><p style="margin:8px 0 0;font-size:13.5px;">${esc(pt.text)}</p>`;
        }
      },
      onBrushChange: () => {},
      onClusterClick: () => {},
    });
    engine.setData(payload);
  } catch (err: any) {
    toast(`Lỗi tải Embedding Atlas: ${err.message}`, 'err');
  }
}

export function init() {
  $('btn-dev-atlas-reload').addEventListener('click', loadDevAtlas);
  $('dev-atlas-source').addEventListener('change', loadDevAtlas);
}

export function show(_route: Route) {
  loadDevAtlas();
}

export function hide() {}
