/** Drawings of the "Tri thức" screen: topic treemap and ego graph. Colours come from explore.css only. */
import { esc } from './core/dom';

export interface TopicEntity {
  id: string;
  name: string;
  type: string;
  mentions: number;
}

export interface TopicChunk {
  id: string;
  source_type: 'document' | 'memory';
  source_label: string;
  document_id?: string | null;
  version?: string | null;
  heading?: string;
  preview: string;
  text: string;
}

export interface TopicCluster {
  id: string;
  label: string;
  keywords: string[];
  item_count: number;
  share_pct: number;
  primary_source: string;
  sources: { label: string; count: number }[];
  top_entities: TopicEntity[];
  representative_chunks: TopicChunk[];
}

export interface TopicMapPayload {
  total_items: number;
  topic_count: number;
  topics: TopicCluster[];
}

export interface EgoNode {
  id: string;
  name: string;
  type: string;
  hop: number;
  mentions: number;
  degree: number;
  sources: string[];
  evidence_refs: string[];
  evidence_sentence: string;
}

export interface EgoEdge {
  id: string;
  source: string;
  target: string;
  predicate: string;
  predicate_label: string;
  confidence: number;
  weight: number;
  source_type: string;
  evidence_id: string;
  source_label: string;
  evidence_sentence: string;
}

export interface EgoGraphPayload {
  center: EgoNode;
  depth: number;
  nodes: EgoNode[];
  edges: EgoEdge[];
  hidden_cooccurrence_count: number;
  stats: { node_count: number; edge_count: number; explicit_edge_count: number };
}

export const isCooccurrence = (edge: EgoEdge) => edge.predicate === 'co_occurs_with';

// The tone is only a second cue: the type is always written next to it.
export const ENTITY_TYPES: Record<string, { label: string; tone: string }> = {
  person: { label: 'Người', tone: 'orange' },
  organization: { label: 'Tổ chức', tone: 'green' },
  technology: { label: 'Công nghệ', tone: 'blue' },
  concept: { label: 'Khái niệm', tone: 'purple' },
  location: { label: 'Địa điểm', tone: 'brown' },
  date: { label: 'Thời gian', tone: 'pink' },
  other: { label: 'Khác', tone: 'neutral' },
};

export const entityType = (type: string) => ENTITY_TYPES[type] ?? ENTITY_TYPES.other;

export function typeBadge(type: string): string {
  const { label, tone } = entityType(type);
  return `<span class="ds-badge ml-ex-type ml-ex-type--${tone}">${label}</span>`;
}

/** A passage as prose: without Markdown heading, bold, code, list and quote markers. Code files keep their text. */
export function prose(text: string, source = ''): string {
  if (/\.(py|js|ts|tsx|jsx|java|go|rs|c|h|cpp|cs|rb|php|sh|sql|ya?ml|json|toml|css)$/i.test(source)) return text;
  return text
    .replace(/!?\[([^\]\n]*)\]\([^)\n]*\)/g, '$1') // links and images keep their label
    .replace(/^\s*(?:```.*|\|?[\s:|-]*-{3}[\s:|-]*)$/gm, '') // code fences, rules, table separators
    .replace(/(^|\s)#{1,6}(?=\s)/g, '$1') // the server may have joined lines, so not only at line starts
    .replace(/^\s*(?:[-*+]|>)\s+/gm, '')
    .replace(/\*\*(?=\S)([^\n]*?\S)\*\*/g, '$1')
    .replace(/`([^`\n]+)`/g, '$1')
    .trim();
}

// ---------- Topic treemap ----------
const TILE_TONES = ['blue', 'green', 'orange', 'purple', 'teal', 'pink', 'indigo', 'brown'];

function sourceTone(label: string): string {
  let hash = 0;
  for (let i = 0; i < label.length; i++) hash = (hash * 31 + label.charCodeAt(i)) | 0;
  return TILE_TONES[Math.abs(hash) % TILE_TONES.length];
}

type Rect = { x: number; y: number; w: number; h: number; topic: TopicCluster };

/** Squarified treemap (Bruls, Huizing, van Wijk) in percent of the box. */
function squarify(topics: TopicCluster[]): Rect[] {
  const valid = topics.filter((t) => t.item_count > 0).sort((a, b) => b.item_count - a.item_count);
  const total = valid.reduce((sum, t) => sum + t.item_count, 0);
  const items = valid.map((topic) => ({ topic, area: (topic.item_count / total) * 10000 }));

  const worst = (row: { area: number }[], side: number) => {
    const sum = row.reduce((a, b) => a + b.area, 0);
    const max = Math.max(...row.map((r) => r.area));
    const min = Math.min(...row.map((r) => r.area));
    return Math.max((side * side * max) / (sum * sum), (sum * sum) / (side * side * min));
  };

  const rects: Rect[] = [];
  let x = 0;
  let y = 0;
  let w = 100;
  let h = 100;
  let i = 0;
  while (i < items.length) {
    const wide = w >= h;
    const side = (wide ? h : w) || 1;
    const row = [items[i++]];
    while (i < items.length && worst([...row, items[i]], side) <= worst(row, side)) row.push(items[i++]);

    const thickness = row.reduce((a, b) => a + b.area, 0) / side;
    let offset = wide ? y : x;
    for (const item of row) {
      const length = item.area / thickness;
      rects.push(
        wide
          ? { x, y: offset, w: thickness, h: length, topic: item.topic }
          : { x: offset, y, w: length, h: thickness, topic: item.topic },
      );
      offset += length;
    }
    if (wide) {
      x += thickness;
      w = Math.max(0, w - thickness);
    } else {
      y += thickness;
      h = Math.max(0, h - thickness);
    }
  }
  return rects;
}

export function renderTopicTreemap(
  container: HTMLElement,
  data: TopicMapPayload,
  selectedId: string | null,
  onSelect: (topic: TopicCluster) => void,
): void {
  const tiles = squarify(data.topics).map(({ x, y, w, h, topic }) => {
    const compact = w < 24 || h < 26;
    const tiny = w < 16 || h < 18;
    const chips = compact ? '' : topic.top_entities.slice(0, 3).map((e) => `<span class="ml-tm-chip">${esc(e.name)}</span>`).join('');
    return `<button type="button" class="tm-tile ml-tm--${sourceTone(topic.primary_source)}${tiny ? ' ml-tm--tiny' : ''}"
        data-topic-id="${esc(topic.id)}" aria-pressed="${topic.id === selectedId}"
        style="--x:${x.toFixed(3)}%;--y:${y.toFixed(3)}%;--w:${w.toFixed(3)}%;--h:${h.toFixed(3)}%"
        title="${esc(`${topic.label} (${topic.item_count} đoạn · ${topic.primary_source})`)}">
        <span class="ml-tm-top">${topic.item_count} đoạn · ${topic.share_pct}%</span>
        <span class="ml-tm-label">${esc(topic.label)}</span>
        <span class="ml-tm-source">${esc(topic.primary_source)}</span>
        ${chips ? `<span class="ml-tm-chips">${chips}</span>` : ''}
      </button>`;
  });
  container.innerHTML = `<div class="ml-tm">${tiles.join('')}</div>`;
  for (const tile of container.querySelectorAll<HTMLButtonElement>('.tm-tile')) {
    tile.addEventListener('click', () => {
      const topic = data.topics.find((t) => t.id === tile.dataset.topicId)!;
      for (const other of container.querySelectorAll('.tm-tile')) other.setAttribute('aria-pressed', String(other === tile));
      onSelect(topic);
    });
  }
}

// ---------- Ego graph ----------
const SVG_NS = 'http://www.w3.org/2000/svg';
const MIN_HEIGHT = 520;
const MAX_HEIGHT = 900;
const CENTER_RADIUS = 48;

function svg<K extends keyof SVGElementTagNameMap>(tag: K, attrs: Record<string, string | number>, parent?: Element) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, String(value));
  parent?.append(el);
  return el;
}

/** Shorten the text of an attached <text> until it fits. */
function fit(el: SVGTextElement, full: string, max: number): number {
  el.textContent = full;
  let length = full.length;
  while (length > 1 && el.getComputedTextLength() > max) el.textContent = `${full.slice(0, --length).trimEnd()}…`;
  return el.getComputedTextLength();
}

type Box = { node: EgoNode; el: SVGGElement; x: number; y: number; w: number; h: number; explicit: boolean };

/** Push overlapping boxes apart; the first one (the centre) does not move. */
function separate(boxes: Box[], width: number, height: number): void {
  const clamp = (v: number, min: number, max: number) => Math.max(min, Math.min(max, v));
  for (let step = 0; step < 300; step++) {
    let moved = false;
    for (let i = 0; i < boxes.length; i++) {
      for (let j = i + 1; j < boxes.length; j++) {
        const a = boxes[i];
        const b = boxes[j];
        const label = i === 0 && b.explicit ? 34 : 0; // room for the relation's name on its line
        const ox = (a.w + b.w) / 2 + 10 + label - Math.abs(b.x - a.x);
        const oy = (a.h + b.h) / 2 + 8 + label - Math.abs(b.y - a.y);
        if (ox <= 0 || oy <= 0) continue;
        moved = true;
        const axis = ox < oy ? 'x' : 'y';
        const push = (Math.min(ox, oy) + 1) * (b[axis] >= a[axis] ? 1 : -1);
        const share = i === 0 ? 1 : 0.5;
        b[axis] += push * share;
        if (i !== 0) a[axis] -= push * share;
      }
    }
    for (const box of boxes.slice(1)) {
      box.x = clamp(box.x, box.w / 2 + 6, width - box.w / 2 - 6);
      box.y = clamp(box.y, box.h / 2 + 6, height - box.h / 2 - 48); // the legend and zoom bar sit below
    }
    if (!moved) return;
  }
}

/** Start on an ellipse (and an outer one for the second hop), then remove overlaps. */
function layout(boxes: Box[], edges: EgoEdge[], width: number, height: number): void {
  const [center, ...others] = boxes;
  const cx = width / 2;
  const cy = height / 2;
  center.x = cx;
  center.y = cy;

  const near = others.filter((b) => b.node.hop === 1);
  const far = others.filter((b) => b.node.hop > 1);
  const rx = Math.max(60, Math.min(width / 2 - 70, 230));
  const ry = Math.max(90, Math.min(height / 2 - 60, far.length ? 140 : 180));
  const angles = new Map<string, number>();
  near.forEach((box, i) => {
    let angle = -Math.PI / 2 + (2 * Math.PI * i) / near.length;
    // A phone has no room beside the centre for a relation's name: tilt those lines.
    if (width < 520 && Math.abs(Math.sin(angle)) < 0.35) angle += 0.6;
    const ring = near.length > 9 && i % 2 ? 0.66 : 1;
    angles.set(box.node.id, angle);
    box.x = cx + Math.cos(angle) * rx * ring;
    box.y = cy + Math.sin(angle) * ry * ring;
  });

  const children = new Map<string, number>();
  far.forEach((box, i) => {
    const id = box.node.id;
    const edge = edges.find((e) => (e.source === id && angles.has(e.target)) || (e.target === id && angles.has(e.source)));
    const parent = edge ? (edge.source === id ? edge.target : edge.source) : '';
    const seen = children.get(parent) ?? 0;
    children.set(parent, seen + 1);
    const angle = (angles.get(parent) ?? (2 * Math.PI * i) / far.length) + (seen % 2 ? -1 : 1) * Math.ceil(seen / 2) * 0.35;
    box.x = cx + Math.cos(angle) * (width / 2 - 60);
    box.y = cy + Math.sin(angle) * (height / 2 - 40);
  });
  separate(boxes, width, height);
}

/** Distance from a node's middle to its outline in direction (ux, uy). */
function reach(box: Box, ux: number, uy: number): number {
  if (box.node.hop === 0) return CENTER_RADIUS + 6;
  return Math.min(box.w / 2 / Math.abs(ux || 1e-6), box.h / 2 / Math.abs(uy || 1e-6)) + 2;
}

/** One centred entity, its neighbours as buttons, relations drawn between them. */
export class EgoGraphRenderer {
  private data: EgoGraphPayload | null = null;
  private viewport: SVGGElement | null = null;
  private width = 0;
  private height = 0;
  private zoom = 1;
  private panX = 0;
  private panY = 0;
  private pointers = new Map<number, { x: number; y: number }>();
  private pressed = { x: 0, y: 0 };
  private dragged = false;
  private refocus = false;
  private tips = new Map<Element, string>();

  constructor(
    private stage: HTMLElement,
    private tooltip: HTMLElement,
    private onFocusEntity: (id: string) => void,
    private onShowCenter: () => void,
  ) {
    this.bind();
    // A hidden stage reports width 0; a window resize or rotation needs a new layout.
    new ResizeObserver(() => {
      const { clientWidth } = this.stage;
      if (this.data && clientWidth && Math.abs(clientWidth - this.width) > 20) this.render(this.data);
    }).observe(stage);
  }

  /** Forget the graph; the stage is free for a message. */
  clear(): void {
    this.data = null;
    this.viewport = null;
    this.tips.clear();
    this.tooltip.hidden = true;
    this.stage.style.height = '';
    this.stage.style.touchAction = '';
  }

  zoomBy(factor: number): void {
    this.zoom = Math.max(0.55, Math.min(2.2, this.zoom * factor));
    this.apply();
  }

  resetView(): void {
    this.zoom = 1;
    this.panX = 0;
    this.panY = 0;
    this.apply();
  }

  private apply(): void {
    if (!this.viewport) return;
    const x = this.panX + (this.width / 2) * (1 - this.zoom);
    const y = this.panY + (this.height / 2) * (1 - this.zoom);
    this.viewport.setAttribute('transform', `translate(${x.toFixed(1)} ${y.toFixed(1)}) scale(${this.zoom.toFixed(3)})`);
    // Zoomed in, one finger moves the graph; otherwise it scrolls the page.
    this.stage.style.touchAction = this.zoom > 1.05 ? 'none' : 'pan-y';
  }

  render(data: EgoGraphPayload): void {
    this.clear();
    this.data = data;
    this.width = this.stage.clientWidth || 640;

    const root = svg('svg', {
      class: 'ego-svg',
      role: 'group',
      tabindex: 0,
      'aria-label': `Đồ thị liên kết quanh ${data.center.name}. Phím mũi tên để di chuyển, cộng trừ để thu phóng, 0 để đặt lại.`,
    });
    this.stage.replaceChildren(root); // attached first, so that labels can be measured
    const marker = svg('marker', { id: 'ml-eg-arrow', viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto' }, svg('defs', {}, root));
    svg('path', { d: 'M0 1.5 9 5 0 8.5z', class: 'ml-eg-arrow' }, marker);
    this.viewport = svg('g', {}, root);
    const edgeLayer = svg('g', {}, this.viewport);
    const nodeLayer = svg('g', {}, this.viewport);

    const explicit = new Set(data.edges.filter((e) => !isCooccurrence(e)).flatMap((e) => [e.source, e.target]));
    // The centre first, then the neighbours with a stated relation, so that they take the top places.
    const ordered = [...data.nodes].sort((a, b) => a.hop - b.hop || Number(explicit.has(b.id)) - Number(explicit.has(a.id)));
    const boxes = ordered.map((node) => this.drawNode(nodeLayer, node, explicit.has(node.id)));

    const area = boxes.reduce((sum, b) => sum + (b.w + 16) * (b.h + 16), 0);
    this.height = Math.round(Math.max(MIN_HEIGHT, Math.min(MAX_HEIGHT, (area * 2.6) / this.width)));
    this.stage.style.height = `${this.height}px`;
    root.setAttribute('viewBox', `0 0 ${this.width} ${this.height}`);

    layout(boxes, data.edges, this.width, this.height);
    for (const box of boxes) box.el.setAttribute('transform', `translate(${box.x.toFixed(1)} ${box.y.toFixed(1)})`);
    this.drawEdges(edgeLayer, boxes, data.edges);
    this.resetView();

    if (this.refocus) boxes[0].el.focus();
    this.refocus = false;
  }

  private drawNode(layer: SVGGElement, node: EgoNode, explicit: boolean): Box {
    const isCenter = node.hop === 0;
    const type = entityType(node.type).label;
    const g = svg(
      'g',
      {
        class: `ego-node-group ${isCenter ? 'ml-eg-center' : 'ml-eg-peer'}${explicit ? ' is-explicit' : ''}${node.hop > 1 ? ' is-far' : ''}`,
        'data-entity-id': node.id,
        tabindex: 0,
        role: 'button',
        'aria-label': `${node.name}, ${type}, ${node.mentions} lần nhắc${isCenter ? ', đang xem' : '. Xem liên kết quanh thực thể này'}`,
      },
      layer,
    );
    this.tips.set(
      g,
      `<strong>${esc(node.name)}</strong><span class="ml-ex-tip-meta">${type} · ${node.mentions} lần nhắc</span>` +
        (node.evidence_sentence ? `<span>“${esc(prose(node.evidence_sentence))}”</span>` : ''),
    );
    const box = { node, el: g, x: 0, y: 0, w: 0, h: 0, explicit };

    if (isCenter) {
      svg('circle', { r: CENTER_RADIUS + 8, class: 'ml-eg-halo' }, g);
      svg('circle', { r: CENTER_RADIUS, class: 'ml-eg-core' }, g);
      // The name on up to two lines, the count under it.
      const words = node.name.split(/\s+/);
      const first = svg('text', { class: 'ml-eg-name' }, g);
      let used = 1;
      while (used < words.length) {
        first.textContent = words.slice(0, used + 1).join(' ');
        if (first.getComputedTextLength() > CENTER_RADIUS * 1.7) break;
        used++;
      }
      fit(first, words.slice(0, used).join(' '), CENTER_RADIUS * 1.75);
      const rest = words.slice(used).join(' ');
      if (rest) fit(svg('text', { class: 'ml-eg-name', y: 8 }, g), rest, CENTER_RADIUS * 1.65);
      first.setAttribute('y', rest ? '-8' : '-1');
      svg('text', { class: 'ml-eg-count', y: rest ? 26 : 17 }, g).textContent = `${node.mentions} lần nhắc`;
      box.w = box.h = (CENTER_RADIUS + 8) * 2;
      return box;
    }

    const hit = svg('rect', { class: 'ml-eg-hit' }, g);
    const pill = svg('rect', { class: 'ml-eg-pill' }, g);
    const text = svg('text', { class: 'ml-eg-label' }, g);
    const count = explicit ? ` · ${node.mentions}` : '';
    const max = Math.min(180, this.width * 0.36);
    let textWidth = fit(text, node.name, max);
    if (count) {
      text.textContent += count;
      textWidth = text.getComputedTextLength();
    }
    box.w = textWidth + 26;
    box.h = 32;
    for (const [rect, height] of [[hit, 44], [pill, box.h]] as const) {
      for (const [name, value] of Object.entries({ x: -box.w / 2, y: -height / 2, width: box.w, height, rx: height / 2 })) {
        rect.setAttribute(name, String(value));
      }
    }
    return box;
  }

  private drawEdges(layer: SVGGElement, boxes: Box[], edges: EgoEdge[]): void {
    const byId = new Map(boxes.map((b) => [b.node.id, b]));
    // Several relations between the same two entities share one line.
    const pairs = new Map<string, EgoEdge[]>();
    for (const edge of edges) {
      const key = [edge.source, edge.target].sort().join('\n');
      pairs.set(key, [...(pairs.get(key) ?? []), edge]);
    }
    const lines = svg('g', {}, layer);
    const labels = svg('g', {}, layer);
    for (const pair of pairs.values()) {
      const stated = pair.filter((e) => !isCooccurrence(e));
      const main = stated[0] ?? pair[0];
      const from = byId.get(main.source);
      const to = byId.get(main.target);
      if (!from || !to) continue;
      const length = Math.hypot(to.x - from.x, to.y - from.y) || 1;
      const ux = (to.x - from.x) / length;
      const uy = (to.y - from.y) / length;
      const start = reach(from, ux, uy);
      const end = reach(to, ux, uy);
      const points = { x1: from.x + ux * start, y1: from.y + uy * start, x2: to.x - ux * end, y2: to.y - uy * end };
      const line = svg('line', { ...points, class: stated.length ? 'ml-eg-edge' : 'ml-eg-edge is-cooccur' }, lines);
      if (stated.length) line.setAttribute('marker-end', 'url(#ml-eg-arrow)');

      const tip = pair
        .map(
          (e) =>
            `<strong>${esc(byId.get(e.source)?.node.name ?? e.source)} ${esc(e.predicate_label)} ${esc(byId.get(e.target)?.node.name ?? e.target)}</strong>` +
            `<span class="ml-ex-tip-meta">${e.weight} lần · ${esc(e.source_label)}</span>`,
        )
        .join('');
      this.tips.set(line, tip);
      if (!stated.length) continue;

      const group = svg('g', { class: 'ml-eg-tag' }, labels);
      const rect = svg('rect', {}, group);
      const text = svg('text', { x: (points.x1 + points.x2) / 2, y: (points.y1 + points.y2) / 2 }, group);
      const weight = stated.reduce((sum, e) => sum + e.weight, 0);
      const names = [...new Set(stated.map((e) => e.predicate_label))].join(' · ');
      const width = fit(text, weight > 1 ? `${names} ×${weight}` : names, 150) + 14;
      for (const [name, value] of Object.entries({ x: (points.x1 + points.x2) / 2 - width / 2, y: (points.y1 + points.y2) / 2 - 10, width, height: 20, rx: 10 })) {
        rect.setAttribute(name, String(value));
      }
      this.tips.set(group, tip);
    }
  }

  private activate(id: string): void {
    this.tooltip.hidden = true;
    if (id === this.data?.center.id) this.onShowCenter();
    else this.onFocusEntity(id);
  }

  private showTip(event: PointerEvent): void {
    let el = event.target as Element | null;
    while (el && el !== this.stage && !this.tips.has(el)) el = el.parentElement;
    const tip = el && this.tips.get(el);
    this.tooltip.hidden = !tip;
    if (!tip) return;
    this.tooltip.innerHTML = tip; // built from escaped values
    const rect = this.stage.getBoundingClientRect();
    const x = Math.min(rect.width - this.tooltip.offsetWidth - 8, event.clientX - rect.left + 14);
    const y = Math.min(rect.height - this.tooltip.offsetHeight - 8, event.clientY - rect.top + 14);
    this.tooltip.style.left = `${Math.max(8, x)}px`;
    this.tooltip.style.top = `${Math.max(8, y)}px`;
  }

  /** All listeners sit on the stage, so redrawing never adds one. */
  private bind(): void {
    const stage = this.stage;
    const distance = () => {
      const [a, b] = [...this.pointers.values()];
      return Math.hypot(a.x - b.x, a.y - b.y);
    };
    stage.addEventListener('pointerdown', (ev) => {
      if (!this.data || ev.button !== 0) return;
      if (!this.pointers.size) {
        this.dragged = false;
        this.pressed = { x: ev.clientX, y: ev.clientY };
      }
      this.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    });
    stage.addEventListener('pointermove', (ev) => {
      const last = this.pointers.get(ev.pointerId);
      if (!last) {
        if (ev.pointerType === 'mouse') this.showTip(ev);
        return;
      }
      if (!this.dragged && this.pointers.size < 2 && Math.hypot(ev.clientX - this.pressed.x, ev.clientY - this.pressed.y) < 5) return;
      if (!this.dragged) stage.setPointerCapture(ev.pointerId);
      this.dragged = true;
      this.tooltip.hidden = true;
      const before = this.pointers.size === 2 ? distance() : 0;
      this.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
      if (before) return this.zoomBy(distance() / before);
      this.panX += ev.clientX - last.x;
      this.panY += ev.clientY - last.y;
      this.apply();
    });
    const release = (ev: PointerEvent) => this.pointers.delete(ev.pointerId);
    stage.addEventListener('pointerup', release);
    stage.addEventListener('pointercancel', release);
    stage.addEventListener('pointerleave', (ev) => {
      release(ev);
      this.tooltip.hidden = true;
    });
    stage.addEventListener('click', (ev) => {
      const node = (ev.target as Element).closest<SVGGElement>('[data-entity-id]');
      if (node && !this.dragged) this.activate(node.dataset.entityId!);
    });
    stage.addEventListener('keydown', (ev) => {
      if (!this.data || ev.metaKey || ev.ctrlKey || ev.altKey) return;
      const node = (ev.target as Element).closest<SVGGElement>('[data-entity-id]');
      const pans: Record<string, [number, number]> = { ArrowLeft: [40, 0], ArrowRight: [-40, 0], ArrowUp: [0, 40], ArrowDown: [0, -40] };
      if (node && (ev.key === 'Enter' || ev.key === ' ')) {
        this.refocus = true;
        this.activate(node.dataset.entityId!);
      } else if (pans[ev.key]) {
        this.panX += pans[ev.key][0];
        this.panY += pans[ev.key][1];
        this.apply();
      } else if (ev.key === '+' || ev.key === '=') this.zoomBy(1.18);
      else if (ev.key === '-') this.zoomBy(0.84);
      else if (ev.key === '0') this.resetView();
      else return;
      ev.preventDefault();
    });
    stage.addEventListener(
      'wheel',
      (ev) => {
        if (!this.data) return;
        ev.preventDefault();
        this.zoomBy(ev.deltaY < 0 ? 1.08 : 0.92);
      },
      { passive: false },
    );
  }
}
