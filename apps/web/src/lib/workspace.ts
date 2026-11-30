type Team = {id:string; name:string; role:string; org_id:string; organization:string; owner:boolean};
type TeamList = {authenticated:boolean; login_available?:boolean; teams?:Team[]};
const byId = <T extends HTMLElement = HTMLElement>(id:string) => document.getElementById(id) as T;
const active = () => new URL(location.href).searchParams.get('team') || '';
const msg = (message:string) => { byId('workspace-message').textContent = message; };
let signedIn = false;

function switchTeam(id:string) {
  const url = new URL(location.href);
  url.searchParams.delete('team');
  if (id) url.searchParams.set('team', id);
  url.hash = '';
  location.replace(url.href);
}

async function request(path:string, method='GET', body?:object) {
  const reply = await fetch('/api' + path, {
    method, cache:'no-store',
    headers:{'X-Workspace-Request':'1','X-Tenant-ID':active(),'Content-Type':'application/json'},
    body:body ? JSON.stringify(body) : undefined
  });
  const result = await reply.json();
  if (!reply.ok) throw Error(result.detail || reply.statusText);
  return result;
}

function action(parent:HTMLElement, label:string, run:()=>Promise<void>) {
  const button = document.createElement('button');
  button.type = 'button'; button.className = 'btn'; button.textContent = label;
  button.onclick = () => run().catch(e => msg(e.message));
  parent.append(button);
}

async function refreshAdmin() {
  const [people,u] = await Promise.all([request('/workspace/members'), request('/workspace/usage')]);
  byId('workspace-usage').textContent = `Tài liệu ${u.documents}/${u.max_documents} · Ký ức ${u.memories}/${u.max_memories} · Nguồn ${u.source_bytes}/${u.max_source_bytes ?? "∞"} byte · Job ${u.running}/${u.job_limit} · ${new Date(u.as_of).toLocaleTimeString()}`;
  const host = byId('workspace-members');
  host.replaceChildren();
  for (const member of people.members) {
    const row = document.createElement('div');
    row.textContent = member.email || member.id;
    const role = document.createElement('select');
    role.setAttribute('aria-label','Vai trò ' + row.textContent);
    for (const value of ['viewer','editor','admin']) role.add(new Option(value,value,false,value===member.role));
    row.append(role);
    action(row,'Lưu',async()=>{await request('/workspace/members/'+member.id,'PUT',{role:role.value}); location.reload();});
    action(row,'Gỡ',async()=>{await request('/workspace/members/'+member.id,'DELETE'); location.reload();});
    host.append(row);
  }
  for (const invite of people.invitations) {
    const row = document.createElement('div');
    row.textContent = invite.email + ' · ' + invite.role;
    action(row,'Gửi lại',async()=>{await request('/workspace/invitations','POST',{email:invite.email,role:invite.role}); await refreshAdmin();});
    action(row,'Hủy',async()=>{await request('/workspace/invitations/'+invite.id,'DELETE'); await refreshAdmin();});
    host.append(row);
  }
}

export async function initWorkspace() {
  const panel = byId('workspace-panel');
  const fragment = new URLSearchParams(location.hash.slice(1));
  if (fragment.has('invite')) {
    sessionStorage.setItem('workspace-invite',fragment.get('invite')!);
    history.replaceState(null,'',location.pathname+location.search);
  }
  try {
    const state:TeamList = await request('/workspace');
    panel.hidden = !state.authenticated && !state.login_available;
    const login = byId<HTMLAnchorElement>('workspace-login');
    login.hidden = state.authenticated || !state.login_available;
    login.onclick = () => sessionStorage.setItem('workspace-return',location.search);
    if (!state.authenticated) return;
    signedIn = true;
    byId('personal-controls').hidden = false;
    byId('api-conn-form').hidden = true;
    byId<HTMLInputElement>('api-endpoint').value = '/api';
    byId<HTMLInputElement>('tenant-id').value = active();
    byId('workspace-logout').onclick = () => request('/auth/logout','POST').then(()=>switchTeam('')).catch(e=>msg(e.message));
    const invite = sessionStorage.getItem('workspace-invite');
    if (invite) {
      try {
        const joined = await request('/workspace/accept','POST',{token:invite});
        sessionStorage.removeItem('workspace-invite'); switchTeam(joined.team_id); return;
      } catch(e) { msg(String(e)); sessionStorage.removeItem('workspace-invite'); }
    }
    const teams = state.teams || [];
    const previous = sessionStorage.getItem('workspace-return');
    sessionStorage.removeItem('workspace-return');
    const preferred = previous && new URLSearchParams(previous).get('team');
    const team = teams.find(t=>t.id===active());
    if (!team && teams.length) { switchTeam(teams.find(t=>t.id===preferred)?.id || teams[0].id); return; }
    if (active() && !team) { switchTeam(''); return; }
    const select = byId<HTMLSelectElement>('workspace-select');
    teams.forEach(t=>select.add(new Option(t.organization+' / '+t.name+' · '+t.role,t.id,false,t.id===active())));
    select.onchange = () => switchTeam(select.value);
    const create = byId<HTMLFormElement>('workspace-create');
    const org = create.elements.namedItem('org') as HTMLSelectElement;
    for (const t of teams.filter(t=>t.owner)) if (!Array.from(org.options).some(o=>o.value===t.org_id)) org.add(new Option('Thêm team vào '+t.organization,t.org_id));
    let requestId = crypto.randomUUID();
    create.oninput = () => {requestId = crypto.randomUUID();};
    create.onsubmit = e => {
      e.preventDefault();
      request('/workspace/teams','POST',{name:new FormData(create).get('name'),org_id:org.value || null,request_id:requestId})
        .then(t=>switchTeam(t.team_id)).catch(e=>msg(e.message));
    };
    const admin = byId<HTMLDetailsElement>('workspace-admin');
    admin.hidden = team?.role !== 'admin';
    admin.ontoggle = () => {if (admin.open) refreshAdmin().catch(e=>msg(e.message));};
    const form = byId<HTMLFormElement>('workspace-invite');
    form.onsubmit = e => {
      e.preventDefault();
      request('/workspace/invitations','POST',Object.fromEntries(new FormData(form)))
        .then(async()=>{form.reset(); await refreshAdmin(); msg('Đã gửi lời mời');}).catch(e=>msg(e.message));
    };
    const revalidate = async () => {
      try {
        const current:TeamList = await request('/workspace');
        if (!current.authenticated || current.teams?.find(t=>t.id===active())?.role !== team?.role) location.reload();
      } catch {location.reload();}
    };
    window.addEventListener('focus',revalidate);
    window.setInterval(revalidate,30000);
  } catch(e) {
    if (active() || sessionStorage.getItem('workspace-invite')) {
      panel.hidden=false; msg(String(e)); byId('workspace-login').hidden=false;
    }
  }
}

export function workspaceHeaders(): Record<string,string> {
  return signedIn ? {'X-Workspace-Request':'1','X-Tenant-ID':active()} : {};
}
