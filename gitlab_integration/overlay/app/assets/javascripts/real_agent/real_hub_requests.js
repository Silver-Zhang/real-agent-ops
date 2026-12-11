// Retain a lost send receipt across tabs without retaining the message or files.
async function storageKey(scope, fields) {
  const fingerprint = await window.crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(JSON.stringify(fields)),
  );
  return `real-hub:${window.gon?.current_user_id}:${scope}:${new Uint8Array(fingerprint).join('.')}`;
}

function withRequestLock(key, handle) {
  return window.navigator?.locks ? window.navigator.locks.request(key, handle) : handle();
}

function savedId(key) {
  const existing = window.localStorage.getItem(key);
  return existing?.startsWith('{') ? JSON.parse(existing).id : existing;
}

export async function pendingRequest(scope, fields) {
  const key = await storageKey(scope, fields);
  const tabKey = `${key}:tab`;
  const id = await withRequestLock(key, () => {
    const proposed = window.crypto.randomUUID();
    try {
      const existingTab = window.sessionStorage.getItem(tabKey);
      if (existingTab) return existingTab;
      const existing = savedId(key);
      if (!existing) window.localStorage.setItem(key, proposed);
      window.sessionStorage.setItem(tabKey, existing || proposed);
      return existing || proposed;
    } catch {
      // The active request can still use its UUID if browser storage is blocked.
    }
    return proposed;
  });
  return {
    id,
    clear() {
      return withRequestLock(key, () => {
        try {
          if (savedId(key) === id) window.localStorage.removeItem(key);
          if (window.sessionStorage.getItem(tabKey) === id) window.sessionStorage.removeItem(tabKey);
        } catch {
          // Storage may be unavailable in a restricted browsing context.
        }
      });
    },
  };
}

export async function discussionAdmission(origin) {
  const key = await storageKey('admission', origin);
  return {
    read() {
      try {
        return Object.keys(window.localStorage)
          .filter((entry) => entry.startsWith(`${key}:`))
          .map((entry) => JSON.parse(window.localStorage.getItem(entry)))
          .filter((note) => Number.isSafeInteger(note?.id) && Number.isFinite(note?.sent))
          .sort((a, b) => a.id - b.id);
      } catch {
        return [];
      }
    },
    save(note) {
      try {
        window.localStorage.setItem(`${key}:${note.id}`, JSON.stringify(note));
      } catch {
        // Admission is still displayed in the active tab.
      }
    },
    clear(id) {
      try {
        window.localStorage.removeItem(`${key}:${id}`);
      } catch {
        // Admission is still cleared in the active tab.
      }
    },
  };
}
