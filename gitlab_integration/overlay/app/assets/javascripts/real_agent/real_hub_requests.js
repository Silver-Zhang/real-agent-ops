// Retain a lost send receipt across tabs without retaining the message or files.
async function storageKey(scope, fields) {
  const fingerprint = await window.crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(JSON.stringify(fields)),
  );
  return `real-hub:${window.gon?.current_user_id}:${scope}:${new Uint8Array(fingerprint).join('.')}`;
}

export async function pendingRequest(scope, fields) {
  const key = await storageKey(scope, fields);
  let id = window.crypto.randomUUID();
  try {
    const existing = window.localStorage.getItem(key);
    if (existing) {
      // Earlier candidates stored this UUID with an expiry. Preserve it too.
      id = existing.startsWith('{') ? JSON.parse(existing).id : existing;
    } else {
      window.localStorage.setItem(key, id);
    }
  } catch {
    // The active request can still use its UUID if browser storage is blocked.
  }
  return {
    id,
    clear() {
      try {
        window.localStorage.removeItem(key);
      } catch {
        // Storage may be unavailable in a restricted browsing context.
      }
    },
  };
}

export async function discussionAdmission(origin) {
  const key = await storageKey('admission', origin);
  return {
    read() {
      try {
        return JSON.parse(window.localStorage.getItem(key));
      } catch {
        return null;
      }
    },
    save(note) {
      try {
        if (note) window.localStorage.setItem(key, JSON.stringify(note));
        else window.localStorage.removeItem(key);
      } catch {
        // Admission is still displayed in the active tab.
      }
    },
  };
}
