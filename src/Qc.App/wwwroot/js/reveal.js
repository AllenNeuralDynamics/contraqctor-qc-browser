// Scrolls the highlighted result of the session page (?key=) into view, below the sticky header.
window.qcReveal = () => {
  const card = document.querySelector('.result.hl');
  if (card) card.scrollIntoView({ block: 'start' });
};
