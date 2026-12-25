/** Stub: the Drive screen replaces this. */
import type { Route } from '../core/router';
import { links } from '../core/router';
import { $ } from '../core/dom';
import { mountPipelineBar } from '../ui/pipelineBar';
import { emptyState } from '../ui/states';

export function init() {
  mountPipelineBar($('drive-pipeline'), 'tep');
  $('drive-body').innerHTML = emptyState({
    title: 'Màn Tệp đang được xây dựng',
    description: 'Tải tài liệu lên và xem danh sách tại Chỉ mục & metadata.',
    iconName: 'folder',
    action: { label: 'Mở Chỉ mục & metadata', href: links.index() },
  });
}

export function show(_route: Route) {}

export function hide() {}
