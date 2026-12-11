<script>
import { GlAlert, GlButton, GlFormTextarea, GlLoadingIcon } from '@gitlab/ui';
import axios from '~/lib/utils/axios_utils';
import { __ } from '~/locale';
import ThreadNoteBody from './thread_note_body.vue';

export default {
  name: 'RealHubDiscussion',
  components: { GlAlert, GlButton, GlFormTextarea, GlLoadingIcon, ThreadNoteBody },
  props: {
    apiUrl: { type: String, required: true },
    homeUrl: { type: String, required: true },
    origin: { type: String, required: true },
  },
  data() {
    return { thread: null, tasks: {}, canReply: false, error: '', body: '', sending: false, pending: null, timer: null, closed: false };
  },
  mounted() {
    this.refresh();
  },
  beforeDestroy() {
    this.closed = true;
    clearTimeout(this.timer);
  },
  methods: {
    async refresh() {
      clearTimeout(this.timer);
      try {
        const { data } = await axios.post(this.apiUrl, { operation: 'thread', origin: this.origin });
        this.thread = data.thread;
        this.tasks = Object.fromEntries(data.tasks.map((task) => [task.note_id, task.state]));
        this.canReply = data.can_reply;
      } catch (error) {
        this.thread = null;
        this.tasks = {};
        this.canReply = false;
        this.error = __('This GitLab discussion could not be loaded.');
      } finally {
        if (!this.closed) this.timer = setTimeout(() => this.refresh(), 4000);
      }
    },
    async send() {
      const body = this.body.trim();
      if (this.sending || !this.canReply || !body) return;
      if (body !== this.pending?.body) this.pending = { body, id: crypto.randomUUID() };

      this.sending = true;
      this.error = '';
      try {
        await axios.post(this.apiUrl, { operation: 'followup', origin: this.origin, body, request_id: this.pending.id });
        this.pending = null;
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
