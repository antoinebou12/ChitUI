/** Small helpers shared by every page. */

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

/**
 * Build an element. Text always goes in as text, so names coming from printers
 * and model sites can never be read as HTML.
 */
export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key === 'on') Object.entries(value).forEach(([event, fn]) => node.addEventListener(event, fn));
    else if (key === 'data') Object.assign(node.dataset, value);
    else if (key in node && key !== 'list' && key !== 'form') node[key] = value;
    else node.setAttribute(key, value === true ? '' : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

export const icon = (name) => el('i', { class: `bi bi-${name}`, 'aria-hidden': 'true' });

/** Only ever link out to real web pages. */
export const safeUrl = (url) => (/^https:\/\//i.test(url ?? '') ? url : null);

/** Call the server. Resolves to `data`, or throws an Error with a message fit to show. */
export async function api(path, { method = 'GET', json, form } = {}) {
  let reply;
  try {
    reply = await fetch(path, {
      method,
      headers: json === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: json === undefined ? form : JSON.stringify(json),
    });
  } catch {
    throw new Error('ChitUI is not responding. Check that it is still running.');
  }
  if (reply.redirected && reply.url.includes('/auth/login')) {
    location.href = `/auth/login?next=${encodeURIComponent(location.pathname)}`;
    return new Promise(() => {}); // the page is leaving
  }
  const body = await reply.json().catch(() => null);
  if (!reply.ok || !body?.success) {
    const error = body?.error;
    const message = typeof error === 'string' ? error
      : typeof error?.message === 'string' ? error.message
        : error?.message ? Object.values(error.message).flat().join(' ') : null;
    throw new Error(message ?? (reply.status === 413 ? 'That file is too large.' : `The server returned an error (${reply.status}).`));
  }
  return body.data;
}

export function toast(message, kind = 'info') {
  const node = el('div', { class: `toast-line toast-${kind}` },
    el('span', {}, message),
    el('button', { type: 'button', class: 'icon-button', 'aria-label': 'Dismiss', on: { click: () => node.remove() } }, icon('x-lg')));
  $('#toasts').append(node);
  setTimeout(() => node.remove(), kind === 'error' ? 9000 : 4500);
}

/**
 * Ask before doing something that is hard to undo. Resolves to true or false,
 * or to the text typed in when `input` gives a starting value.
 */
export function confirmAction({ title, text = '', action, danger = false, input = null }) {
  const dialog = $('#confirmDialog');
  $('#confirmTitle').textContent = title;
  $('#confirmText').textContent = text;
  const button = $('#confirmButton');
  button.textContent = action;
  button.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`;
  const field = $('#confirmInput');
  field.hidden = input === null;
  field.value = input ?? '';
  dialog.returnValue = 'cancel';
  dialog.showModal();
  if (input !== null) field.select();
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      const agreed = dialog.returnValue === 'ok';
      resolve(agreed && input !== null ? field.value.trim() : agreed);
    }, { once: true });
  });
}

/** Let files be dropped anywhere on the page. */
export function acceptDrops(text, take) {
  const veil = $('#dropAnywhere');
  veil.textContent = text;
  let depth = 0; // enter and leave also fire for every element passed on the way
  const on = (event, react) => document.addEventListener(event, (e) => { if (e.dataTransfer?.types.includes('Files')) react(e); });
  on('dragenter', () => { depth += 1; veil.hidden = false; });
  on('dragleave', () => { depth -= 1; veil.hidden = depth > 0; });
  on('dragover', (e) => e.preventDefault());
  on('drop', (e) => {
    e.preventDefault();
    depth = 0;
    veil.hidden = true;
    if (e.dataTransfer.files.length) take(e.dataTransfer.files[0]);
  });
}

export function duration(seconds) {
  if (!seconds) return 'Unknown';
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.round((seconds % 3600) / 60);
  return hours ? `${hours} h ${minutes} min` : `${Math.max(1, minutes)} min`;
}

export function fileSize(bytes) {
  if (!bytes) return null;
  const units = ['B', 'KB', 'MB', 'GB'];
  const step = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** step).toFixed(step > 1 ? 1 : 0)} ${units[step]}`;
}
