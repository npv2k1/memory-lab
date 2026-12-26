/** The bank picker of Ký ức: switch, create and delete memory banks. */
import { apiFetch, jsonBody } from '../core/api';
import { $ } from '../core/dom';
import { refreshSummary } from '../core/store';
import { driveApi, type Role, type Space } from '../core/types';
import { confirmDialog, promptDialog } from '../ui/dialog';
import { openMenu, type MenuItem } from '../ui/menu';
import { toast } from '../ui/toast';
import { shorten } from './askText';

export const DEFAULT_BANK = 'default';
const BANK_ID = /^[a-z0-9][a-z0-9_-]{0,63}$/; // the server's rule

export type Banks = {
  memory: string[]; // banks that hold memories
  all: string[]; // those plus the spaces of Tệp, which get a memory bank on their first memory
  spaces: Space[];
  role: Role | null;
};

export async function loadBanks(): Promise<Banks> {
  const [banks, spaces, settings] = await Promise.all([
    apiFetch<{ id: string }[]>('/memory/banks'),
    driveApi.spaces().catch(() => [] as Space[]),
    driveApi.settings().catch(() => null), // without it nothing is hidden; the server still refuses
  ]);
  const memory = banks.map((b) => b.id);
  const all = Array.from(new Set([DEFAULT_BANK, ...memory, ...spaces.map((s) => s.bank_id)]));
  return { memory, all, spaces, role: settings?.my_role ?? null };
}

export function canEdit(banks: Banks | null, bankId: string): boolean {
  if (!banks) return false;
  return banks.role !== 'viewer' && banks.spaces.find((s) => s.bank_id === bankId)?.my_access !== 'view';
}

async function createBank(select: (id: string) => void): Promise<void> {
  const id = await promptDialog({
    title: 'Tạo bank mới',
    label: 'Mã bank: chữ thường, số, dấu - hoặc _',
    placeholder: 'giao-hang',
    confirmLabel: 'Tạo bank',
  });
  if (!id) return;
  if (!BANK_ID.test(id)) return toast(`Mã bank không hợp lệ: ${id}`, 'err');
  try {
    await apiFetch('/memory/banks', jsonBody('POST', { id }));
    toast(`Đã tạo bank ${id}`, 'ok');
    select(id);
  } catch (err) {
    toast(`Không thể tạo bank: ${(err as Error).message}`, 'err');
  }
}

async function deleteBank(id: string, select: (id: string) => void): Promise<void> {
  const ok = await confirmDialog({
    title: `Xoá bank ${shorten(id)}?`,
    message: 'Toàn bộ ký ức trong bank này sẽ bị xoá vĩnh viễn. Tệp trong không gian cùng tên không bị ảnh hưởng.',
    confirmLabel: 'Xoá bank',
    destructive: true,
  });
  if (!ok) return;
  try {
    await apiFetch(`/memory/banks/${encodeURIComponent(id)}`, { method: 'DELETE' });
    toast(`Đã xoá bank ${id}`, 'ok');
    refreshSummary();
    select(DEFAULT_BANK);
  } catch (err) {
    toast(`Không thể xoá bank: ${(err as Error).message}`, 'err');
  }
}

export function openBankMenu(banks: Banks, current: string, select: (id: string) => void): void {
  const items: MenuItem[] = banks.all.map((id) => ({
    label: `${id === current ? '✓ ' : ''}${shorten(id)}`,
    onSelect: () => select(id),
  }));
  if (banks.role !== 'viewer') items.push('divider', { label: 'Tạo bank mới…', onSelect: () => createBank(select) });
  // Deleting a bank needs the admin role.
  if (banks.role === 'admin' && current !== DEFAULT_BANK && banks.memory.includes(current)) {
    items.push({ label: 'Xoá bank này…', destructive: true, onSelect: () => deleteBank(current, select) });
  }
  openMenu($('mem-bank'), items);
}
