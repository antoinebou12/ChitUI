/** Account page: copy the assistant settings. */
import { $, $$, toast } from './ui.js';

for (const button of $$('[data-copy]')) {
  button.addEventListener('click', async () => {
    const box = $(`#${button.dataset.copy}`);
    try {
      await navigator.clipboard.writeText(box.textContent);
      toast('Copied', 'success');
    } catch {
      // Browsers only allow this on https or localhost: select the text so Ctrl+C works.
      getSelection().selectAllChildren(box);
      toast('Press Ctrl+C to copy the selected text');
    }
  });
}

for (const time of $$('[data-time]')) {
  time.textContent = new Date(time.dataset.time * 1000).toLocaleDateString([], { day: 'numeric', month: 'long', year: 'numeric' });
}
