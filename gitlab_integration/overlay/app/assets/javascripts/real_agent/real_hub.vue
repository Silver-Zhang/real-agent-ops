<script>
import { GlAlert, GlButton, GlFormSelect, GlFormTextarea, GlLoadingIcon } from '@gitlab/ui';
import axios from '~/lib/utils/axios_utils';
import { __ } from '~/locale';
import { pendingRequest } from './real_hub_requests';

const ACTIVE = ['queued', 'running', 'sending', 'paused'];
const STATES = {
  queued: __('Queued'),
  running: __('Running'),
  sending: __('Delivering'),
  replied: __('Completed'),
  paused: __('Paused'),
  failed: __('Failed'),
  needs_review: __('Needs review'),
  canceled: __('Canceled'),
};

export default {
  name: 'RealHub',
  components: { GlAlert, GlButton, GlFormSelect, GlFormTextarea, GlLoadingIcon },
  props: {
    apiUrl: { type: String, required: true },
    homeUrl: { type: String, required: true },
    projectId: { type: Number, required: false, default: null },
  },
  data() {
    return {
      project: this.projectId,
      projectOptions: [],
      contact: 'hub',
      conversation: null,
      conversations: [],
      beforeConversation: null,
      turns: [],
      earlierTurns: [],
      before: null,
      initialCursor: null,
      message: '',
      files: [],
      grants: [],
      error: '',
      loading: true,
      sending: false,
      timer: null,
      generation: 0,
      states: STATES,
      linkedDiscussion: '',
      contactOptions: [
        { value: 'hub', text: 'Real Hub' },
        { value: 'sub', text: 'Real Sub' },
        { value: 'agent', text: 'Real Agent' },
      ],
    };
  },
  computed: {
    messages() {
      return [...this.earlierTurns, ...this.turns];
    },
    running() {
      return this.messages.some((turn) => ACTIVE.includes(turn.state));
    },
    canSend() {
      return Boolean(this.project && this.message.trim() && !this.sending);
    },
  },
  async mounted() {
    try {
      await this.refreshList();
      const requested = Number(new URL(window.location.href).searchParams.get('conversation'));
      if (Number.isSafeInteger(requested) && requested > 0) {
        const item = this.conversations.find(({ id }) => id === requested) ||
          (await this.exchange('read', { conversation_id: requested })).conversation;
        if (!this.projectId || item.project_id === this.projectId) await this.open(item);
      }
    } catch (error) {
      this.showError(error);
    } finally {
      this.loading = false;
    }
  },
  beforeDestroy() {
    this.generation += 1;
    clearTimeout(this.timer);
  },
  methods: {
    async exchange(operation, fields = {}) {
      const { data } = await axios.post(this.apiUrl, { operation, ...fields });
      return data;
    },
    async refreshList() {
      const result = await this.exchange('list', this.projectId ? { project_id: this.projectId } : {});
      this.conversations = result.conversations;
      this.beforeConversation = result.next_before_conversation_id;
      this.projectOptions = result.projects.map(({ id, path }) => ({ value: id, text: path }));
      if (!this.project) this.project = result.projects[0]?.id ?? null;
    },
    async loadEarlierConversations() {
      const before = this.beforeConversation;
      try {
        const fields = { before };
        if (this.projectId) fields.project_id = this.projectId;
        const result = await this.exchange('list', fields);
        if (before !== this.beforeConversation) return;
        this.conversations = [...this.conversations, ...result.conversations];
        this.beforeConversation = result.next_before_conversation_id;
      } catch (error) {
        this.showError(error);
      }
    },
    syncLocation(id) {
      const location = new URL(window.location.href);
      if (id) location.searchParams.set('conversation', id);
      else location.searchParams.delete('conversation');
      window.history.replaceState(window.history.state, '', location);
    },
    openLinkedDiscussion() {
      const url = new URL(this.homeUrl, window.location.origin);
      url.searchParams.set('origin', this.linkedDiscussion.trim());
      window.location.assign(url.href);
    },
    newConversation() {
      clearTimeout(this.timer);
      this.generation += 1;
      this.conversation = null;
      this.turns = [];
      this.earlierTurns = [];
      this.before = null;
      this.initialCursor = null;
      this.message = '';
      this.files = [];
      this.grants = [];
      this.error = '';
      this.syncLocation(null);
    },
    async open({ id, project_id: project, contact }) {
      this.newConversation();
      this.conversation = id;
      this.project = project;
      this.contact = contact;
      this.syncLocation(id);
      await this.refresh();
    },
    async refresh() {
      const generation = this.generation;
      clearTimeout(this.timer);
      try {
        const data = await this.exchange('read', { conversation_id: this.conversation });
        if (generation !== this.generation) return;

        // A recent page can grow while it is being read. Preserve any already
        // loaded messages that move out of that page.
        const oldest = data.tasks.at(-1)?.note_id;
        const moved = this.turns.filter(({ note_id: id }) => id < oldest);
        this.earlierTurns = [...this.earlierTurns, ...moved];
        this.turns = data.tasks.slice().reverse();
        const tracked = this.earlierTurns.filter(({ state }) => ACTIVE.includes(state))
          .slice(0, 20).map(({ note_id: id }) => id);
        if (tracked.length) {
          const updated = await this.exchange('read', { conversation_id: this.conversation, tracked });
          if (generation !== this.generation) return;
          const byId = new Map(updated.tasks.map((task) => [task.note_id, task]));
          this.earlierTurns = this.earlierTurns.map((task) => byId.get(task.note_id) || task);
        }
        if (this.initialCursor === null) {
          this.before = data.next_before_note_id;
          this.initialCursor = data.next_before_note_id || 0;
        }
      } catch (error) {
        if (generation === this.generation) this.showError(error);
      } finally {
        if (generation === this.generation && this.running) {
          this.timer = setTimeout(() => this.refresh(), 2500);
        }
      }
    },
    async loadEarlier() {
      const generation = this.generation;
      try {
        const data = await this.exchange('read', { conversation_id: this.conversation, before: this.before });
        if (generation !== this.generation) return;

        const known = new Set(this.messages.map(({ note_id: id }) => id));
        this.earlierTurns = [...data.tasks.slice().reverse().filter(({ note_id: id }) => !known.has(id)), ...this.earlierTurns];
        this.before = data.next_before_note_id;
        if (this.running) await this.refresh();
      } catch (error) {
        this.showError(error);
      }
    },
    async attach(event) {
      const selected = [...event.target.files];
      event.target.value = '';
      if (selected.length > 3 || selected.reduce((size, file) => size + file.size, 0) > 12_000) {
        this.error = __('Choose up to three text files, totaling no more than 12 KB.');
        return;
      }
      try {
        this.files = await Promise.all(selected.map(async (file) => ({ name: file.name, text: await file.text() })));
      } catch (error) {
        this.showError(error);
      }
    },
    async send() {
      if (!this.canSend) return;

      const existing = this.conversation;
      const request = {
        project_id: this.project,
        conversation_id: existing,
        contact: this.contact,
        body: this.message.trim(),
        attachments: this.files,
        grants: this.grants,
      };
      this.sending = true;
      this.error = '';
      try {
        const pending = await pendingRequest('conversation', request);
        const result = await this.exchange('send', { ...request, request_id: pending.id });
        await pending.clear();
        this.message = '';
        this.files = [];
        this.grants = [];
        this.conversation = result.conversation_id;
        this.syncLocation(this.conversation);
        await this.refresh();
        await this.refreshList();
      } catch (error) {
        this.showError(error);
      } finally {
        this.sending = false;
      }
    },
    async act(action, turn) {
      try {
        const fields = { action, conversation_id: this.conversation, note_id: turn.note_id };
        if (action === 'retry') fields.expected_attempt = turn.attempts;
        await this.exchange('act', fields);
        await this.refresh();
      } catch (error) {
        this.showError(error);
      }
    },
    outputUrl(output) {
      const relativeRoot = window.gon?.relative_url_root || '';
      const project = this.projectOptions.find(({ value }) => value === this.project)?.text;
      if (!project || !['mr', 'issue'].includes(output.kind) || !Number.isSafeInteger(output.iid)) return null;

      return `${relativeRoot}/${project}/-/${output.kind === 'mr' ? 'merge_requests' : 'issues'}/${output.iid}`;
    },
    showError(error) {
      if (error?.response?.status === 404) this.error = __('This workspace is no longer available to you.');
      else if (error?.response?.status === 409) this.error = __('The task state has changed. Refresh and try again.');
      else this.error = __('Real Hub could not complete the request. Try again.');
    },
  },
};
</script>

<template>
  <div class="gl-mx-auto gl-max-w-6xl gl-py-6">
    <h1 class="gl-mt-0">Real Hub</h1>
    <gl-loading-icon v-if="loading" size="lg" />
    <div v-else class="gl-flex gl-flex-col gl-gap-5 md:gl-flex-row">
      <aside class="gl-w-full gl-shrink-0 md:gl-w-1/4" :aria-label="__('Conversations')">
        <gl-button class="gl-mb-4 gl-w-full" :disabled="sending" @click="newConversation">
          {{ __('New conversation') }}
        </gl-button>
        <ul class="gl-list-none gl-p-0">
          <li v-for="item in conversations" :key="item.id" class="gl-mb-2">
            <gl-button
              class="gl-w-full gl-justify-start"
              :selected="item.id === conversation"
              :disabled="sending"
              @click="open(item)"
            >
              <span class="gl-block gl-truncate">{{ item.title }}</span>
            </gl-button>
          </li>
        </ul>
        <gl-button v-if="beforeConversation" size="small" @click="loadEarlierConversations">
          {{ __('Load earlier conversations') }}
        </gl-button>
        <form class="gl-mt-5" @submit.prevent="openLinkedDiscussion">
          <label for="real-hub-discussion">{{ __('Open a GitLab discussion') }}</label>
          <input id="real-hub-discussion" v-model="linkedDiscussion" class="form-control gl-mb-2" :placeholder="__('Link to an issue or merge request comment')" />
          <gl-button type="submit" size="small" :disabled="!linkedDiscussion.trim()">{{ __('Open') }}</gl-button>
        </form>
      </aside>
      <main class="gl-min-w-0 gl-flex-1" :aria-label="__('Task conversation')">
        <gl-alert v-if="error" variant="danger" class="gl-mb-4" @dismiss="error = ''">{{ error }}</gl-alert>
        <div class="gl-mb-4 gl-flex gl-gap-4">
          <label class="gl-flex-1">
            {{ __('Project') }}
            <gl-form-select v-model="project" :options="projectOptions" :disabled="Boolean(conversation) || sending || Boolean(projectId)" />
          </label>
          <label class="gl-flex-1">
            {{ __('Contact') }}
            <gl-form-select v-model="contact" :options="contactOptions" :disabled="Boolean(conversation) || sending" />
          </label>
        </div>
        <p v-if="!projectOptions.length">{{ __('No projects have Real Hub enabled for your account.') }}</p>
        <gl-button v-if="before" size="small" @click="loadEarlier">{{ __('Load earlier messages') }}</gl-button>
        <section v-if="messages.length" class="gl-mb-4" role="log" :aria-label="__('Messages')">
          <article v-for="turn in messages" :key="turn.note_id" class="gl-border-b gl-py-4">
            <p class="gl-whitespace-pre-wrap gl-break-words gl-font-semibold">{{ turn.message }}</p>
            <p v-if="turn.attachments.length" class="gl-text-subtle">{{ turn.attachments.join(', ') }}</p>
            <p v-if="turn.reply" class="gl-whitespace-pre-wrap gl-break-words">{{ turn.reply }}</p>
            <p class="gl-text-subtle">{{ states[turn.state] || turn.state }}</p>
            <p v-if="turn.draft_delivery === 'unconfirmed'" class="gl-text-orange-600">
              {{ __('Draft merge request delivery requires attention.') }}
            </p>
            <p v-if="turn.issue_delivery === 'unconfirmed'" class="gl-text-orange-600">
              {{ __('Issue delivery requires attention.') }}
            </p>
            <ul v-if="turn.outputs.length || turn.artifacts.length || turn.checks.length" class="gl-mb-3">
              <li v-for="output in turn.outputs" :key="`${output.kind}-${output.iid}`">
                <a v-if="outputUrl(output)" :href="outputUrl(output)">{{ output.kind === 'mr' ? __('Merge request') : __('Issue') }} {{ output.iid }}</a>
                <code v-if="output.commit" class="gl-ml-2">{{ output.commit.slice(0, 12) }}</code>
              </li>
              <li v-for="artifact in turn.artifacts" :key="artifact"><code>{{ artifact }}</code></li>
              <li v-for="check in turn.checks" :key="check.run_id">
                {{ __('Compute') }} {{ check.run_id }} · {{ check.status }}<template v-if="check.exit_code !== null"> · {{ __('Exit code') }} {{ check.exit_code }}</template>
              </li>
            </ul>
            <details v-if="turn.events.length" class="gl-mb-3">
              <summary>{{ __('Execution progress') }}</summary>
              <ul>
                <li v-for="(entry, index) in turn.events" :key="index">{{ entry.message || entry.stage }}</li>
              </ul>
            </details>
            <div class="gl-flex gl-gap-3">
              <gl-button v-if="['queued', 'running', 'paused'].includes(turn.state) && turn.can_stop !== false" size="small" @click="act('stop', turn)">{{ __('Stop') }}</gl-button>
              <gl-button v-if="turn.can_retry" size="small" @click="act('retry', turn)">{{ __('Retry') }}</gl-button>
            </div>
          </article>
        </section>
        <form @submit.prevent="send">
          <label for="real-hub-message">{{ __('What should Real Hub do?') }}</label>
          <gl-form-textarea id="real-hub-message" v-model="message" :disabled="!project || sending" rows="4" />
          <details class="gl-mt-3">
            <summary>{{ __('Authorize project changes for this message') }}</summary>
            <label class="gl-mr-3"><input v-model="grants" value="draft" type="checkbox" :disabled="sending" /> {{ __('Create a draft merge request') }}</label>
            <label class="gl-mr-3"><input v-model="grants" value="issue_create" type="checkbox" :disabled="sending" /> {{ __('Create an issue') }}</label>
            <label><input v-model="grants" value="issue_update" type="checkbox" :disabled="sending" /> {{ __('Update the issue named in this message') }}</label>
          </details>
          <div class="gl-mt-3 gl-flex gl-flex-wrap gl-items-center gl-gap-3">
            <label class="gl-m-0">
              {{ __('Attach text files') }}
              <input type="file" multiple :disabled="sending" @change="attach" />
            </label>
            <span v-if="files.length">{{ files.map(({ name }) => name).join(', ') }}</span>
            <gl-button type="submit" variant="confirm" :loading="sending" :disabled="!canSend">{{ __('Send') }}</gl-button>
          </div>
        </form>
      </main>
    </div>
  </div>
</template>
