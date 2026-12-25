/** Stub: the file preview screen replaces this. */
import { $ } from '../core/dom';
import { links, type Route } from '../core/router';
import { driveApi } from '../core/types';
import { emptyState, errorState } from '../ui/states';

let showSeq = 0;

export function init() {}

export async function show(route: Route) {
  const seq = ++showSeq;
  const title = $('file-preview-title');
  const body = $('file-preview-body');
  title.textContent = '';
  body.innerHTML = '';
  try {
    const file = await driveApi.file(route.docId!);
    if (seq !== showSeq) return;
    title.textContent = file.filename;
    body.innerHTML = emptyState({
      title: 'Chưa xem trước được tại đây',
      description: 'Mở tài liệu ở Chỉ mục & metadata để đọc nội dung đã lập chỉ mục.',
      action: { label: 'Xem chỉ mục', href: links.doc(file.id, { v: file.version }) },
    });
  } catch (err) {
    if (seq === showSeq) body.innerHTML = errorState('Không thể mở tệp', err);
  }
}

export function hide() {
  showSeq++;
}
