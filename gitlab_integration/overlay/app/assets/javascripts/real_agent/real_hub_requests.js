// Retain a lost send receipt across reload without retaining the message or files.
export async function pendingRequest(scope, fields) {
  const fingerprint = await window.crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(JSON.stringify(fields)),
  );
  const key = `real-hub:${window.gon?.current_user_id}:${scope}:${new Uint8Array(fingerprint).join('.')}`;
  let id = window.crypto.randomUUID();
  try {
    const existing = window.sessionStorage.getItem(key);
    if (existing) id = existing;
    else window.sessionStorage.setItem(key, id);
  } catch {
    // The active request can still use its UUID if browser storage is blocked.
  }
  return {
    id,
    clear() {
      try {
        window.sessionStorage.removeItem(key);
      } catch {
        // Storage may be unavailable in a restricted browsing context.
      }
    },
  };
}
