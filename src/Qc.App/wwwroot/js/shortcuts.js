// Ctrl+K (Cmd+K on a Mac) presses the header's "find session" button, which focuses the session search.
document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'k') {
    const button = document.getElementById('find-session');
    if (button) { e.preventDefault(); button.click(); }
  }
});
