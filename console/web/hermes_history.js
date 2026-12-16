// Opaque handle for Windows Console context and VM confirmations. The
// official Webapp keeps chat and voice history in its own profile.
function loadThread() {
  const key = 'windows-console.hermes.thread';
  try {
    const saved = localStorage.getItem(key);
    if (/^[a-f0-9]{32}$/.test(saved)) return saved;
    const id = crypto.randomUUID().replaceAll('-', '');
    localStorage.setItem(key, id);
    return id;
  } catch {
    return crypto.randomUUID().replaceAll('-', '');
  }
}

export const threadId = loadThread();
