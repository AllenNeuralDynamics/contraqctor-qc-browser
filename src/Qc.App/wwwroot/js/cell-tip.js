// One tooltip for every matrix cell: hovering an element with data-tip, or focusing something inside it (a cell's link,
// reached with the keyboard), shows its text in #cell-tip, next to it. Delegated on the document, so the thousands of
// cells need no handlers of their own.
(() => {
  let current = null;

  const hide = () => {
    const tip = document.getElementById('cell-tip');
    if (tip) tip.hidden = true;
    current = null;
  };

  const tipFor = node => node instanceof Element ? node.closest('[data-tip]') : null;

  const show = target => {
    if (target === current) return;
    if (!target) return hide();
    const tip = document.getElementById('cell-tip');
    if (!tip) return;
    current = target;
    tip.textContent = target.getAttribute('data-tip');
    tip.hidden = false;
    place(tip, target);
  };

  const place = (tip, target) => {
    const box = target.getBoundingClientRect();
    const width = tip.offsetWidth, height = tip.offsetHeight;
    let left = box.left + box.width / 2 - width / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - width - 8));
    let top = box.bottom + 6;
    if (top + height > window.innerHeight - 8) top = box.top - height - 6;
    tip.style.left = `${left}px`;
    tip.style.top = `${Math.max(8, top)}px`;
  };

  document.addEventListener('mouseover', e => show(tipFor(e.target)));
  document.addEventListener('focusin', e => show(tipFor(e.target)));
  document.addEventListener('focusout', e => {
    // focus leaving the tipped element (not just moving inside it) hides the tip
    if (current && !(e.relatedTarget instanceof Node && current.contains(e.relatedTarget))) hide();
  });
  // scrolling moves the tipped element: a tip that follows keyboard focus (focusing scrolls it into view) moves with
  // it, a hover tip goes
  document.addEventListener('scroll', () => {
    const tip = document.getElementById('cell-tip');
    if (tip && current && current.contains(document.activeElement)) place(tip, current);
    else hide();
  }, true);
  window.addEventListener('blur', hide);
})();
