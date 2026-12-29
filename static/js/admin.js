/** Admin page: people, server status and the log. */
import { $, $$, api, confirmAction, duration, toast } from './ui.js';

// Each dialog is shared by every person in the list; fill in who it is about when it opens.
$$('#resetPasswordModal, #deleteUserModal').forEach((modal) => {
  modal.addEventListener('show.bs.modal', ({ relatedTarget }) => {
    $('.js-username', modal).textContent = relatedTarget.dataset.username;
    $('form', modal).action = relatedTarget.dataset.action;
  });
});

async function refreshStatus() {
  try {
    const { uptime, printers } = await api('/api/health');
    $('#uptime').textContent = duration(uptime);
    $('#connectedPrinters').textContent = printers;
  } catch (error) {
    $('#uptime').textContent = error.message;
    $('#connectedPrinters').textContent = 'Unknown';
  }
}

async function refreshLogs() {
  const box = $('#logContent');
  const level = $('#logLevel').value;
  try {
    const { lines } = await api('/api/logs');
    const wanted = level === 'all' ? lines : lines.filter((line) => line.toLowerCase().includes(`| ${level}`));
    box.textContent = wanted.join('') || 'Nothing here.';
    box.scrollTop = box.scrollHeight;
  } catch (error) { box.textContent = error.message; }
}

$('#refreshLogs').addEventListener('click', refreshLogs);
$('#logLevel').addEventListener('change', refreshLogs);

$('#restartServer').addEventListener('click', async () => {
  if (!await confirmAction({
    title: 'Restart ChitUI?',
    text: 'Uploads and model generation in progress are lost. Printers keep printing.', action: 'Restart ChitUI',
  })) return;
  try {
    await api('/admin/restart', { method: 'POST' });
    toast('Restarting. Reload this page in a few seconds.');
  } catch (error) { toast(error.message, 'error'); }
});

// ── Messages about prints ───────────────────────────────────

function showAddress({ address }) {
  $('#notifyTo').textContent = address;
  $('#notifyState').hidden = !address;
}

async function notifyWith(url, done) {
  try {
    showAddress(await api('/api/notifications', { method: 'PUT', json: { url } }));
    $('#notifyForm').reset();
    toast(done, 'success');
  } catch (error) { toast(error.message, 'error'); }
}

$('#notifyForm').addEventListener('submit', (event) => {
  event.preventDefault();
  const url = $('#notifyUrl').value.trim();
  if (url) notifyWith(url, 'Address saved');
});
$('#notifyStop').addEventListener('click', () => notifyWith('', 'Messages stopped'));
$('#notifyTest').addEventListener('click', async ({ target }) => {
  target.disabled = true;
  try {
    await api('/api/notifications/test', { method: 'POST' });
    toast('Test message sent', 'success');
  } catch (error) { toast(error.message, 'error'); } finally { target.disabled = false; }
});
api('/api/notifications').then(showAddress).catch(() => {});

refreshStatus();
refreshLogs();
setInterval(refreshStatus, 30_000);
