<script>
import { GlAlert, GlButton, GlFormTextarea, GlLoadingIcon } from '@gitlab/ui';
import axios from '~/lib/utils/axios_utils';
import { __ } from '~/locale';
import { discussionAdmission, pendingRequest } from './real_hub_requests';
import ThreadNoteBody from './thread_note_body.vue';

const TERMINAL = new Set(['replied', 'failed', 'needs_review', 'canceled', 'simulated']);

export default {
  name: 'RealHubDiscussion',
  components: { GlAlert, GlButton, GlFormTextarea, GlLoadingIcon, ThreadNoteBody },
  props: {
    apiUrl: { type: String, required: true },
    homeUrl: { type: String, required: true },
    origin: { type: String, required: true },
  },
  data() {
    return { thread: null, tasks: {}, canReply: false, error: '', body: '', sending: false, pendingNotes: [],
      waitingForAdmission: false, unconfirmed: false, admission: null, timer: null, closed: false };
  },
  async mounted() {
    this.admission = await discussionAdmission(this.origin);
    const tracked = this.admission.read();
    this.pendingNotes = tracked.filter(({ state }) => !TERMINAL.has(state));
    this.tasks = Object.fromEntries(tracked.filter(({ state }) => TERMINAL.has(state)).map(({ id, state }) => [id, state]));
    if (!this.closed) this.refresh();
  },
  beforeDestroy() {
    this.closed = true;
    clearTimeout(this.timer);
  },
  methods: {
    async refresh() {
      clearTimeout(this.timer);
      const loadError = __('This GitLab discussion could not be loaded.');
      try {
        const tracked = this.pendingNotes.slice(0, 20).map(({ id }) => id);
        const { data } = await axios.post(this.apiUrl, { operation: 'thread', origin: this.origin, tracked });
        this.thread = data.thread;
        const completed = Object.entries(this.tasks).filter(([, state]) => TERMINAL.has(state));
        this.tasks = Object.fromEntries([...completed, ...data.tasks.map((task) => [task.note_id, task.state])]);
        this.canReply = data.can_reply;
        if (this.error === loadError) this.error = '';
        const settled = this.pendingNotes.filter(({ id }) => TERMINAL.has(this.tasks[id]));
        settled.forEach((note) => this.admission.save({ ...note, state: this.tasks[note.id] }));
        this.pendingNotes = this.pendingNotes.filter(({ id }) => !TERMINAL.has(this.tasks[id]));
        const waiting = this.pendingNotes.filter(({ id }) => !this.tasks[id]);
        this.waitingForAdmission = waiting.length > 0;
        this.unconfirmed = waiting.some(({ sent }) => Date.now() - sent > 45000);
      } catch (error) {
        this.thread = null;
        this.canReply = false;
        this.error = loadError;
      } finally {
        if (!this.closed) this.timer = setTimeout(() => this.refresh(), 4000);
      }
    },
    async send() {
      const body = this.body.trim();
      if (this.sending || !this.canReply || !body) return;
      this.sending = true;
      this.error = '';
      try {
        const fields = { origin: this.origin, body };
        const pending = await pendingRequest('discussion', fields);
        const { data } = await axios.post(this.apiUrl, { operation: 'followup', ...fields, request_id: pending.id });
        await pending.clear();
        const note = { id: data.note_id, sent: Date.now() };
        if (!this.pendingNotes.some(({ id }) => id === note.id)) this.pendingNotes.push(note);
        this.admission.save(note);
        this.waitingForAdmission = true;
        this.unconfirmed = false;
        this.body = '';
        await this.refresh();
      } catch (error) {
        this.error = __('The reply could not be confirmed. You can retry the same message.');
      } finally {
        this.sending = false;
      }
    },
  },
};
</script>

<template>
  <main class="gl-mx-auto gl-max-w-4xl gl-py-6">
    <a :href="homeUrl">Real Hub</a>
    <h1>{{ thread ? thread.title : __('GitLab discussion') }}</h1>
    <gl-alert v-if="error" variant="danger" @dismiss="error = ''">{{ error }}</gl-alert>
    <gl-loading-icon v-else-if="!thread" />
    <template v-if="thread">
      <a :href="thread.discussion_url">{{ __('Open original discussion') }}</a>
      <p v-if="waitingForAdmission" role="status">
        {{ unconfirmed ? __('Comment posted. Real Agent acceptance is unconfirmed.') : __('Comment posted. Waiting for Real Agent to accept the task.') }}
      </p>
      <section role="log" :aria-label="__('Discussion messages')">
        <article v-for="note in thread.notes" :key="note.id" class="gl-border-b gl-py-4">
          <strong>{{ note.author?.name }}</strong>
          <thread-note-body :html="note.html" />
          <p v-if="tasks[note.id]" class="gl-text-subtle">{{ tasks[note.id] }}</p>
        </article>
      </section>
      <form v-if="canReply" class="gl-mt-4" @submit.prevent="send">
        <label for="real-hub-followup">{{ __('Continue with Real Agent') }}</label>
        <gl-form-textarea id="real-hub-followup" v-model="body" rows="4" :disabled="sending" />
        <gl-button variant="confirm" type="submit" class="gl-mt-3" :loading="sending" :disabled="!body.trim() || sending">{{ __('Send') }}</gl-button>
      </form>
    </template>
  </main>
</template>
