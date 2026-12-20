// The session search (FilterBar): while its list is open, the up and down arrows move through the options, so they must
// not also move the caret to the start or end of the text. Blazor cannot prevent the default for some keys only.
document.addEventListener('keydown', e => {
  const box = e.target;
  if (!(box instanceof HTMLElement) || box.id !== 'session-search') return;
  if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && box.getAttribute('aria-expanded') === 'true') e.preventDefault();
}, true);

// Scrolls an element (the active option of a list) into view, as little as needed.
window.qcScrollIntoView = id => {
  const element = document.getElementById(id);
  if (element) element.scrollIntoView({ block: 'nearest' });
};
