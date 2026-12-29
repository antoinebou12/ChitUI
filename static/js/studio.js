/**
 * Studio: get a model, prepare it, slice it, print it.
 *
 * Anything slow is a job on the server: start it, then poll until it is done.
 */
import { $, $$, acceptDrops, api, confirmAction, duration, el, fileSize, icon, safeUrl, toast } from './ui.js';

const API = '/api/studio';
const MODEL_FILES = ['stl', 'obj', '3mf', 'glb', 'ply', 'zip'];
const wait = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

let status;            // engines, generators, sites and printer profiles
let models = [];
let model = null;      // the selected one
let picture = null;    // the chosen image file
let viewer = null;
let job = null;        // the running job's id
let printers = {};     // by id, as the server knows them

// ── Jobs ────────────────────────────────────────────────────

/** Start a job, show its progress, and resolve to its result (null if cancelled). */
async function run(path, options, first) {
  if (job) throw new Error('Wait for the current task to finish, or cancel it.');
  job = 'starting';
  progress(0, first);
  try {
    let state = await api(API + path, { method: 'POST', ...options });
    job = state.id;
    while (state.state === 'queued' || state.state === 'running') {
      await wait(350);
      state = await api(`${API}/jobs/${job}`);
      progress(state.progress, state.message);
    }
    if (state.state === 'failed') throw new Error(state.error);
    return state.state === 'done' ? state.result : null;
  } finally {
    job = null;
    $('#busy').hidden = true;
  }
}

function progress(value, text) {
  $('#busy').hidden = false;
  $('#busyBar').style.width = `${Math.round(value * 100)}%`;
  if ($('#busyText').textContent !== text) $('#busyText').textContent = text;
}

$('#btnCancel').addEventListener('click', () => {
  if (job && job !== 'starting') api(`${API}/jobs/${job}/cancel`, { method: 'POST' }).catch(() => {});
  $('#busyText').textContent = 'Cancelling';
});

/** Run an action and show any problem as a message. */
const guarded = (action) => async (...args) => {
  try { return await action(...args); } catch (error) { toast(error.message, 'error'); return null; }
};

// ── Steps ───────────────────────────────────────────────────

function go(step) {
  $$('[data-step]').forEach((button) => {
    button.disabled = (button.dataset.step !== 'get' && !model) || (button.dataset.step === 'print' && !model?.slice);
    if (button.dataset.step === step) button.setAttribute('aria-current', 'step');
    else button.removeAttribute('aria-current');
  });
  $$('[data-panel]').forEach((panel) => { panel.hidden = panel.dataset.panel !== step; });
  showLayers(Boolean(model?.slice) && (step === 'slice' || step === 'print'));
  if (step === 'print') loadPrinters();
}
const currentStep = () => $('[data-step][aria-current]')?.dataset.step ?? 'get';

$$('[data-step]').forEach((b) => b.addEventListener('click', () => go(b.dataset.step)));
$$('[data-go]').forEach((b) => b.addEventListener('click', () => go(b.dataset.go)));
$$('[data-way]').forEach((b) => b.addEventListener('click', () => way(b.dataset.way)));

function way(name) {
  $$('[data-way]').forEach((b) => b.setAttribute('aria-pressed', b.dataset.way === name));
  $$('[data-way-panel]').forEach((p) => { p.hidden = !p.dataset.wayPanel.split(' ').includes(name); });
  if (name === 'image' || name === 'words') drawEngine();
}
const currentWay = () => $('[data-way][aria-pressed=true]').dataset.way;

// ── Library ─────────────────────────────────────────────────

function drawLibrary() {
  $('#library').replaceChildren(...(models.length ? models.map((m) => el('li', {},
    el('button', {
      type: 'button', title: m.name, 'aria-current': m.id === model?.id ? 'true' : null, data: { modelId: m.id },
      on: { click: guarded(() => open(m, 'prepare')) },
    }, el('img', { src: file(m, 'thumb.png'), alt: '' }), el('span', {}, m.name))))
    : [el('li', { class: 'hint' }, 'Models you make or import are kept here.')]));
}

const file = (m, name) => `${API}/models/${m.id}/file/${name}?t=${m.stamp ?? 0}`;

/** Put a new or changed model in the library and show it. */
function keep(changed, step) {
  if (!changed) return null;
  changed.stamp = Date.now();
  const at = models.findIndex((m) => m.id === changed.id);
  if (at < 0) models.unshift(changed); else models[at] = changed;
  return open(changed, step);
}

async function open(m, step) {
  const same = model?.id === m.id && model.stamp === m.stamp;
  const reframe = model?.id !== m.id || model?.report.size_mm.join() !== m.report.size_mm.join();
  model = m;
  history.replaceState(null, '', `#${m.id}`);
  drawLibrary();
  drawModel();
  drawSlice();
  go(step);
  if (!same) await show(m, reframe);
}

async function show(m, reframe) {
  $('#stageHint').hidden = true;
  if (!viewer) { // no WebGL here: a still picture is better than nothing
    $('#flatView').src = file(m, 'thumb.png');
    $('#flatView').hidden = false;
    return;
  }
  const load = async (name) => {
    const reply = await fetch(file(m, name));
    if (!reply.ok) throw new Error('The model could not be loaded.');
    return reply.arrayBuffer();
  };
  const parts = await Promise.all([load('model.stl'), m.has_supports ? load('supports.stl') : null]);
  if (model !== m) return; // another model was picked meanwhile
  viewer.show(...parts);
  placeCopies();
  if (reframe) viewer.frame();
  $('#viewer').dataset.shows = m.id;
}

$('#btnFrame').addEventListener('click', () => viewer?.frame());
$('#btnOverhangs').addEventListener('click', ({ currentTarget: button }) => {
  const on = button.getAttribute('aria-pressed') !== 'true';
  button.setAttribute('aria-pressed', on);
  viewer?.setOverhangs(on);
});

// ── 1. Get a model ──────────────────────────────────────────

const fromWords = () => currentWay() === 'words';
const engine = () => (fromWords() ? 'figure' : $('[name=engine]:checked').value);
const local = () => status.engines.find((e) => e.key === 'figure');
const maker = () => status.makers.find((m) => m.key === $('#maker').value); // undefined: this computer
const credits = {}; // what is left with each online generator, once asked

function drawMakers() {
  const chosen = $('#maker').value || localStorage.getItem('maker')
    || (local().ready ? 'local' : status.makers.find((m) => m.connected)?.key) || 'local';
  $('#maker').replaceChildren(
    el('option', { value: 'local' }, 'This computer'),
    ...status.makers.map((m) => el('option', { value: m.key }, m.name)));
  $('#maker').value = chosen;
}

function drawEngine() {
  if (!status) return; // it is drawn once loaded
  $$('[data-for-way]').forEach((part) => { part.hidden = part.dataset.forWay !== currentWay(); });
  $$('[data-for-engine]').forEach((part) => { part.hidden = part.dataset.forEngine !== engine(); });
  $$('#imageForm input, #imageForm select, #imageForm textarea').forEach((input) => {
    input.disabled = Boolean(input.closest('[hidden]:not(#imageForm)'));
  });
  // The model on this computer only understands pictures.
  $('#maker option[value=local]').disabled = fromWords();
  if (fromWords() && !maker()) $('#maker').value = (status.makers.find((m) => m.connected) ?? status.makers[0]).key;

  const online = engine() === 'figure' ? maker() : null;
  const ready = engine() === 'relief' || (online ? online.connected : local().ready);
  if (engine() === 'figure') drawMaker(online);
  $('#backupRow').hidden = !online?.connected || fromWords() || !local().ready;
  $('#licenceNote').textContent = engine() === 'figure' && !online ? local().licence : '';
  $('#btnGenerate').disabled = !ready || !(fromWords() ? $('#prompt').value.trim().length > 2 : picture);
}

/** Who makes the model, what it costs, and what leaves this computer. */
function drawMaker(online) {
  const note = $('#makerNote');
  if (!online) {
    note.replaceChildren(local().ready ? 'Free, and your picture stays here. It takes a few minutes on the graphics card.'
      : el('div', { class: 'notice notice-warning' }, 'The 3D generator is not installed yet. It needs an NVIDIA card and about 15 GB of disk. Run this in the ChitUI folder, then reload: ',
        el('code', {}, local().setup)));
    return;
  }
  if (!online.connected) {
    note.replaceChildren(el('div', { class: 'notice' }, `${online.name} needs your own API key. ${online.note ? `${online.note}. ` : ''}`,
      status.is_admin ? el('button', { type: 'button', class: 'btn btn-quiet btn-sm d-block mt-2', on: { click: () => askKey(online) } }, `Add ${online.name} key`)
        : 'Ask an administrator to add it.'));
    return;
  }
  const price = online.credits[$('#figureDetail').value];
  const left = credits[online.key];
  note.replaceChildren(`Your ${fromWords() ? 'description' : 'picture'} is sent to ${online.name}. This uses ${price} `,
    typeof left === 'number' ? `of your ${left.toLocaleString()} credits.` : 'credits.',
    ...(status.is_admin ? [' ', el('button', { type: 'button', class: 'link', on: { click: () => askKey(online) } }, 'Change key')] : []));
  if (left === undefined) {
    credits[online.key] = null; // ask once
    api(`${API}/makers/${online.key}/credits`).then((found) => { credits[online.key] = found.credits; drawEngine(); }).catch(() => {});
  }
}

function askKey(online) {
  const dialog = $('#keyDialog');
  const close = (text) => { dialog.close(); if (text) toast(text, 'success'); delete credits[online.key]; drawEngine(); };
  dialog.replaceChildren(
    el('h2', { id: 'keyTitle' }, `Connect ${online.name}`),
    keyForm(online, `Models are paid for with your own ${online.name} account.`, () => close(`${online.name} is connected`),
      online.connected ? el('button', { type: 'button', class: 'btn btn-quiet', on: { click: guarded(async () => {
        Object.assign(status, await api(`${API}/keys/${online.key}`, { method: 'DELETE' }));
        close(`${online.name} key forgotten`);
      }) } }, 'Forget key') : null,
      el('button', { type: 'button', class: 'btn btn-quiet', on: { click: () => dialog.close() } }, 'Cancel')));
  dialog.showModal();
}

function choosePicture(chosen) {
  if (!chosen) return;
  picture = chosen;
  const preview = $('#imagePreview');
  if (preview.src) URL.revokeObjectURL(preview.src);
  preview.src = URL.createObjectURL(chosen);
  preview.hidden = false;
  $('#imageHint').textContent = 'Click to choose another';
  drawEngine();
}

$('#imageInput').addEventListener('change', (e) => choosePicture(e.target.files[0]));
$$('[name=engine], #maker, #figureDetail').forEach((r) => r.addEventListener('change', drawEngine));
$('#prompt').addEventListener('input', drawEngine);
$('#imageForm').addEventListener('submit', guarded(async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  form.set('engine', engine());
  if (!fromWords()) form.set('image', picture, picture.name);
  if (engine() === 'figure') {
    form.set('backup', $('#backup').checked);
    localStorage.setItem('maker', $('#maker').value);
    delete credits[$('#maker').value];
  }
  const made = await run('/generate', { form }, fromWords() ? 'Sending the description' : 'Sending the picture');
  if (made?.origin.note) toast(made.origin.note);
  keep(made, 'prepare');
}));

async function addFile(chosen) {
  if (!chosen) return;
  const form = new FormData();
  form.append('file', chosen);
  keep(await run('/models', { form }, 'Sending the file'), 'prepare');
}
$('#fileInput').addEventListener('change', guarded(async (e) => {
  const [chosen] = e.target.files;
  e.target.value = ''; // so the same file can be picked again
  await addFile(chosen);
}));

acceptDrops('Drop to add this file', guarded(async (dropped) => {
  if (dropped.type.startsWith('image/')) {
    go('get');
    way('image');
    choosePicture(dropped);
  } else if (MODEL_FILES.includes(dropped.name.split('.').pop().toLowerCase())) await addFile(dropped);
  else throw new Error('Drop a picture, or an STL, OBJ, 3MF, GLB, PLY or ZIP file.');
}));

// ── Finding models online ───────────────────────────────────

const site = () => status.sources.find((s) => s.key === $('[name=site]:checked').value);

function drawSites() {
  const chosen = $('[name=site]:checked')?.value ?? status.sources[0].key;
  const legend = $('#sites legend');
  $('#sites').replaceChildren(legend, ...status.sources.map((s) => el('label', {},
    el('input', { type: 'radio', name: 'site', value: s.key, checked: s.key === chosen, on: { change: drawSite } }), s.name)));
  drawSite();
}

function drawSite() {
  const s = site();
  $('#results').replaceChildren();
  $('#btnFind').textContent = s.kind === 'link' ? `Open ${s.name}` : 'Search';
  $('#btnFind').disabled = s.kind === 'key' && !s.connected;
  const note = [];
  if (s.kind === 'link') note.push(el('p', { class: 'hint' }, `${s.name} has no public search for other apps. ChitUI opens your search on their site. Download the model there, then drop the file onto this page.`));
  else if (s.note) note.push(el('p', { class: 'hint' }, `${s.note}.`));
  if (s.fields.length && !s.connected) {
    const purpose = s.kind === 'open' ? `Searching works now. To import directly, connect your ${s.name} account.` : `${s.name} needs your own API key.`;
    note.push(status.is_admin ? el('div', { class: 'notice' }, keyForm(s, purpose, () => { toast(`${s.name} is connected`, 'success'); drawSites(); }))
      : el('p', { class: 'notice' }, `${purpose} Ask an administrator to add it.`));
  }
  if (s.connected && status.is_admin) {
    note.push(el('button', { type: 'button', class: 'btn btn-quiet btn-sm', on: { click: guarded(async () => {
      Object.assign(status, await api(`${API}/keys/${s.key}`, { method: 'DELETE' }));
      drawSites();
    }) } }, `Forget the ${s.name} key`));
  }
  $('#siteNote').replaceChildren(...note);
}

const FIELD = { username: 'Username', secret_id: 'SecretId', secret_key: 'SecretKey' };

/** Keys go to the server once and are never sent back to a browser. */
function keyForm(s, purpose, saved, ...others) {
  const url = safeUrl(s.key_url);
  const problem = el('p', { class: 'reason mb-2', role: 'alert' });
  const button = el('button', { type: 'submit', class: 'btn btn-primary' }, 'Save key');
  return el('form', { id: 'keyForm', on: { submit: async (event) => {
    event.preventDefault();
    const json = Object.fromEntries(new FormData(event.target));
    problem.textContent = '';
    button.disabled = true;
    try {
      Object.assign(status, await api(`${API}/keys/${s.key}`, { method: 'PUT', json }));
      saved();
    } catch (error) { problem.textContent = error.message; } finally { button.disabled = false; }
  } } },
  el('p', { class: 'mb-2' }, `${purpose} `, url ? el('a', { href: url, target: '_blank', rel: 'noopener' }, `Get a key from ${s.name}`) : null),
  ...s.fields.map((f) => el('input', {
    class: 'form-control mb-2', name: f, required: true, autocomplete: 'off', type: f === 'username' ? 'text' : 'password',
    'aria-label': FIELD[f] ?? 'API key', placeholder: FIELD[f] ?? 'API key',
  })),
  problem, el('div', { class: others.length ? 'confirm-actions mt-3' : null }, others, button));
}

$('#findForm').addEventListener('submit', guarded(async (event) => {
  event.preventDefault();
  const s = site();
  const query = new URLSearchParams({ source: s.key, q: $('#findText').value.trim() });
  // A tab opened after waiting for the server would be blocked as a pop-up, so open it now.
  const tab = s.kind === 'link' ? window.open('', '_blank') : null;
  if (tab) tab.opener = null;
  const button = $('#btnFind');
  button.disabled = true;
  if (!tab) $('#results').replaceChildren(el('p', { class: 'hint', role: 'status' }, `Searching ${s.name}`));
  try {
    const found = await api(`${API}/search?${query}`);
    if (site() !== s) return;
    if (tab) tab.location.replace(found.page);
    else drawResults(s, found);
  } catch (error) {
    tab?.close();
    $('#results').replaceChildren();
    throw error;
  } finally { button.disabled = false; }
}));

function drawResults(s, { results, page }) {
  const more = el('a', { href: safeUrl(page), target: '_blank', rel: 'noopener' }, `See this search on ${s.name}`);
  if (!results.length) {
    $('#results').replaceChildren(el('p', { class: 'hint' }, 'Nothing found. Try a simpler word. ', more));
    return;
  }
  $('#results').replaceChildren(...results.map((r) => {
    const url = safeUrl(r.url);
    return el('article', { class: 'result' },
      safeUrl(r.image) ? el('img', { src: r.image, alt: '', loading: 'lazy', referrerPolicy: 'no-referrer', on: { error: (e) => e.target.replaceWith(el('div', { class: 'no-image' })) } })
        : el('div', { class: 'no-image' }),
      el('a', { class: 'title', href: url, target: '_blank', rel: 'noopener' }, r.title),
      el('div', { class: 'hint' }, [r.creator, r.licence, r.price].filter(Boolean).join(', ')),
      s.can_import
        ? el('button', { type: 'button', class: 'btn btn-quiet btn-sm', 'aria-label': `Import ${r.title}`, on: { click: guarded(async () => keep(await run('/import', { json: r }, 'Downloading'), 'prepare')) } }, 'Import')
        : el('a', { class: 'btn btn-quiet btn-sm', href: url, target: '_blank', rel: 'noopener' }, `View on ${s.name}`));
  }), el('p', { class: 'hint' }, more));
}

// ── 2. Prepare ──────────────────────────────────────────────

const facts = (box, rows) => $(box).replaceChildren(...rows.filter(([, v]) => v).flatMap(([k, v]) => [el('dt', {}, k), el('dd', {}, v)]));

function drawModel() {
  const { report, origin } = model;
  $('#modelName').textContent = model.name;
  const made = origin.engine === 'relief' ? 'Relief made from a picture'
    : `Made from ${origin.prompt ? `“${origin.prompt}”` : 'a picture'} by ${origin.maker ?? 'AI'}${origin.note ? `. ${origin.note}` : ''}`;
  const from = { upload: 'Imported from a file', generated: made }[origin.type];
  const url = safeUrl(origin.url);
  $('#modelOrigin').replaceChildren(from ?? '', ...(origin.type === 'site'
    ? [url ? el('a', { href: url, target: '_blank', rel: 'noopener' }, `From ${origin.site}`) : `From ${origin.site}`, origin.creator ? ` by ${origin.creator}` : '', origin.licence ? `. Licence: ${origin.licence}` : '']
    : []));
  $('#modelSource').hidden = !model.has_picture;
  if (model.has_picture) $('#modelSource img').src = file(model, 'source.png');
  facts('#modelFacts', [
    ['Size', `${report.size_mm.map((n) => n.toFixed(1)).join(' × ')} mm`],
    ['Volume', `${report.volume_ml.toFixed(1)} ml`],
    ['Triangles', report.triangles.toLocaleString()],
  ]);
  $('#modelIssues').replaceChildren(...(report.issues.length
    ? report.issues.map((i) => el('div', { class: `notice ${i.level === 'error' ? 'notice-error' : 'notice-warning'}` }, i.text))
    : [el('div', { class: 'state state-ready' }, 'No problems found')]));
  $('#shapeHeight').value = report.size_mm[2].toFixed(1);
  $('#supports').checked = model.has_supports;
  $('#downloadStl').href = `${API}/models/${model.id}/file/model.stl?download=1`;
}

const reshape = async (rotate, height) =>
  keep(await run(`/models/${model.id}/reshape`, { json: { rotate, height } }, 'Resizing'), 'prepare');

$('#shapeForm').addEventListener('submit', guarded((event) => {
  event.preventDefault();
  return reshape(model.rotate, Number($('#shapeHeight').value));
}));

$$('[data-turn]').forEach((button) => button.addEventListener('click', guarded(() => {
  const axis = 'xyz'.indexOf(button.dataset.turn);
  const rotate = model.rotate.map((angle, i) => (i === axis ? (angle + 90) % 360 : angle));
  // Turning changes which side is up, so keep the scale rather than the height.
  return reshape(rotate, null);
})));

$('#supports').addEventListener('change', guarded(async ({ target }) => {
  try {
    keep(await run(`/models/${model.id}/supports`, { json: { enabled: target.checked } }, 'Placing supports'), 'prepare');
  } finally { target.checked = model.has_supports; }
}));

$('#btnDelete').addEventListener('click', guarded(async () => {
  if (!await confirmAction({ title: `Delete ${model.name}?`, text: 'The model and its sliced file are removed from ChitUI. This cannot be undone.', action: 'Delete', danger: true })) return;
  await api(`${API}/models/${model.id}`, { method: 'DELETE' });
  models = models.filter((m) => m.id !== model.id);
  model = null;
  viewer?.clear();
  $('#flatView').hidden = true;
  $('#stageHint').hidden = false;
  history.replaceState(null, '', location.pathname);
  drawLibrary();
  go('get');
}));

// ── 3. Slice ────────────────────────────────────────────────

const plateSize = () => status.profiles.find((p) => p.key === $('#profile').value).size_mm;

function restoreSettings() {
  $('#profile').replaceChildren(...status.profiles.map((p) => el('option', { value: p.key }, p.name)));
  const saved = JSON.parse(localStorage.getItem('slice') ?? '{}');
  Object.entries(saved).forEach(([name, value]) => {
    const input = $(`#sliceForm [name="${name}"]`);
    if (input) input.value = value;
  });
  if (!$('#profile').value) $('#profile').selectedIndex = 0;
  if (!saved.profile) {
    const match = Object.values(printers).map(profileOf).find(Boolean);
    if (match) $('#profile').value = match.key;
  }
  profileChanged();
}

/** The slicing profile of a printer: the same screen, and the closest model name. */
function profileOf(p) {
  if (p.status !== 'connected') return null;
  const screen = String(p.resolution ?? '').match(/\d+/g)?.join();
  const name = String(p.model).toLowerCase().replace(/[^a-z0-9]/g, '');
  const fits = status.profiles.filter((f) => !screen || f.resolution.join() === screen);
  return fits.filter((f) => name.includes(f.key.replace('16k', ''))).sort((a, b) => b.key.length - a.key.length)[0]
    ?? (screen ? fits[0] : null) ?? null;
}

function profileChanged() {
  viewer?.setPlate(plateSize());
  const same = Object.values(printers).find((p) => profileOf(p)?.key === $('#profile').value);
  $('#profileMatch').textContent = same ? `Matches ${same.name}, which is connected.` : '';
}
$('#profile').addEventListener('change', profileChanged);

$('#sliceForm').addEventListener('submit', guarded(async (event) => {
  event.preventDefault();
  const json = Object.fromEntries(new FormData(event.target));
  localStorage.setItem('slice', JSON.stringify(json));
  keep(await run(`/models/${model.id}/slice`, { json }, 'Slicing'), 'slice');
}));

function drawSlice() {
  const s = model.slice;
  $('#sliceResult').hidden = !s;
  $('#btnSlice').textContent = s ? 'Slice again' : 'Slice';
  $('#btnSlice').className = `btn btn-lg w-100 ${s ? 'btn-quiet' : 'btn-primary'}`;
  resetSending();
  if (!s) return;
  facts('#sliceFacts', [
    ['For', s.profile_name], ['Copies', s.places?.length > 1 && s.places.length],
    ['Layers', `${s.layers} at ${s.layer_height} mm`], ['Print time', `about ${duration(s.print_time)}`],
    ['Resin', `${s.resin_ml.toFixed(1)} ml`], ['File size', fileSize(s.file_size)],
  ]);
  $('#downloadGoo').href = `${API}/models/${model.id}/file/print.goo?download=1`;
  const slider = $('#layerSlider');
  slider.max = s.layers;
  slider.value = Math.ceil(s.layers / 2);
  drawProfile(s);
}

/** Split the stage: the model cut open on the left, the layer itself on the right. */
function showLayers(on) {
  stopPlaying();
  $('#layers').hidden = !on;
  $('#stage').classList.toggle('split', on);
  placeCopies();
  if (on) showLayer(); else viewer?.setCut(null);
}

function placeCopies() {
  viewer?.setCopies($('#layers').hidden ? [[0, 0]] : model?.slice?.places ?? [[0, 0]]);
  const { layers } = model?.slice ?? {};
  const n = Number($('#layerSlider').value);
  viewer?.setCut($('#layers').hidden || n >= layers ? null : n * model.slice.layer_height);
}

/** How much every layer lights up, drawn beside the slider like the outline of the print. */
function drawProfile({ areas = [], layers, largest_mm2: largest }) {
  const at = (n) => (100 - ((n - 1) / Math.max(1, layers - 1)) * 100).toFixed(2);
  const points = areas.map(([n, area]) => `${(100 - (area / largest) * 100).toFixed(1)},${at(n)}`);
  $('#layerProfile path').setAttribute('d', points.length ? `M100,100L${points.join('L')}L100,0Z` : '');
}

/** Seconds of light for layer n: long at the plate, fading to normal over a few layers. */
function exposureOf(n, s) {
  const step = n - s.bottom_layers;
  if (step <= 0) return s.bottom_exposure;
  if (step > s.transition_layers) return s.exposure;
  return s.bottom_exposure + ((s.exposure - s.bottom_exposure) * step) / (s.transition_layers + 1);
}

function areaOf(n, areas) {
  const after = areas.findIndex(([layer]) => layer >= n);
  if (after <= 0) return areas[Math.max(0, after)][1];
  const [[n0, a0], [n1, a1]] = [areas[after - 1], areas[after]];
  return a0 + ((a1 - a0) * (n - n0)) / (n1 - n0);
}

let zoom = 'model';

function showLayer() {
  const s = model.slice;
  const n = Number($('#layerSlider').value);
  const height = n * s.layer_height;
  $('#layerLabel').textContent = `Layer ${n} of ${s.layers}, ${height.toFixed(2)} mm`;
  if (s.settings) {
    $('#layerLight').textContent = `${Number(exposureOf(n, s.settings).toFixed(1))} s of light on ${Math.round(areaOf(n, s.areas)).toLocaleString()} mm²`;
  }
  viewer?.setCut(n >= s.layers ? null : height);
  loadLayer(`${API}/models/${model.id}/layer/${n - 1}.png?${zoom === 'plate' ? 'plate=1&' : ''}t=${s.made ?? 0}`);
}

/** Load one picture at a time and always finish on the latest, so dragging feels live without piling up. */
let wantedLayer;
let loadingLayer = false;
async function loadLayer(url) {
  wantedLayer = url;
  if (loadingLayer) return;
  loadingLayer = true;
  let shown;
  while (shown !== wantedLayer) {
    shown = wantedLayer;
    const next = el('img', { id: 'layerImage', src: shown, alt: `${$('#layerLabel').textContent}: the lit area` });
    try {
      await next.decode(); // eslint-disable-line no-await-in-loop
      $('#layerImage').replaceWith(next);
    } catch { /* the model was deleted or sliced again meanwhile */ }
  }
  loadingLayer = false;
}

$('#layerSlider').addEventListener('input', () => { stopPlaying(); showLayer(); });
$('#layerProfile').addEventListener('click', ({ offsetY, currentTarget }) => {
  stopPlaying();
  const { layers } = model.slice;
  $('#layerSlider').value = Math.round((1 - offsetY / currentTarget.clientHeight) * (layers - 1)) + 1;
  showLayer();
});
$$('[data-zoom]').forEach((button) => button.addEventListener('click', () => {
  zoom = button.dataset.zoom;
  $$('[data-zoom]').forEach((b) => b.setAttribute('aria-pressed', b === button));
  showLayer();
}));

// Play the print from the plate up, in about eight seconds.
let playing = null;
function stopPlaying() {
  clearInterval(playing);
  playing = null;
  $('#btnPlay').replaceChildren(icon('play-fill'), ' Play');
}
$('#btnPlay').addEventListener('click', () => {
  if (playing) { stopPlaying(); return; }
  const slider = $('#layerSlider');
  const { layers } = model.slice;
  if (Number(slider.value) >= layers) slider.value = 1;
  $('#btnPlay').replaceChildren(icon('pause-fill'), ' Pause');
  playing = setInterval(() => {
    slider.value = Number(slider.value) + Math.max(1, Math.round(layers / 160));
    showLayer();
    if (Number(slider.value) >= layers) stopPlaying();
  }, 50);
});

// ── 4. Print ────────────────────────────────────────────────

let sent = null; // {printer, filename} once the file is on a printer

const loadPrinters = guarded(async () => {
  printers = await api('/api/printer/list');
  const online = Object.entries(printers).filter(([, p]) => p.status === 'connected');
  const select = $('#printer');
  const before = select.value || localStorage.getItem('printer');
  select.replaceChildren(...online.map(([id, p]) => el('option', { value: id, selected: id === before }, p.name)));
  $('#sendForm').hidden = !online.length;
  $('#noPrinters').hidden = online.length > 0;
});

function resetSending() {
  sent = null;
  $('#sending').hidden = true;
  $('#sent').hidden = true;
  $('#btnSend').className = 'btn btn-primary btn-lg w-100';
}

$('#printer').addEventListener('change', resetSending);

$('#sendForm').addEventListener('submit', guarded(async (event) => {
  event.preventDefault();
  const printer = $('#printer').value;
  const sending = model.id;
  resetSending();
  $('#btnSend').disabled = true;
  try {
    const { task_id: task, filename } = await api(`${API}/models/${model.id}/send`, { method: 'POST', json: { printer_id: printer } });
    $('#sending').hidden = false;
    $('#sendingText').textContent = `Sending to ${printers[printer].name}`;
    let state;
    do {
      await wait(400);
      state = await api(`${API}/uploads/${task}`);
      $('#sendingBar').style.width = `${state.progress}%`;
      if (state.status === 'checking') $('#sendingText').textContent = `${printers[printer].name} is checking the file`;
    } while (!['complete', 'error', 'cancelled'].includes(state.status));
    if (model?.id !== sending) return;
    if (state.status !== 'complete') throw new Error(state.message);
    sent = { printer, filename };
    $('#sending').hidden = true;
    $('#sentText').textContent = `${filename} is on ${printers[printer].name}.`;
    $('#sent').hidden = false;
    $('#btnSend').className = 'btn btn-quiet btn-lg w-100';
  } finally {
    $('#btnSend').disabled = false;
    if (!sent) $('#sending').hidden = true;
  }
}));

$('#btnPrint').addEventListener('click', guarded(async () => {
  const { name } = printers[sent.printer];
  if (!await confirmAction({
    title: `Start printing on ${name}?`,
    text: `Check that the build plate is clean and empty, and that the vat holds at least ${Math.ceil(model.slice.resin_ml * 1.2)} ml of resin.`,
    action: 'Start printing',
  })) return;
  const button = $('#btnPrint');
  button.disabled = true;
  try {
    await api(`${API}/print`, { method: 'POST', json: { printer_id: sent.printer, filename: sent.filename } });
    localStorage.setItem('printer', sent.printer);
    $('#sentText').replaceChildren(`${name} is printing. `, el('a', { href: '/' }, 'Follow the print'));
    toast(`Printing on ${name}`, 'success');
  } finally { button.disabled = false; }
}));

// ── Start ───────────────────────────────────────────────────

guarded(async () => {
  try {
    const { Viewer } = await import('./viewer3d.js');
    viewer = new Viewer($('#viewer'));
  } catch (error) {
    console.warn('3D view unavailable:', error);
    $('.stage-tools').hidden = true;
    $('#stageHint').textContent = 'This browser cannot show 3D. Models appear as pictures instead.';
  }
  [status, models, printers] = await Promise.all([api(`${API}/status`), api(`${API}/models`), api('/api/printer/list')]);
  restoreSettings();
  drawMakers();
  drawEngine();
  drawSites();
  drawLibrary();
  go('get');
  const linked = models.find((m) => m.id === location.hash.slice(1));
  if (linked) await open(linked, linked.slice ? 'slice' : 'prepare');
  document.body.dataset.ready = 'true';
})();
