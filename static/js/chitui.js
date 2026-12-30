/**
 * Printers page: find printers, follow a print, manage files on the printer.
 * The server pushes changes over Socket.IO; this page keeps them in `printers` and redraws.
 */
import { $, $$, acceptDrops, api, confirmAction, duration, el, fileSize, icon, toast } from './ui.js';

const PRINTABLE = ['ctb', 'goo', 'prz'];
const MACHINE = {
  IDLE: 'Ready', PRINTING: 'Printing', FILE_TRANSFERRING: 'Receiving a file',
  EXPOSURE_TESTING: 'Testing exposure', DEVICES_TESTING: 'Checking itself', FILE_CHECKING: 'Checking a file',
};
const STAGE = {
  HOMING: 'Homing', DROPPING: 'Lowering', EXPOSING: 'Exposing', LIFTING: 'Lifting', PAUSING: 'Pausing',
  PAUSED: 'Paused', STOPPING: 'Stopping', STOPPED: 'Stopped', COMPLETE: 'Finished', FILE_CHECK: 'Checking the file',
};
const RESULT = { finished: 'Finished', failed: 'Failed', stopped: 'Stopped', unknown: 'Ended' };
const DONE = { 129: 'Print paused', 130: 'Print stopped', 131: 'Print resumed', 192: 'Printer renamed', 387: 'Time-lapse setting saved' };

const socket = io();
let printers = {};
let current = localStorage.getItem('printer');
let uploads = {};
let camera = 'off';  // off, starting, on, or what went wrong
let place = '/local'; // the folder whose files are shown
let known = {};      // what ChitUI knows about files on this printer, by name
let shared = false;  // whether the printer hands out its files
let looking = false; // whether it is being asked about files ChitUI does not know
let asked = null;    // the printer whose files and history were last asked for

// ── State helpers ───────────────────────────────────────────

const online = (p) => p.status === 'connected';
const paused = (p) => p.machine_status === 'PRINTING' && p.print_status === 'PAUSED';

function describe(p) {
  if (!online(p)) return ['offline', 'Offline'];
  if (paused(p)) return ['paused', `Paused at ${p.print_progress ?? 0}%`];
  if (p.machine_status === 'PRINTING') return ['printing', `Printing ${p.print_progress ?? 0}%`];
  return ['ready', MACHINE[p.machine_status] ?? 'Connected'];
}

const stateLabel = (p) => {
  const [kind, text] = describe(p);
  return el('span', { class: `state state-${kind}` }, text);
};

const picture = (p) => el('img', {
  src: p.icon || '/static/img/default_printer.png', alt: '',
  on: { error: (e) => { e.target.style.visibility = 'hidden'; } },
});

// ── List ────────────────────────────────────────────────────

function drawList() {
  $('#printersList').replaceChildren(...Object.entries(printers).map(([id, p]) =>
    el('button', {
      type: 'button', class: 'printer-item', data: { printerId: id },
      'aria-current': id === current ? 'true' : null, on: { click: () => select(id) },
    }, picture(p), el('span', {}, el('strong', {}, p.name), stateLabel(p)))));
}

function select(id) {
  current = id;
  localStorage.setItem('printer', id);
  stopCamera();
  place = '/local';
  known = {};
  shared = false;
  draw();
  refresh();
}

/** Ask the printer for everything this page shows about it. */
function refresh() {
  const id = asked = current;
  socket.emit('printer_info', { id });
  socket.emit('printer_files', { id, url: place });
  socket.emit('printer_history', { id });
  recall();
}

/** Fetch what ChitUI knows about files. With a folder it first looks into the ones there. */
async function recall(folder = null) {
  const id = current;
  const query = folder ? `?folder=${encodeURIComponent(folder)}` : '';
  const found = await api(`/printers/${encodeURIComponent(id)}/previews${query}`).catch(() => null);
  if (!found || id !== current || !printers[id]) return;
  ({ files: known, shared } = found);
  drawFiles();
  drawHistory();
  drawJob(printers[id]);
}

/** Files sent from other programs have a preview too, but it has to be read from the printer. */
async function look() {
  if (looking) return;
  looking = true;
  try {
    for (let before; unread() && before !== JSON.stringify(known);) {  // ChitUI reads a few at a time
      before = JSON.stringify(known);
      await recall(place);
    }
  } finally { looking = false; }
}

/** Whether there is a file or a past print here that ChitUI has not read yet. */
function unread() {
  const p = printers[current];
  if (!p || !online(p)) return false;
  const facts = (f) => known[baseName(nameOf(f))] ?? {};
  return (p.files?.[place] ?? []).some((f) => f.type !== 0 && /\.goo$/i.test(nameOf(f)) && !facts(f).read && !facts(f).layers)
    || (p.history ?? []).some((t) => t.picture && !known[t.name]?.picture);
}

const baseName = (path) => path.split('/').pop();

/** The preview of a file, or a blank tile of the same size. */
function preview(name) {
  const file = known[name];
  return file?.picture ? el('img', { class: 'preview', alt: '', loading: 'lazy', src: `/printers/${encodeURIComponent(current)}/previews/${file.picture}.png?t=${file.made}` })
    : el('span', { class: 'preview' }, icon('file-earmark'));
}

// ── Details ─────────────────────────────────────────────────

function draw() {
  drawList();
  const root = $('#printerDetail');
  const p = printers[current];
  if (!p) {
    const some = Object.keys(printers).length > 0;
    root.replaceChildren(el('div', { class: 'empty' },
      el('h1', {}, some ? 'Choose a printer' : 'No printers yet'),
      el('p', {}, some
        ? 'Pick one from the list to follow its print and manage its files.'
        : 'Turn the printer on, connect it to the same network as this computer, then find it. You can already make and slice models in Studio.'),
      some ? null : el('a', { class: 'btn btn-quiet', href: '/studio' }, 'Open Studio')));
    return;
  }

  // Keep what the user is doing: only sections whose content changed are replaced.
  if (root.dataset.printer !== current) {
    root.dataset.printer = current;
    root.replaceChildren(
      el('div', { id: 'head', class: 'printer-head' }), el('div', { id: 'job' }),
      el('div', { class: 'columns' },
        el('div', {}, el('section', { class: 'section', id: 'files' }), el('section', { class: 'section', id: 'history' })),
        el('div', {}, el('section', { class: 'section', id: 'camera' }), el('section', { class: 'section', id: 'health' }),
          el('section', { class: 'section', id: 'about' }))));
    drawFiles();
    drawHistory();
  }
  drawHead(p);
  drawJob(p);
  drawCamera();
  drawHealth(p);
  drawAbout(p);
  // The progress stays visible while another tab is open.
  document.title = `${p.machine_status === 'PRINTING' && online(p) ? `${p.print_progress ?? 0}% ` : ''}${p.name} - ChitUI`;
}

/** True when `box` already shows exactly this, so open menus and focus survive status updates. */
function unchanged(box, ...values) {
  const signature = JSON.stringify(values);
  if (box.dataset.shows === signature) return true;
  box.dataset.shows = signature;
  return false;
}

function drawHead(p) {
  const printing = online(p) && p.machine_status === 'PRINTING';
  if (unchanged($('#head'), p.name, p.brand, p.model, p.icon, describe(p))) return;
  $('#head').replaceChildren(picture(p),
    el('div', {}, el('h1', { id: 'printerName' }, p.name), el('div', { class: 'hint' }, `${p.brand} ${p.model}`), stateLabel(p),
      online(p) ? null : el('div', { class: 'hint' }, 'ChitUI connects by itself as soon as it is on. If its address has changed, use Find printers.')),
    el('div', { class: 'dropdown' },
      el('button', { type: 'button', class: 'icon-button', 'data-bs-toggle': 'dropdown', 'aria-label': 'Printer options' }, icon('three-dots-vertical')),
      el('ul', { class: 'dropdown-menu dropdown-menu-end' },
        el('li', {}, el('button', { type: 'button', class: 'dropdown-item', on: { click: rename } }, 'Rename')),
        printing ? el('li', {}, el('button', { type: 'button', class: 'dropdown-item', on: { click: () => order('stop-feeding') } }, 'Stop the resin feeder')) : null,
        el('li', {}, el('button', { type: 'button', class: 'dropdown-item', on: { click: remove } }, 'Remove from ChitUI')))));
}

function drawJob(p) {
  const box = $('#job');
  const printing = online(p) && p.machine_status === 'PRINTING';
  const name = p.current_file?.split('/').pop();
  if (unchanged(box, printing, p.print_status, p.print_progress, p.layer, p.remain_time, p.current_file, known[name]?.made)) return;
  if (!printing) { box.replaceChildren(); return; }
  const focused = box.contains(document.activeElement) ? document.activeElement.textContent : null;
  const act = (event, label, style = 'btn-quiet') =>
    el('button', { type: 'button', class: `btn ${style}`, on: { click: () => socket.emit(event, { id: current }) } }, label);
  const facts = [
    STAGE[p.print_status], p.total_layers ? `Layer ${p.layer} of ${p.total_layers}` : null,
    p.remain_time ? `${duration(p.remain_time)} left` : null,
    p.remain_time && !paused(p) ? `Done around ${clock(Date.now() + p.remain_time * 1000)}` : null,
  ].filter(Boolean);
  box.replaceChildren(el('div', { class: `job ${known[name]?.picture ? 'job-pictured' : ''}` },
    known[name]?.picture ? preview(name) : null,
    el('div', { class: 'job-top' }, el('span', { class: 'grow' }, name || 'Current print'),
      el('strong', {}, `${p.print_progress ?? 0}%`)),
    el('div', { class: 'meter', role: 'progressbar', 'aria-label': 'Print progress', 'aria-valuenow': p.print_progress ?? 0, 'aria-valuemin': 0, 'aria-valuemax': 100 },
      el('span', { style: `width:${p.print_progress ?? 0}%` })),
    el('div', { class: 'job-facts' }, facts.map((f) => el('span', {}, f))),
    el('div', { class: 'job-actions' },
      paused(p) ? act('action_resume', 'Resume', 'btn-primary') : act('action_pause', 'Pause'),
      // Before the first layer, a printer may warm up the resin for minutes.
      !paused(p) && !p.layer && p.total_layers ? el('button', { type: 'button', class: 'btn btn-quiet', on: { click: () => order('skip-preheating') } }, 'Skip warming up') : null,
      el('button', { type: 'button', class: 'btn btn-quiet', on: { click: stop } }, 'Stop print'))));
  if (focused) $$('button', box).find((b) => b.textContent === focused)?.focus();
}

const clock = (ms) => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

function drawFiles(loading = true) {
  const box = $('#files');
  if (!box) return;
  const p = printers[current];
  const listed = p.files?.[place];
  const files = [...(listed ?? [])].sort((a, b) => (a.type === 0 ? 0 : 1) - (b.type === 0 ? 0 : 1) || nameOf(a).localeCompare(nameOf(b)));
  const deeper = place.split('/').length > 2;
  const input = el('input', { type: 'file', id: 'uploadFile', class: 'visually-hidden', accept: PRINTABLE.map((e) => `.${e}`).join(','), on: { change: (e) => upload(e.target.files[0]) } });
  const active = Object.values(uploads).filter((u) => u.printer_id === current && !['complete', 'error', 'cancelled'].includes(u.status));

  const storage = (url, label) => el('button', {
    type: 'button', 'aria-pressed': String(place === url || place.startsWith(`${url}/`)), on: { click: () => open(url) },
  }, label);

  box.replaceChildren(
    el('header', {}, el('h2', {}, 'Files'),
      p.health?.usb ? el('div', { class: 'choice choice-small', role: 'group', 'aria-label': 'Storage' }, storage('/local', 'Printer'), storage('/usb', 'USB drive')) : null,
      !online(p) ? null : [el('label', { class: 'btn btn-quiet', for: 'uploadFile', tabindex: '0', role: 'button', on: { keydown: (e) => { if (e.key === 'Enter' || e.key === ' ') input.click(); } } }, 'Upload a sliced file'), input]),
    ...active.map((u) => el('div', { class: 'sending', data: { upload: u.id } },
      el('span', { role: 'status' }, u.status === 'checking' ? `The printer is checking ${u.filename}` : `Sending ${u.filename}`),
      u.status === 'checking' ? null : el('button', { type: 'button', class: 'btn btn-quiet', 'aria-label': `Cancel sending ${u.filename}`, on: { click: () => cancel(u) } }, 'Cancel'),
      el('div', { class: 'meter' }, el('span', { style: `width:${u.progress}%` })))),
    deeper ? el('button', { type: 'button', class: 'folder-up', on: { click: () => open(place.split('/').slice(0, -1).join('/')) } }, icon('arrow-left'), baseName(place)) : '',
    files.length
      ? el('ul', { class: 'rows', id: 'filesList' }, files.map(fileRow))
      : el('p', { class: 'hint', id: 'filesList' }, !online(p) ? 'They appear here when the printer is on.' : !listed && loading
        ? 'Asking the printer for its files.'
        : deeper ? 'No sliced files in this folder.' : place === '/usb' ? 'No sliced files on the USB drive.' : 'No files here yet. Drop a .goo, .ctb or .prz file on this page, or send a model from Studio.'));
}

const nameOf = (file) => file.name || file.FileName || 'Unknown';

/** Show the files in a folder of the printer. */
function open(url) {
  place = url;
  drawFiles();
  socket.emit('printer_files', { id: current, url });
}

function fileRow(file) {
  const path = nameOf(file);
  const name = baseName(path);
  if (file.type === 0) {
    return el('li', {}, el('button', { type: 'button', class: 'folder grow', on: { click: () => open(path) } }, el('span', { class: 'preview' }, icon('folder')), name),
      el('button', { type: 'button', class: 'icon-button', 'aria-label': `Delete folder ${name}`, on: { click: () => erase(path, name, true) } }, icon('trash')));
  }
  const facts = known[name]?.layers ? known[name] : null;
  const made = file.CreateTime || file.CreationTime;
  const details = [facts && duration(facts.print_time), facts && `${facts.resin_ml} ml`, facts && `${facts.layers} layers`,
    fileSize(file.FileSize ?? file.usedSize), made && new Date(made * 1000).toLocaleDateString()].filter(Boolean).join(', ');
  return el('li', {}, preview(name),
    el('div', { class: 'grow' }, name, details ? el('div', { class: 'hint' }, details) : null),
    el('button', { type: 'button', class: 'btn btn-quiet', 'aria-label': `Print ${name}`, disabled: describe(printers[current])[0] !== 'ready', on: { click: (e) => print(path, name, e.target) } }, 'Print'),
    shared ? el('a', { class: 'icon-button', 'aria-label': `Download ${name}`, href: `/api/printer/${encodeURIComponent(current)}/download?path=${encodeURIComponent(path)}` }, icon('download')) : null,
    el('button', { type: 'button', class: 'icon-button', 'aria-label': `Delete ${name}`, on: { click: () => erase(path, name) } }, icon('trash')));
}

function drawHistory() {
  const box = $('#history');
  const past = printers[current].history;
  if (!box || unchanged(box, past, known)) return;
  if (!past?.length) { box.replaceChildren(); return; }
  const total = past.filter((t) => t.result === 'finished').length;
  box.replaceChildren(el('header', {}, el('h2', {}, 'Past prints'), el('span', { class: 'hint' }, `${total} of the last ${past.length} finished`)),
    el('ul', { class: 'rows' }, past.slice(0, 10).map((t) => el('li', {}, preview(t.name),
      el('div', { class: 'grow' }, t.name || 'Unnamed print',
        el('div', { class: 'hint' }, [t.begin && new Date(t.begin * 1000).toLocaleDateString([], { day: 'numeric', month: 'short' }),
          t.seconds && duration(t.seconds), t.resin_ml && `${t.resin_ml} ml`].filter(Boolean).join(', ')),
        t.reason ? el('div', { class: 'reason' }, `Stopped at layer ${t.layers}: ${t.reason}.`) : null),
      t.video ? el('a', { class: 'btn btn-quiet', href: t.video, target: '_blank', rel: 'noopener' }, 'Time-lapse') : null,
      el('span', { class: `result result-${t.result}` }, RESULT[t.result])))));
}

function drawCamera() {
  const p = printers[current];
  const box = $('#camera');
  if (unchanged(box, p.supports_camera, online(p), camera, p.health?.timelapse)) return;
  if (!p.supports_camera) { box.replaceChildren(); return; }
  if (camera !== 'on' || !online(p)) stopCamera(online(p) ? camera : 'off');
  const view = {
    off: () => el('button', { type: 'button', class: 'camera-start', disabled: !online(p), on: { click: startCamera } }, icon('camera-video'), 'Show the camera'),
    starting: () => el('span', { role: 'status' }, 'Starting the camera'),
    on: () => el('img', { alt: `Camera of ${p.name}`, src: `/camera/${encodeURIComponent(current)}/stream?t=${Date.now()}`, on: { error: () => { camera = 'The camera stopped.'; drawCamera(); } } }),
  }[camera]?.() ?? el('div', {}, el('p', { role: 'alert' }, camera), el('button', { type: 'button', class: 'btn btn-quiet', on: { click: startCamera } }, 'Try again'));
  box.replaceChildren(
    el('header', {}, el('h2', {}, 'Camera'), camera === 'on'
      ? el('button', { type: 'button', class: 'btn btn-quiet', on: { click: () => { stopCamera(); drawCamera(); } } }, 'Turn off') : null),
    el('div', { class: 'camera' }, view),
    p.health?.timelapse === undefined ? '' : el('div', { class: 'form-check form-switch mt-3' },
      el('input', { class: 'form-check-input', type: 'checkbox', role: 'switch', id: 'timelapse', checked: Boolean(p.health.timelapse), disabled: !online(p), on: { change: (e) => socket.emit('action_timelapse', { id: current, enable: e.target.checked }) } }),
      el('label', { class: 'form-check-label', htmlFor: 'timelapse' }, 'Record a time-lapse of each print')));
}

/** Removing an <img> does not end its stream, so the printer would keep filming. */
function stopCamera(next = 'off') {
  $('#camera .camera img')?.removeAttribute('src');
  camera = next;
}

async function startCamera() {
  const id = current;
  camera = 'starting';
  drawCamera();
  let next = 'on';
  try { await api(`/camera/${encodeURIComponent(id)}/start`, { method: 'POST' }); } catch (error) { next = error.message; }
  if (id !== current || camera !== 'starting') return;
  camera = next;
  drawCamera();
}

/** Wear parts and storage: what to look after before it ruins a print. */
function drawHealth(p) {
  const h = p.health ?? {};
  const box = $('#health');
  if (unchanged(box, h.film_used, h.film_max, h.uv_temp, h.uv_temp_max, Math.floor((h.screen_seconds ?? 0) / 3600), h.free_bytes, h.box_temp, h.box_target, p.parts)) return;
  const worn = h.film_max ? h.film_used / h.film_max : 0;
  const rows = [
    h.film_used !== undefined && ['Release film', h.film_max ? `${h.film_used.toLocaleString()} of ${h.film_max.toLocaleString()} layers` : `${h.film_used.toLocaleString()} layers`,
      h.film_max ? el('div', { class: `meter ${worn > 0.9 ? 'meter-worn' : ''}` }, el('span', { style: `width:${Math.min(100, worn * 100)}%` })) : null,
      worn > 0.9 ? el('div', { class: 'reason' }, 'Replace the film soon. A worn film makes prints fail.') : null],
    h.screen_seconds !== undefined && ['Screen use', `${Math.round(h.screen_seconds / 3600).toLocaleString()} hours`],
    h.uv_temp !== undefined && ['UV light', `${Math.round(h.uv_temp)} °C`, h.uv_temp_max && h.uv_temp > h.uv_temp_max * 0.95
      ? el('div', { class: 'reason' }, `Close to its limit of ${h.uv_temp_max} °C.`) : null],
    h.box_temp ? ['Inside the cover', `${Math.round(h.box_temp)} °C${h.box_target ? ` of ${Math.round(h.box_target)} °C` : ''}`] : null,
    p.parts && ['Self-check', p.parts.length ? 'Needs attention' : 'All parts fine',
      ...p.parts.map((part) => el('div', { class: 'reason' }, `${part}.`))],
    h.free_bytes ? ['Free storage', fileSize(h.free_bytes)] : null,
  ].filter(Boolean);
  if (!rows.length) { box.replaceChildren(); return; }
  box.replaceChildren(el('header', {}, el('h2', {}, 'Condition')),
    el('dl', { class: 'condition' }, rows.map(([label, value, ...more]) => el('div', {}, el('dt', {}, label), el('dd', {}, value), ...more))));
}

function drawAbout(p) {
  const join = (v, unit = '') => (Array.isArray(v) ? v.join(' × ') : String(v).replace(/\s*[x*]\s*/g, ' × ')) + unit;
  const facts = [['Address', p.ip], ['Network', p.network], ['Firmware', p.firmware], ['Protocol', p.protocol],
    ['Screen', p.resolution && join(p.resolution, ' px')], ['Build volume', p.build_volume && join(p.build_volume, ' mm')],
    ['Reads', p.file_types?.map((t) => `.${t}`).join(', ')]];
  $('#about').replaceChildren(el('header', {}, el('h2', {}, 'About this printer')),
    el('dl', { class: 'facts' }, facts.filter(([, v]) => v && !/^unknown$/i.test(v)).flatMap(([k, v]) => [el('dt', {}, k), el('dd', {}, v)])));
}

// ── Actions ─────────────────────────────────────────────────

/** Ask the server to do something with this printer. It waits until the printer has really done it. */
async function ask(id, what, done, json = {}) {
  try {
    await api(`/api/printer/${encodeURIComponent(id)}/${what}`, { method: 'POST', json });
    toast(done, 'success');
    return true;
  } catch (error) { toast(error.message, 'error'); return false; }
}

const order = (what) => ask(current, what, what === 'skip-preheating' ? 'Warming up skipped' : 'Resin feeder stopped');

async function print(path, name, button) {
  const id = current;
  if (!await confirmAction({
    title: `Print ${name} on ${printers[id].name}?`,
    text: 'Check that the build plate is clean and empty, and that there is enough resin in the vat.', action: 'Start printing',
  })) return;
  button.disabled = true;
  button.textContent = 'Starting…';
  await ask(id, 'print', 'Print started', { filename: path });
  if (id === current) drawFiles();
}

async function erase(path, name, folder = false) {
  const id = current;
  if (!await confirmAction({
    title: `Delete ${name}?`, action: 'Delete', danger: true,
    text: `${folder ? 'The folder and everything in it are' : 'It is'} removed from the printer and cannot be brought back.`,
  })) return;
  if (await ask(id, 'delete', `${name} deleted`, { filename: path, folder })) socket.emit('printer_files', { id, url: place });
}

async function cancel(task) {
  try { await api(`/api/uploads/${task.id}/cancel`, { method: 'POST' }); } catch (error) { toast(error.message, 'error'); }
}

async function stop() {
  if (await confirmAction({ title: 'Stop this print?', text: 'A stopped print cannot be continued.', action: 'Stop print', danger: true })) {
    socket.emit('action_stop', { id: current });
  }
}

async function rename() {
  const name = await confirmAction({ title: 'Name of this printer', action: 'Rename', input: printers[current].name });
  if (name && name !== printers[current].name) {
    socket.emit('action_rename', { id: current, name });
    printers[current].name = name;
    draw();
  }
}

async function remove() {
  const p = printers[current];
  if (!await confirmAction({ title: `Remove ${p.name}?`, text: 'ChitUI forgets this printer. Files on the printer stay there.', action: 'Remove', danger: true })) return;
  try {
    await api(`/api/printer/${encodeURIComponent(current)}/remove`, { method: 'POST' });
    delete printers[current];
    current = null;
    delete $('#printerDetail').dataset.printer;
    draw();
  } catch (error) { toast(error.message, 'error'); }
}

async function upload(file) {
  if (!file) return;
  if (!PRINTABLE.includes(file.name.split('.').pop().toLowerCase())) {
    toast('Printers need a sliced .goo, .ctb or .prz file. Open STL and other models in Studio.', 'error');
    return;
  }
  const form = new FormData();
  form.append('file', file);
  form.append('printer', current);
  try { await api('/upload', { method: 'POST', form }); } catch (error) { toast(error.message, 'error'); }
}

acceptDrops('Drop to send this file to the printer', (file) => {
  if (printers[current]) upload(file); else toast('Choose a printer first.', 'error');
});

// ── Finding printers ────────────────────────────────────────

let scanning = false;

$('#btnScanLAN').addEventListener('click', () => {
  scanning = true;
  $('#btnScanLAN').disabled = true;
  $('#btnScanLAN').textContent = 'Looking…';
  socket.emit('scan_lan', { timeout: 5 });
});

socket.on('scan_progress', (data) => {
  if (!data.complete || !scanning) return;
  scanning = false;
  $('#btnScanLAN').disabled = false;
  $('#btnScanLAN').textContent = 'Find printers';
  if (data.success) toast(data.status.replace('Scan complete! ', ''), 'success');
  else toast('No printers answered. Check that the printer is on and on this network, or add it by address.', 'error');
});

$('#btnAddPrinter').addEventListener('click', () => $('#addPrinter').showModal());
$('#btnAddCancel').addEventListener('click', () => $('#addPrinter').close());
$('#formAddPrinter').addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = $('#btnAddSave');
  const { ip, name } = Object.fromEntries(new FormData(event.target));
  button.disabled = true;
  button.textContent = 'Adding…';
  try {
    const { printer_id: id } = await api('/api/printer/add', { method: 'POST', json: { ip, name } });
    printers = await api('/api/printer/list');
    $('#addPrinter').close();
    event.target.reset();
    select(id);
  } catch (error) { toast(error.message, 'error'); } finally {
    button.disabled = false;
    button.textContent = 'Add printer';
  }
});

// ── Server messages ─────────────────────────────────────────

function server(connected) {
  const label = $('#serverStatus');
  label.className = `state hint ${connected ? 'state-ready' : 'state-offline'}`;
  label.textContent = connected ? 'Live' : 'Reconnecting';
}

socket.on('connect', () => { asked = null; server(true); });
socket.on('disconnect', () => server(false));
socket.on('connect_error', () => server(false));

socket.on('printers', (data) => {
  const before = printers[current];
  printers = data;
  const ids = Object.keys(printers);
  if (!printers[current] && ids.length === 1) [current] = ids;
  draw();
  if (!printers[current]) return;
  drawFiles();
  // What the server has may be old: ask again on every visit and whenever the printer comes back.
  if (asked !== current || (online(printers[current]) && !(before && online(before)))) refresh();
});

socket.on('printer_removed', ({ id }) => { delete printers[id]; draw(); });

socket.on('printer_status', ({ id, ...status }) => {
  const p = printers[id];
  if (!p) return;
  if (p.machine_status === 'PRINTING' && status.machine_status === 'IDLE' && p.print_progress >= 99) toast(`${p.name} has finished printing`, 'success');
  const was = describe(p)[0];
  Object.assign(p, status);
  draw();
  if (id === current && describe(p)[0] !== was) drawFiles();  // files can only be printed while it is ready
});

socket.on('printer_attributes', ({ id, attributes, health, ...more }) => {
  if (!printers[id] || !attributes) return;
  const usb = printers[id].health?.usb;
  Object.assign(printers[id], { health, ...more });
  if (id === current && usb !== health.usb) drawFiles();
  printers[id].resolution = attributes.Resolution ?? printers[id].resolution;
  printers[id].build_volume = attributes.XYZsize ?? printers[id].build_volume;
  draw();
});

socket.on('printer_history', ({ id, history }) => {
  if (!printers[id]) return;
  printers[id].history = history;
  if (id === current) { drawHistory(); look(); }
});

socket.on('printer_response', ({ id, cmd, data }) => {
  const p = printers[id];
  if (!p) return;
  if (cmd === 258 && data.FileList) {
    p.files = { ...p.files, [data.Url || '/local']: data.FileList };
    if (id === current) { drawFiles(false); look(); }
    return;
  }
  if (!(cmd in DONE)) return;
  if (data.Ack) toast(`${p.name} refused (code ${data.Ack}).`, 'error');
  else toast(DONE[cmd], 'success');
});

socket.on('printer_error', (data) => toast(`Printer error: ${data.error_message}`, 'error'));
socket.on('printer_notice', (data) => toast(data.message));

socket.on('upload_progress', (task) => {
  uploads[task.id] = task;
  if (task.status === 'complete') toast(`${task.filename} is on ${task.printer_name}`, 'success');
  if (task.status === 'cancelled') toast(`${task.filename} was not sent`);
  if (task.status === 'error') toast(`Could not send ${task.filename}: ${task.message}`, 'error');
  if (task.printer_id !== current) return;
  drawFiles();
  if (task.status === 'complete') recall();
});

// Nothing is drawn until the server has sent its printers, so nobody is told there are none too early.
