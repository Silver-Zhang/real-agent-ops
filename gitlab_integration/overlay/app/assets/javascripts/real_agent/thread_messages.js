import { s__ } from '~/locale';

const SHORT_MESSAGE_LIMIT = 120;

const STATES = {
  queued: s__('RealAgent|Queued'),
  running: s__('RealAgent|Running'),
  paused: s__('RealAgent|Paused'),
  sending: s__('RealAgent|Posting reply'),
  replied: s__('RealAgent|Completed'),
  failed: s__('RealAgent|Failed'),
  canceled: s__('RealAgent|Stopped'),
  needs_review: s__('RealAgent|Needs review'),
};

export const isActive = ({ state }) => ['queued', 'running', 'sending', 'paused'].includes(state);

export function isShortMessage(text) {
  const message = text.trim();
  return message.length > 0 && message.length <= SHORT_MESSAGE_LIMIT && !message.includes('\n');
}

export function isPausing(task) {
  return task.state === 'running' && task.events?.some(({ stage }) => stage === 'pause_requested');
}

export function statusLabel(task) {
  if (task.state === 'running') {
    if (task.events?.some(({ stage }) => stage === 'stop_requested')) {
      return s__('RealAgent|Stopping');
    }
    if (isPausing(task)) return s__('RealAgent|Pausing');

    const stage = task.events?.findLast(
      (event) =>
        !['agent_update', 'agent_message', 'execution_route', 'context_usage'].includes(
          event.stage,
        ),
    )?.stage;
    if (stage === 'waiting_retry') return s__('RealAgent|Waiting to retry');
  }
  return STATES[task.state] || s__('RealAgent|Unknown status');
}

export function threadMessages(notes, tasks) {
  const byReply = new Map(
    tasks.filter((task) => task.reply_note_id).map((task) => [task.reply_note_id, task]),
  );
  const byOrigin = new Map(tasks.map((task) => [task.note_id, task]));
  const visible = new Set(notes.map(({ id }) => id));
  const updatesBefore = Array.from({ length: notes.length + 1 }, () => []);

  const messages = notes.map((note, noteIndex) => {
    const rows = [{ key: `note:${note.id}`, note, task: byReply.get(note.id) }];
    const task = byOrigin.get(note.id);
    if (!task) return rows;

    if (!visible.has(task.reply_note_id)) {
      rows.push({ key: `task:${task.note_id}`, task });
    }
    const occurrences = new Map();
    task.events?.forEach((update) => {
      if (update.stage !== 'agent_message' || !update.message) return;

      const at = Date.parse(update.at);
      const nextNote = Number.isFinite(at)
        ? notes.findIndex(
            (next, index) =>
              index > noteIndex &&
              (next.id === task.reply_note_id || Date.parse(next.created_at) > at),
          )
        : noteIndex + 1;
      const occurrence = occurrences.get(update.at) || 0;
      occurrences.set(update.at, occurrence + 1);
      updatesBefore[nextNote === -1 ? notes.length : nextNote].push({
        key: `update:${task.note_id}:${update.at}:${occurrence}`,
        update,
      });
    });
    return rows;
  });

  const updatesAt = (index) =>
    updatesBefore[index].sort(
      (a, b) => (Date.parse(a.update.at) || 0) - (Date.parse(b.update.at) || 0),
    );
  return [
    ...messages.flatMap((rows, index) => [...updatesAt(index), ...rows]),
    ...updatesAt(notes.length),
  ];
}
