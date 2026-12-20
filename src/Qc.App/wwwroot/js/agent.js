// The chat's settings and small page helpers. The Anthropic API key is kept in localStorage only (this browser, this
// site), never in the address, a cookie or the page, and it is only ever sent to api.anthropic.com.
window.qcAgent = {
  load: () => {
    const read = key => { try { return localStorage.getItem(key); } catch (e) { return null; } };
    return { key: read('contraqctor-qc.agent.key'), model: read('contraqctor-qc.agent.model') };
  },
  save: (key, model) => {
    try {
      localStorage.setItem('contraqctor-qc.agent.model', model);
      if (key) localStorage.setItem('contraqctor-qc.agent.key', key);
      else localStorage.removeItem('contraqctor-qc.agent.key');
    } catch (e) { /* storage blocked: the key stays in memory for this visit */ }
  },
  forget: () => {
    try { localStorage.removeItem('contraqctor-qc.agent.key'); } catch (e) { }
  },
  // follows the conversation unless the user scrolled up to read
  scrollBottom: id => {
    const el = document.getElementById(id);
    if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 120) el.scrollTop = el.scrollHeight;
  },
};
