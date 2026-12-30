// Older gateways advertised an enabled tool with a byte limit and no
// direction fields. Once either field is present, only explicit true grants it.
function directions(capability, first, second) {
  if (!capability || typeof capability !== 'object' || Array.isArray(capability) ||
      !Number.isSafeInteger(capability.max_bytes) || capability.max_bytes <= 0) return null;
  const legacy = !(first in capability || second in capability);
  const a = legacy || capability[first] === true;
  const b = legacy || capability[second] === true;
  return a || b ? {...capability, [first]: a, [second]: b} : null;
}

export function normalizeTransferCapabilities(session) {
  const clipboard = directions(session.clipboard, 'send', 'receive');
  const files = directions(session.files, 'upload', 'download');
  return {...session, clipboard, files, file_reveal: files?.upload === true && session.file_reveal === true};
}
