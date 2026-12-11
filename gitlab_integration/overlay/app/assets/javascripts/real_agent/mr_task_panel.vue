<script>
import { GlAlert, GlAvatar, GlButton, GlSkeletonLoader } from '@gitlab/ui';
import { uniqueId } from 'lodash';
import { MountingPortal } from 'portal-vue';
import axios from '~/lib/utils/axios_utils';
import { confirmAction } from '~/lib/utils/confirm_via_gl_modal/confirm_action';
import { s__, sprintf } from '~/locale';
import DynamicPanel from '~/vue_shared/components/dynamic_panel.vue';
import TimeAgoTooltip from '~/vue_shared/components/time_ago_tooltip.vue';
import { isActive, isShortMessage, statusLabel, threadMessages } from './thread_messages';
import ThreadNoteBody from './thread_note_body.vue';
import ThreadTurn from './thread_turn.vue';

const PANEL_ID = 'real-agent-task-panel';
const REQUEST_TIMEOUT_MS = 10000;
const ACTIVE_REFRESH_MS = 3000;
const IDLE_REFRESH_MS = 15000;
const ORIGIN_EVENT = 'real-agent-open-thread';
const ACCESS_LOST = [401, 403, 404];
const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)';
const followsTail = (feed) => feed && feed.scrollHeight - feed.scrollTop - feed.clientHeight < 48;

const I18N = {
  title: s__('RealAgent|Discussion threads'),
  empty: s__('RealAgent|No visible discussions yet.'),
  unknownAuthor: s__('RealAgent|Unknown author'),
  interim: s__('RealAgent|Progress update'),
  overview: s__('RealAgent|Overview'),
  diffLine: s__('RealAgent|%{path} · Line %{line}'),
  commentCount: s__('RealAgent|%{count} comments'),
  original: s__('RealAgent|Open original discussion'),
  openHub: s__('RealAgent|Open in Real Hub'),
  hubConversations: s__('RealAgent|Your Real Hub conversations'),
  back: s__('RealAgent|Back to discussion threads'),
  more: s__('RealAgent|Load more discussions'),
  refreshFailed: s__('RealAgent|Could not refresh the discussion. Trying again shortly.'),
  denied: s__('RealAgent|This discussion is no longer available.'),
  progressFailed: s__('RealAgent|Execution progress is temporarily unavailable.'),
  currentTask: s__('RealAgent|Go to latest task'),
  stop: s__('RealAgent|Stop this turn'),
  confirmStop: s__('RealAgent|Stop this turn? Changes already made in GitLab will stay.'),
  actionFailed: s__('RealAgent|Could not confirm the action. Check the latest task state.'),
};

export default {
  name: 'RealAgentMrTaskPanel',
  components: {
    DynamicPanel,
    GlAlert,
    GlAvatar,
    GlButton,
    GlSkeletonLoader,
    MountingPortal,
    ThreadNoteBody,
    ThreadTurn,
    TimeAgoTooltip,
  },
  directives: {
    RevealMessage: {
      inserted(element, { value }) {
        if (!value || window.matchMedia?.(REDUCED_MOTION_QUERY).matches) return;
        element.animate?.(
          [
            { opacity: 0.2, transform: 'translateY(3px)' },
            { opacity: 1, transform: 'translateY(0)' },
          ],
          { duration: 220, easing: 'ease-out' },
        );
      },
    },
    CloseOnEscape: {
      bind(element, { value }) {
        element.addEventListener('keydown', value);
      },
      unbind(element, { value }) {
        element.removeEventListener('keydown', value);
      },
    },
  },
  props: {
    issue: { type: Boolean, default: false },
    mrUrl: { type: String, required: true },
    urls: { type: Object, required: true },
    currentUsername: { type: String, required: true },
  },
  data() {
    return {
      railId: uniqueId('real-agent-rail-'),
      open: false,
      discussions: [],
      hubConversations: [],
      nextCursor: null,
      pageCount: 1,
      tasks: [],
      botUsername: '',
      thread: null,
      selection: null,
      loaded: false,
      revealMessages: false,
      loadFailed: false,
      progressFailed: false,
      denied: false,
      refreshing: null,
      invalidated: false,
      timer: null,
      revision: 0,
      expansion: {},
      positions: {},
      pending: '',
      awaitingActionRefresh: false,
      errors: {},
      returnFocus: null,
    };
  },
  computed: {
    threadId() {
      return this.thread?.id;
    },
    threadTasks() {
      return this.tasks.filter(({ discussion_id: id }) => id === this.threadId);
    },
    messages() {
      return threadMessages(this.thread?.notes || [], this.threadTasks);
    },
    highlightedTask() {
      const running = this.threadTasks.find(({ state }) =>
        ['running', 'sending', 'paused'].includes(state),
      );
      return running || this.threadTasks[0];
    },
    title() {
      return (
        this.thread?.title ||
        this.discussions.find(({ id }) => id === this.threadId)?.title ||
        I18N.title
      );
    },
    actionError() {
      return this.errors[this.threadId];
    },
    controlsDisabled() {
      return Boolean(this.pending) || this.awaitingActionRefresh || this.progressFailed;
    },
    threadStates() {
      const states = new Map();
      this.tasks.forEach((task) => {
        if (states.has(task.discussion_id)) return;
        const needsAttention = isActive(task) || ['failed', 'needs_review'].includes(task.state);
        states.set(task.discussion_id, needsAttention ? statusLabel(task) : '');
      });
      return states;
    },
  },
  beforeMount() {
    const layout = document.querySelector('.js-page-layout');
    if (layout) {
      this.rail = document.createElement('div');
      this.rail.id = this.railId;
      this.rail.className = 'real-agent-rail';
      layout.append(this.rail);
      document.documentElement.classList.add('page-with-real-agent');
    }
  },
  mounted() {
    document.addEventListener('visibilitychange', this.visibilityChanged);
    document.addEventListener(ORIGIN_EVENT, this.openOrigin);
  },
  beforeDestroy() {
    this.open = false;
    this.revision += 1;
    clearTimeout(this.timer);
    document.removeEventListener('visibilitychange', this.visibilityChanged);
    document.removeEventListener(ORIGIN_EVENT, this.openOrigin);
    if (this.rail) {
      this.rail.remove();
      if (!document.querySelector('.real-agent-rail')) document.documentElement.classList.remove('page-with-real-agent');
    }
  },
  methods: {
    isShortMessage,
    isAgentNote(note) {
      return Boolean(this.botUsername) && note?.author?.username === this.botUsername;
    },
    isOwnNote(note) {
      return Boolean(this.currentUsername) && note?.author?.username === this.currentUsername;
    },
    noteUrl(noteId) {
      return `${this.mrUrl}#note_${noteId}`;
    },
    hubUrl() {
      const root = window.gon?.relative_url_root || '';
      return `${root}/-/real-hub?origin=${encodeURIComponent(this.noteUrl(this.thread.root_note_id))}`;
    },
    locationLabel(location) {
      if (!location) return I18N.overview;
      return location.line ? sprintf(I18N.diffLine, location) : location.path;
    },
    savePosition() {
      if (this.threadId && this.$refs.feed)
        this.positions[this.threadId] = this.$refs.feed.scrollTop;
    },
    switchView(selection, { focusHeading = true } = {}) {
      this.savePosition();
      this.revision += 1;
      this.open = true;
      this.selection = selection;
      this.thread = null;
      this.discussions = [];
      this.tasks = [];
      this.loaded = false;
      this.revealMessages = false;
      this.loadFailed = false;
      this.progressFailed = false;
      this.denied = false;
      this.nextCursor = null;
      this.pageCount = 1;
      this.refresh();
      if (focusHeading) this.$nextTick(() => this.$refs.heading?.focus());
    },
    openOrigin(event) {
      let { detail } = event;
      if (this.issue) {
        if (detail?.issueUrl !== this.mrUrl) return;
        detail = detail.noteId;
      }
      const noteId = typeof detail === 'string' && /^\d+$/.test(detail) ? Number(detail) : detail;
      if (!Number.isSafeInteger(noteId) || noteId < 1) return;
      this.returnFocus = document.activeElement;
      this.switchView({ note_id: noteId });
    },
    togglePanel() {
      if (this.open) {
        this.closePanel();
      } else {
        this.returnFocus = document.activeElement;
        this.switchView(null);
      }
    },
    closePanel() {
      this.savePosition();
      this.open = false;
      this.revision += 1;
      clearTimeout(this.timer);
      this.$nextTick(() => {
        const target = this.returnFocus?.isConnected ? this.returnFocus : this.$refs.trigger?.$el;
        target?.focus();
      });
    },
    closeOnEscape(event) {
      if (!event.defaultPrevented && event.key === 'Escape') {
        event.stopPropagation();
        this.closePanel();
      }
    },
    visibilityChanged() {
      clearTimeout(this.timer);
      if (!document.hidden) this.refresh();
    },
    async refresh(cursor = null, afterMutation = false) {
      clearTimeout(this.timer);
      if (!this.open || document.hidden) return;
      const version = this.revision;
      if (this.refreshing === version) {
        this.invalidated ||= afterMutation;
        return;
      }
      this.invalidated = false;
      this.refreshing = version;
      const { selection } = this;
      const firstLoad = Boolean(selection && !this.thread);
      const syncingAction = this.awaitingActionRefresh;
      const config = { timeout: REQUEST_TIMEOUT_MS };
      const url = selection ? this.urls.threadUrl : this.urls.discussionsUrl;
      const params = selection || (cursor ? { cursor } : {});
      const isCurrent = () => this.open && this.revision === version;
      try {
        const { data } = await axios.get(url, {
          ...config,
          params,
        });
        if (!isCurrent()) return;
        this.denied = false;
        this.loadFailed = false;
        if (selection) {
          const nearEnd = followsTail(this.$refs.feed);
          this.thread = data;
          if (firstLoad) this.selection = { discussion_id: data.id };
          this.$nextTick(() => {
            if (!isCurrent() || !this.$refs.feed) return;
            if (firstLoad && selection.note_id) {
              this.$refs.feed
                .querySelector(`[data-note-id="${selection.note_id}"]`)
                ?.scrollIntoView({
                  block: 'nearest',
                });
            } else if (firstLoad) {
              this.$refs.feed.scrollTop = this.positions[data.id] ?? 0;
            } else if (nearEnd) {
              this.$refs.feed.scrollTop = this.$refs.feed.scrollHeight;
            }
          });
        } else {
          const entries = cursor ? [...this.discussions, ...data.discussions] : data.discussions;
          let nextCursor = data.next_cursor;
          if (!cursor) {
            // Re-read visible pages so deleted or newly restricted discussions do not linger.
            for (let page = 1; page < this.pageCount && nextCursor; page += 1) {
              // eslint-disable-next-line no-await-in-loop
              const { data: next } = await axios.get(this.urls.discussionsUrl, {
                ...config,
                params: { cursor: nextCursor },
              });
              if (!isCurrent()) return;
              entries.push(...next.discussions);
              nextCursor = next.next_cursor;
            }
          }
          const unique = new Map(entries.map((item) => [item.id, item]));
          this.discussions = [...unique.values()];
          this.nextCursor = nextCursor;
          if (cursor) this.pageCount += 1;
        }
        if (cursor) return;
        try {
          const progress = await this.readProgress(selection ? this.thread.id : null, isCurrent);
          if (!progress || !isCurrent()) return;
          const { feed } = this.$refs;
          const nearEnd = !firstLoad && followsTail(feed);
          this.tasks = progress.tasks;
          this.botUsername = progress.botUsername;
          if (!selection) this.hubConversations = progress.hubConversations;
          this.progressFailed = false;
          if (syncingAction) this.awaitingActionRefresh = false;
          if (selection && !this.revealMessages) {
            this.$nextTick(() => {
              if (isCurrent()) this.revealMessages = true;
            });
          }
          if (
            firstLoad &&
            !selection.note_id &&
            this.positions[this.threadId] == null &&
            feed?.scrollTop === 0
          ) {
            this.$nextTick(() => {
              if (isCurrent()) this.jumpToTask(false);
            });
          } else if (nearEnd) {
            this.$nextTick(() => {
              if (isCurrent()) feed.scrollTop = feed.scrollHeight;
            });
          }
        } catch (error) {
          if (!isCurrent()) return;
          const status = error.response?.status;
          if (ACCESS_LOST.includes(status) && !(status === 404 && selection)) throw error;
          if (status === 404) this.tasks = [];
          this.progressFailed = true;
        }
      } catch (error) {
        if (!isCurrent()) return;
        if (ACCESS_LOST.includes(error.response?.status)) {
          this.tasks = [];
          this.discussions = [];
          this.thread = null;
          this.revealMessages = false;
          this.denied = true;
        } else this.loadFailed = true;
      } finally {
        if (isCurrent()) {
          this.loaded = true;
          this.refreshing = null;
          if (this.invalidated) {
            this.refresh();
          } else if (!document.hidden) {
            const delay =
              this.tasks.some(isActive) && !this.loadFailed && !this.denied
                ? ACTIVE_REFRESH_MS
                : IDLE_REFRESH_MS;
            this.timer = setTimeout(() => this.refresh(), delay);
          }
        }
      }
    },
    async readProgress(discussionId, isCurrent) {
      const locator = discussionId ? { discussion_id: discussionId } : {};
      const tasks = [];
      let botUsername;
      let hubConversations = [];
      let before;
      do {
        // Task history uses keyset pagination for a selected thread.
        // eslint-disable-next-line no-await-in-loop
        const { data } = await axios.get(this.urls.progressUrl, {
          timeout: REQUEST_TIMEOUT_MS,
          params: before ? { ...locator, before_note_id: before } : locator,
        });
        if (!isCurrent()) return null;
        botUsername ??= data.bot_username;
        if (!discussionId) hubConversations = data.hub_conversations || [];
        tasks.push(...data.tasks);
        const next = data.next_before_note_id;
        before = Number.isSafeInteger(next) && next > 0 && (!before || next < before) ? next : null;
      } while (before);
      return { tasks, botUsername, hubConversations };
    },
    jumpToTask(focus = true) {
      const taskId = this.highlightedTask?.note_id;
      if (!taskId) return;
      const node = this.$refs.feed?.querySelector(`[data-task-id="${taskId}"]`);
      node?.scrollIntoView?.({ block: 'nearest' });
      if (focus) this.focusTask(taskId);
    },
    focusTask(noteId) {
      this.$refs.feed
        ?.querySelector(`[aria-controls="real-agent-execution-${noteId}"]`)
        ?.focus({ preventScroll: true });
    },
    setError(id, error) {
      this.errors = { ...this.errors, [id]: error };
    },
    async taskAction(task, action) {
      const id = this.threadId;
      if (this.controlsDisabled || !task[`can_${action}`]) return;
      if (document.activeElement?.dataset.testid === `real-agent-${action}`) {
        this.focusTask(task.note_id);
      }
      this.pending = `${action}:${task.note_id}`;
      this.setError(id, '');
      let submitted = false;
      try {
        if (action === 'stop') {
          const confirmed = await confirmAction(I18N.confirmStop, {
            primaryBtnText: I18N.stop,
            primaryBtnVariant: 'danger',
          });
          if (!confirmed) return;
        }
        const identity = { note_id: task.note_id };
        if (action === 'retry') identity.expected_attempt = task.attempts;
        submitted = true;
        await axios.post(this.urls[`${action}Url`], identity, { timeout: REQUEST_TIMEOUT_MS });
      } catch {
        this.setError(id, I18N.actionFailed);
      } finally {
        this.pending = '';
        if (submitted) {
          this.awaitingActionRefresh = true;
          this.refresh(null, true);
        }
      }
    },
    rememberExpansion(task, expanded) {
      this.expansion = { ...this.expansion, [task.note_id]: expanded };
    },
  },
  i18n: I18N,
  panelId: PANEL_ID,
  sprintf,
};
</script>

<template>
  <div>
    <mounting-portal :mount-to="`#${railId}`" append>
      <gl-button
        ref="trigger"
        category="tertiary"
        size="small"
        icon="comment-dots"
        :title="$options.i18n.title"
        :aria-label="$options.i18n.title"
        :aria-expanded="String(open)"
        :aria-controls="$options.panelId"
        data-testid="real-agent-toggle"
        @click="togglePanel"
      />
    </mounting-portal>

    <mounting-portal v-if="open" mount-to="#contextual-panel-portal" append>
      <dynamic-panel
        :id="$options.panelId"
        v-close-on-escape="closeOnEscape"
        should-fill-content
        :aria-labelledby="`${$options.panelId}-heading`"
        data-testid="real-agent-panel"
        role="region"
        @close="closePanel"
      >
        <template #header>
          <div class="gl-flex gl-min-w-0 gl-items-center gl-gap-2">
            <gl-button
              v-if="selection"
              icon="arrow-left"
              size="small"
              category="tertiary"
              :title="$options.i18n.back"
              :aria-label="$options.i18n.back"
              @click="switchView(null)"
            />
            <h2
              :id="`${$options.panelId}-heading`"
              ref="heading"
              class="panel-header-inner-text gl-m-0 gl-truncate"
              tabindex="-1"
            >
              {{ title }}
            </h2>
          </div>
        </template>
        <template #actions>
          <gl-button
            v-if="highlightedTask"
            category="tertiary"
            size="small"
            icon="arrow-down"
            data-testid="real-agent-jump-to-task"
            :title="$options.i18n.currentTask"
            :aria-label="$options.i18n.currentTask"
            @click="jumpToTask()"
          />
          <gl-button
            v-if="thread"
            category="tertiary"
            size="small"
            icon="comment"
            :href="hubUrl()"
            :aria-label="$options.i18n.openHub"
          />
          <gl-button
            v-if="thread"
            category="tertiary"
            size="small"
            icon="link"
            :href="thread.discussion_url || noteUrl(thread.root_note_id)"
            :title="$options.i18n.original"
            :aria-label="$options.i18n.original"
          />
        </template>

        <gl-alert v-if="denied || loadFailed" variant="warning" :dismissible="false">
          {{ denied ? $options.i18n.denied : $options.i18n.refreshFailed }}
        </gl-alert>
        <p v-if="progressFailed" class="gl-mb-2 gl-text-sm gl-text-subtle">
          {{ $options.i18n.progressFailed }}
        </p>
        <gl-skeleton-loader v-if="!loaded && !thread && !discussions.length" :lines="3" />
        <div v-if="!selection && loaded" class="gl-overflow-auto">
          <section v-if="hubConversations.length" class="gl-mb-4" data-testid="real-agent-private-hub">
            <h3 class="gl-mt-0 gl-text-base">{{ $options.i18n.hubConversations }}</h3>
            <ul class="gl-list-none gl-p-0">
              <li v-for="conversation in hubConversations" :key="conversation.id">
                <a :href="conversation.url" class="gl-break-words">{{ conversation.title }}</a>
              </li>
            </ul>
          </section>
          <p v-if="!discussions.length && !denied && !loadFailed" class="gl-text-subtle">
            {{ $options.i18n.empty }}
          </p>
          <ul data-testid="real-agent-thread-list" class="gl-list-none gl-p-0">
            <li
              v-for="discussion in discussions"
              :key="discussion.id"
              class="gl-border-b gl-border-default gl-border-b-solid"
            >
              <button
                type="button"
                class="gl-flex gl-w-full gl-items-start gl-gap-3 gl-border-0 gl-bg-transparent gl-px-2 gl-py-4 gl-text-left hover:gl-bg-subtle focus-visible:gl-focus"
                data-testid="real-agent-thread-open"
                @click="switchView({ discussion_id: discussion.id })"
              >
                <gl-avatar
                  :src="discussion.author?.avatar_url"
                  :entity-name="discussion.author?.name || $options.i18n.unknownAuthor"
                  :size="24"
                  fallback-on-error
                />
                <div class="gl-min-w-0 gl-flex-1">
                  <div class="gl-break-words gl-font-bold">
                    {{ discussion.title }}
                  </div>
                  <div v-if="discussion.latest" class="gl-truncate gl-text-sm gl-text-subtle">
                    {{ discussion.latest.author?.name || $options.i18n.unknownAuthor }}
                    ·
                    {{ discussion.latest.title }}
                  </div>
                  <div class="gl-mt-2 gl-flex gl-flex-wrap gl-gap-3 gl-text-sm gl-text-subtle">
                    <span>{{ locationLabel(discussion.location) }}</span>
                    <span>{{
                      $options.sprintf($options.i18n.commentCount, {
                        count: discussion.note_count,
                      })
                    }}</span>
                    <span v-if="threadStates.get(discussion.id)">{{
                      threadStates.get(discussion.id)
                    }}</span>
                  </div>
                </div>
              </button>
            </li>
          </ul>
          <gl-button v-if="nextCursor" :disabled="refreshing !== null" @click="refresh(nextCursor)">
            {{ $options.i18n.more }}
          </gl-button>
        </div>

        <template v-if="thread">
          <div
            ref="feed"
            role="log"
            aria-live="off"
            data-testid="real-agent-thread-history"
            class="gl-flex-1 gl-overflow-auto gl-px-2"
          >
            <article
              v-for="{ key, note, task, update } in messages"
              :key="key"
              v-reveal-message="revealMessages && (update || (note && (task || isAgentNote(note))))"
              :data-note-id="note?.id"
              :data-task-id="task?.note_id"
              :data-agent-message="update || isAgentNote(note) || (note && task) ? '' : null"
              :data-own-message="isOwnNote(note) && !task && !isAgentNote(note) ? '' : null"
              class="gl-my-4 gl-flex gl-gap-3"
            >
              <gl-avatar
                :src="note?.author?.avatar_url"
                :entity-name="
                  note ? note.author?.name || $options.i18n.unknownAuthor : 'REAL Agent'
                "
                :size="24"
                fallback-on-error
              />
              <div class="gl-min-w-0 gl-flex-1">
                <div
                  class="real-agent-message-author gl-flex gl-min-w-0 gl-flex-wrap gl-items-center gl-gap-x-3 gl-text-sm"
                >
                  <strong>{{
                    note ? note.author?.name || $options.i18n.unknownAuthor : 'REAL Agent'
                  }}</strong>
                  <span v-if="update" class="gl-text-subtle">{{ $options.i18n.interim }}</span>
                  <time-ago-tooltip
                    v-if="note?.created_at || update?.at"
                    :time="note?.created_at || update.at"
                    class="gl-text-subtle"
                  />
                </div>
                <thread-note-body v-if="note" :html="note.html" class="gl-mt-2" />
                <p
                  v-if="update"
                  class="gl-mb-0 gl-mt-2 gl-whitespace-pre-wrap gl-break-words"
                  :class="{ 'real-agent-message-bubble': isShortMessage(update.message) }"
                  data-testid="real-agent-intermediate-message"
                  v-text="update.message"
                ></p>
                <thread-turn
                  v-if="task"
                  :task="task"
                  :has-reply="Boolean(note)"
                  :origin-url="noteUrl(task.note_id)"
                  :expanded="expansion[task.note_id]"
                  :disabled="controlsDisabled"
                  :pending-action="
                    pending.split(':')[1] === String(task.note_id) ? pending.split(':')[0] : ''
                  "
                  @expand="rememberExpansion(task, $event)"
                  @action="taskAction(task, $event)"
                />
              </div>
            </article>
          </div>
          <gl-alert v-if="actionError" variant="warning" :dismissible="false" class="gl-my-2">
            {{ actionError }}
          </gl-alert>
        </template>
      </dynamic-panel>
    </mounting-portal>
  </div>
</template>

<style>
:root.page-with-real-agent {
  --ai-navigation-rail-size: 2.5rem;
}

.real-agent-rail {
  grid-area: ai-navigation-rail;
  align-self: end;
  justify-self: end;
  z-index: 1;
  padding: 0 0.25rem 0.25rem;
}

@media (min-width: 992px) {
  .real-agent-rail {
    align-self: start;
    padding-top: 0.25rem;
  }

  .page-with-ai-panel .real-agent-rail {
    margin-top: 2.5rem;
  }
}

@media (min-width: 1200px) {
  .page-with-real-agent #contextual-panel-portal:has(#real-agent-task-panel) {
    flex: none;
    width: clamp(25rem, 31vw, 36rem);
  }
}

#real-agent-task-panel {
  font-family:
    var(--default-regular-font, 'GitLab Sans'),
    -apple-system,
    BlinkMacSystemFont,
    'Segoe UI',
    Roboto,
    'Noto Sans',
    Ubuntu,
    Cantarell,
    'Helvetica Neue',
    'PingFang SC',
    'Microsoft YaHei UI',
    'Microsoft YaHei',
    'Noto Sans CJK SC',
    'Noto Sans SC',
    sans-serif,
    'Apple Color Emoji',
    'Segoe UI Emoji',
    'Segoe UI Symbol',
    'Noto Color Emoji';
}

#real-agent-task-panel .panel-content-inner {
  height: 100%;
}

#real-agent-task-panel .real-agent-message-bubble {
  inline-size: fit-content;
  max-inline-size: 100%;
  padding: var(--gl-spacing-scale-2) var(--gl-spacing-scale-3);
  border-radius: var(--gl-border-radius-lg);
  background-color: var(--gl-background-color-strong);
}

#real-agent-task-panel [data-agent-message] .real-agent-message-bubble {
  background-color: var(--gl-feedback-info-background-color);
}

#real-agent-task-panel [data-own-message] {
  flex-direction: row-reverse;
}

#real-agent-task-panel [data-own-message] .real-agent-message-author {
  justify-content: flex-end;
}

#real-agent-task-panel [data-own-message] .real-agent-message-bubble {
  margin-inline-start: auto;
}
</style>
