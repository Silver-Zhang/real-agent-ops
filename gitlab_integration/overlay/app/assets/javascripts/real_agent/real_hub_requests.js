// Retain a lost send receipt across tabs without retaining the message or files.
const RECEIPT_AGE = 24 * 60 * 60 * 1000;

export async function pendingRequest(scope, fields) {
  const fingerprint = await window.crypto.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(JSON.stringify(fields)),
  );
  const key = `real-hub:${window.gon?.current_user_id}:${scope}:${new Uint8Array(fingerprint).join('.')}`;
  let id = window.crypto.randomUUID();
  try {
    const existing = JSON.parse(window.localStorage.getItem(key));
    if (existing?.expires > Date.now()) id = existing.id;
    else window.localStorage.setItem(key, JSON.stringify({ id, expires: Date.now() + RECEIPT_AGE }));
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
