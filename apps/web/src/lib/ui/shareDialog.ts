/** "Chia sẻ" dialog of a file, folder or space (docs/drive.md, Sharing). Used by the Drive and preview screens. */
import { esc } from '../core/dom';
import { formatNumber } from '../core/format';
import { links } from '../core/router';
import { driveApi, type Access, type AccessPolicy, type DriveSettings, type Person, type Sharing, type TargetType } from '../core/types';
import { avatar, initials, neutralAvatar } from '../screens/driveView';
import { copyLink } from '../screens/driveActions';
import { dialogButton, openDialog } from './dialog';
import { icon } from './icons';
import { createSwitch } from './switch';
import { errorState, skeleton } from './states';
import { toast } from './toast';

/** What the access answer does not tell: where the item is, and its "use as source" switch. */
type About = {
  bankId: string;
  spaceName: string;
  indexEnabled: boolean | null; // null: files have no switch of their own
  settings: DriveSettings;
  members: Person[];
};

async function loadAbout(type: TargetType, id: string): Promise<About> {
  const [settings, members, spaces] = await Promise.all([driveApi.settings(), driveApi.members(), driveApi.spaces()]);
  let bankId = id;
  let indexEnabled: boolean | null = null;
  if (type === 'files') bankId = (await driveApi.file(id)).bank_id;
  else if (type === 'folders') {
    const folder = (await driveApi.folders()).find((one) => one.id === id);
    if (!folder) throw new Error('Không tìm thấy thư mục');
    bankId = folder.bank_id;
    indexEnabled = folder.index_enabled;
  }
  const space = spaces.find((one) => one.bank_id === bankId);
  if (type === 'spaces') indexEnabled = space?.index_enabled ?? true;
  return { bankId, spaceName: space?.name ?? bankId, indexEnabled, settings, members };
}

const PLACES: Record<TargetType, string> = { files: 'Tệp', folders: 'Thư mục', spaces: 'Không gian' };
const LABELS = { edit: 'Có thể sửa', view: 'Chỉ xem', none: 'Không có quyền', remove: 'Gỡ quyền' };

function select(name: string, value: string, options: (keyof typeof LABELS)[], label: string, disabled: boolean): string {
  return `<span class="ds-select-wrap ml-share__select">
    <select class="ds-select" data-access="${esc(name)}" aria-label="${esc(label)}"${disabled ? ' disabled' : ''}>
      ${options.map((o) => `<option value="${o}"${o === value ? ' selected' : ''}>${LABELS[o]}</option>`).join('')}
    </select>
    ${icon('chevronDown', { size: 14, className: 'ds-select-wrap__chevron' })}
  </span>`;
}

function who(mark: string, name: string, detail: string, control: string): string {
  return `<li class="ml-row">${mark}
    <span class="ml-share__text"><span class="ds-text-body-em ds-truncate" title="${esc(name)}">${esc(name)}</span>${detail ? `<span class="ds-text-callout ds-fg-secondary">${esc(detail)}</span>` : ''}</span>
    ${control}
  </li>`;
}

/** Whether the item's own policy applies or an inherited one, and the button to change that. */
function sourceNotice(sharing: Sharing): string {
  const own = sharing.access !== null;
  const from = sharing.inherited_from;
  const space = sharing.target.type === 'spaces';
  let message: string;
  if (own) message = space ? 'Đã đặt quyền cho không gian này.' : 'Đang đặt quyền riêng.';
  else if (from) message = `Đang thừa hưởng quyền của ${from.type === 'folders' ? 'thư mục' : 'không gian'} “${from.name}”.`;
  else if (sharing.effective.everyone === 'edit') message = 'Chưa đặt quyền riêng: mọi người trong nhóm đều sửa được.';
  else message = 'Đang thừa hưởng quyền của nơi chứa.';
  const action = own ? (space ? 'Về mặc định' : 'Về thừa hưởng') : 'Đặt riêng';
  return `<div class="ml-share__source"><span class="ds-text-callout ds-fg-secondary">${esc(message)}</span>
    ${sharing.can_edit ? `<button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-own="${own ? 'reset' : 'set'}">${action}</button>` : ''}</div>`;
}

function bodyHtml(sharing: Sharing, about: About): string {
  const { type } = sharing.target;
  const locked = !sharing.can_edit || sharing.access === null;
  const alone = sharing.people.filter((p) => p.principal !== sharing.owner?.principal);
  const taken = new Set([sharing.owner?.principal, ...alone.map((p) => p.principal)]);
  const invite = sharing.can_edit
    ? `<form class="ml-share__invite">
        <label for="share-who" class="ds-sr-only">Thêm người</label>
        <input id="share-who" class="ds-input" list="share-members" autocomplete="off" placeholder="Thêm thành viên trong nhóm theo tên hoặc email" />
        <datalist id="share-members">${about.members.filter((m) => !taken.has(m.principal)).map((m) => `<option value="${esc(m.name)}"></option>`).join('')}</datalist>
        <button type="submit" class="ds-btn ds-btn--primary">Mời</button>
      </form>`
    : '<p class="ds-text-callout ds-fg-secondary">Bạn chỉ có quyền xem nên không đổi được chia sẻ.</p>';

  const rows = [];
  if (sharing.owner) {
    const made = type === 'folders' ? 'Tạo thư mục' : 'Tải tệp lên';
    rows.push(who(avatar(sharing.owner), sharing.owner.name, made, '<span class="ds-text-callout ds-fg-secondary">Chủ sở hữu</span>'));
  }
  for (const person of alone) {
    const control = select(person.principal, person.access, ['edit', 'view', 'remove'], `Quyền của ${person.name}`, locked);
    rows.push(who(avatar(person), person.name, '', control));
  }
  const everyone = select('', sharing.effective.everyone, ['view', 'edit', 'none'], 'Quyền của cả không gian', locked);
  rows.push(who(neutralAvatar(initials(about.spaceName)), `Cả không gian ${about.spaceName}`, `${formatNumber(sharing.member_count)} thành viên`, everyone));

  const source =
    about.indexEnabled === null
      ? ''
      : `<li class="ml-row">
          <span class="ml-share__text">
            <span class="ds-text-body">Dùng làm nguồn cho tìm kiếm và trả lời</span>
            <span class="ds-text-callout ds-fg-secondary">Tệp trong ${type === 'folders' ? 'thư mục' : 'không gian'} được lập chỉ mục vào bank ${esc(about.bankId)}. Chỉ người có quyền xem mới thấy đoạn trích.</span>
          </span>
          <span data-source-switch></span>
        </li>`;
  const reach =
    sharing.effective.everyone === 'none'
      ? 'Chỉ người có quyền ở trên mới mở được bằng liên kết này'
      : `Ai trong không gian ${about.spaceName} có liên kết đều mở được`;
  // The address of a space is the address of the Drive: there is nothing to link to.
  const link =
    type === 'spaces'
      ? ''
      : `<li class="ml-row">
          <span class="ml-share__text"><span class="ds-text-body">Liên kết nội bộ</span><span class="ds-text-callout ds-fg-secondary">${esc(reach)}</span></span>
          <button type="button" class="ds-btn ds-btn--secondary ds-btn--sm" data-copy>Sao chép liên kết</button>
        </li>`;
  const offline = about.settings.auth_enabled
    ? ''
    : '<div class="ds-alert ds-alert--info" role="note"><div class="ds-alert__body"><p class="ds-alert__desc">Máy chủ chưa bật đăng nhập: quyền được lưu nhưng chỉ có tác dụng khi bật đăng nhập.</p></div></div>';

  return `${offline}${invite}
    <div class="ml-share__section">
      <h3 class="ml-section-label">Người có quyền</h3>
      ${sourceNotice(sharing)}
      <ul class="ml-group ml-share__list">${rows.join('')}</ul>
    </div>
    ${source || link ? `<ul class="ml-group ml-share__list">${source}${link}</ul>` : ''}`;
}

/** Resolves when the dialog is closed: true when the sharing or the source switch changed, so reload what you show. */
export async function openShareDialog(type: TargetType, id: string): Promise<boolean> {
  const content = document.createElement('div');
  content.className = 'ml-share';
  const done = dialogButton('Xong', { variant: 'primary', onClick: () => dialog.close() });
  const dialog = openDialog({ id: 'share-dialog', title: 'Chia sẻ', body: content, footer: [done] });
  let changed = false;
  let busy = false;
  let sharing: Sharing;
  let about: About;

  function render() {
    const { target } = sharing;
    dialog.el.querySelector('.ds-dialog__title')!.textContent = `Chia sẻ “${target.name}”`;
    const subtitle = dialog.el.querySelector<HTMLElement>('.ds-dialog__subtitle')!;
    const parts = [PLACES[target.type]];
    if (target.type !== 'files') parts.push(`${formatNumber(target.file_count)} tệp`);
    if (target.type !== 'spaces') parts.push(`không gian ${about.spaceName}`);
    subtitle.textContent = parts.join(' · ');
    subtitle.hidden = false;
    content.innerHTML = bodyHtml(sharing, about);

    const slot = content.querySelector('[data-source-switch]');
    if (slot) {
      const toggle = createSwitch({ label: 'Dùng làm nguồn cho tìm kiếm và trả lời', checked: about.indexEnabled!, onChange: setSource });
      (toggle.el as HTMLButtonElement).disabled = !sharing.can_edit;
      slot.replaceWith(toggle.el);
    }
  }

  async function load() {
    content.innerHTML = skeleton(3);
    try {
      [sharing, about] = await Promise.all([driveApi.sharing(type, id), loadAbout(type, id)]);
    } catch (err) {
      content.innerHTML = errorState('Không tải được thông tin chia sẻ', err, { retry: true });
      content.querySelector('[data-retry]')!.addEventListener('click', load);
      return;
    }
    render();
  }

  /** One change at a time; the dialog shows the answer of the server, also after a refusal. */
  async function save(run: () => Promise<void>) {
    if (busy) return;
    busy = true;
    content.inert = true;
    const focused = (document.activeElement as HTMLElement | null)?.dataset;
    const again = focused?.access !== undefined ? `[data-access="${CSS.escape(focused.access)}"]` : focused?.own ? '[data-own]' : '';
    try {
      await run();
      changed = true;
    } catch (err) {
      toast(`Không đổi được chia sẻ: ${(err as Error).message}`, 'err');
    }
    busy = false;
    content.inert = false;
    if (!dialog.el.isConnected) return;
    render();
    if (again) content.querySelector<HTMLElement>(again)?.focus();
  }

  const put = (policy: AccessPolicy | null) =>
    save(async () => {
      sharing = await driveApi.setSharing(type, id, policy);
    });

  /** The policy in force, as one that can be changed. */
  const current = (): AccessPolicy => ({ everyone: sharing.effective.everyone, people: { ...sharing.effective.people } });

  /** Start an own policy from the inherited one, keeping the caller able to edit. */
  function ownPolicy(): AccessPolicy {
    const policy = current();
    const me = about.settings.me.principal;
    const owner = sharing.owner?.principal;
    if (me !== owner && (policy.people[me] ?? policy.everyone) !== 'edit') policy.people[me] = 'edit';
    return policy;
  }

  function setSource(on: boolean) {
    save(async () => {
      if (type === 'folders') about.indexEnabled = (await driveApi.updateFolder(id, { index_enabled: on })).index_enabled;
      else about.indexEnabled = (await driveApi.updateSpace(id, { index_enabled: on })).index_enabled;
    });
  }

  function invite(input: HTMLInputElement) {
    const typed = input.value.trim().toLowerCase();
    if (!typed) return input.focus();
    const found = about.members.find((m) => m.name.toLowerCase() === typed || m.principal.toLowerCase() === typed);
    if (!found) return toast(`Không có thành viên “${input.value.trim()}” trong nhóm`, 'err');
    const policy = sharing.access === null ? ownPolicy() : current();
    policy.people[found.principal] ??= policy.everyone === 'edit' ? 'edit' : 'view';
    put(policy);
  }

  content.addEventListener('submit', (ev) => {
    ev.preventDefault();
    invite(content.querySelector<HTMLInputElement>('#share-who')!);
  });
  content.addEventListener('change', (ev) => {
    const field = ev.target as HTMLSelectElement;
    const principal = field.dataset.access;
    if (principal === undefined) return;
    const policy = current();
    if (!principal) policy.everyone = field.value as AccessPolicy['everyone'];
    else if (field.value === 'remove') delete policy.people[principal];
    else policy.people[principal] = field.value as Access;
    put(policy);
  });
  content.addEventListener('click', (ev) => {
    const button = (ev.target as Element).closest('button');
    if (button?.dataset.own) put(button.dataset.own === 'set' ? ownPolicy() : null);
    else if (button?.hasAttribute('data-copy')) copyLink(type === 'files' ? links.preview(id) : links.folder(id));
  });

  load();
  await dialog.closed;
  return changed;
}
