// One tooltip for every matrix cell: hovering an element with data-tip shows its text in #cell-tip, next to it.
// Delegated on the document, so the thousands of cells need no handlers of their own.
(() => {
  let current = null;

  const hide = () => {
    const tip = document.getElementById('cell-tip');
    if (tip) tip.hidden = true;
    current = null;
  };

  document.addEventListener('mouseover', e => {
    const target = e.target instanceof Element ? e.target.closest('[data-tip]') : null;
    if (target === current) return;
    if (!target) return hide();
    const tip = document.getElementById('cell-tip');
    if (!tip) return;
    current = target;
    tip.textContent = target.getAttribute('data-tip');
    tip.hidden = false;
    const box = target.getBoundingClientRect();
    const width = tip.offsetWidth, height = tip.offsetHeight;
    let left = box.left + box.width / 2 - width / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - width - 8));
    let top = box.bottom + 6;
    if (top + height > window.innerHeight - 8) top = box.top - height - 6;
    tip.style.left = `${left}px`;
    tip.style.top = `${Math.max(8, top)}px`;
  });
  document.addEventListener('scroll', hide, true);
  window.addEventListener('blur', hide);
})();
