// The chat's settings and small page helpers. The Anthropic API key is kept in sessionStorage (this tab, until it is
// closed) unless the user ticks "Remember on this device", which keeps it in localStorage instead. Storage is shared
// by every page on this origin (all of allenneuraldynamics.github.io), which is why remembering is opt-in. The key is
// never put in the address, a cookie or the page, and it is only ever sent to api.anthropic.com.
window.qcAgent = (() => {
  const KEY = 'contraqctor-qc.agent.key', MODEL = 'contraqctor-qc.agent.model';
  const read = (store, name) => { try { return store.getItem(name); } catch (e) { return null; } };
  const remove = (store, name) => { try { store.removeItem(name); } catch (e) { } };
  const forget = () => { remove(sessionStorage, KEY); remove(localStorage, KEY); };
  return {
    load: () => {
      const remembered = read(localStorage, KEY);
      return { key: read(sessionStorage, KEY) ?? remembered, model: read(localStorage, MODEL), remember: remembered !== null };
    },
    save: (key, model, remember) => {
      try { localStorage.setItem(MODEL, model); } catch (e) { }
      forget();
      if (!key) return;
      try { (remember ? localStorage : sessionStorage).setItem(KEY, key); }
      catch (e) { /* storage blocked: the key stays in memory for this visit */ }
    },
    forget,
    // follows the conversation unless the user scrolled up to read
    scrollBottom: id => {
      const el = document.getElementById(id);
      if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 120) el.scrollTop = el.scrollHeight;
    },
  };
})();
