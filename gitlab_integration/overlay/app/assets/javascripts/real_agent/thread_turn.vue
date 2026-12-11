<script>
import { GlAnimatedChevronRightDownIcon, GlButton, GlCollapse, GlIcon, GlLink } from '@gitlab/ui';
import { s__, sprintf } from '~/locale';
import TimeAgoTooltip from '~/vue_shared/components/time_ago_tooltip.vue';
import ActivityEvent from './activity_event.vue';
import { isActive, isPausing, statusLabel } from './thread_messages';

const ACTIONS = [
  { type: 'pause', icon: 'pause', label: s__('RealAgent|Pause') },
  { type: 'resume', icon: 'play', label: s__('RealAgent|Resume') },
  { type: 'stop', icon: 'stop', label: s__('RealAgent|Stop'), variant: 'danger' },
  { type: 'retry', label: s__('RealAgent|Retry'), variant: 'danger', category: 'secondary' },
];

const WAITING_STAGES = new Set([
  'waiting_compute',
  'waiting_retry',
  'pause_requested',
  'stop_requested',
]);
const END_MARKERS = { failed: 'failed', needs_review: 'waiting', canceled: 'stopped' };
const MARKER_ICONS = {
  recorded: 'check-circle',
  waiting: 'status-waiting',
  failed: 'status-failed',
  stopped: 'stop',
};

function timelineMarker(event, currentState) {
  if (
    event.activity === 'build_failed' ||
    (event.activity === 'tests_result' && event.failed > 0)
  ) {
    return 'failed';
  }
  if (event.stage === 'agent_update') return 'recorded';
  if (currentState === 'paused') return 'waiting';
  if (currentState === 'running') return WAITING_STAGES.has(event.stage) ? 'waiting' : 'running';
  return END_MARKERS[currentState] || 'recorded';
}

export default {
  name: 'RealAgentThreadTurn',
  components: {
    ActivityEvent,
    GlAnimatedChevronRightDownIcon,
    GlButton,
    GlCollapse,
    GlIcon,
    GlLink,
    TimeAgoTooltip,
  },
  props: {
    task: { type: Object, required: true },
    disabled: { type: Boolean, required: false, default: false },
    pendingAction: { type: String, required: false, default: '' },
    hasReply: { type: Boolean, required: false, default: false },
    originUrl: { type: String, required: true },
    expanded: { type: Boolean, required: false, default: undefined },
  },
  emits: ['expand', 'action'],
  computed: {
    actions() {
      return ACTIONS.filter(({ type }) => this.task[`can_${type}`]);
    },
    status() {
      return statusLabel(this.task);
    },
    detailsId() {
      return `real-agent-execution-${this.task.note_id}`;
    },
    events() {
      return (this.task.events || []).filter(
        ({ stage }) => !['execution_route', 'context_usage', 'agent_message'].includes(stage),
      );
    },
    timeline() {
      const request =
        this.task.state === 'running'
          ? this.events.findLastIndex(
              ({ stage }) => stage === 'pause_requested' || stage === 'stop_requested',
            )
          : -1;
      const current = request < 0 ? this.events.length - 1 : request;
      return this.events.map((event, index) => {
        const marker = timelineMarker(event, index === current ? this.task.state : null);
        return { event, marker, icon: MARKER_ICONS[marker] };
      });
    },
    route() {
      return this.task.events?.findLast(({ stage }) => stage === 'execution_route');
    },
    routeLabel() {
      if (!this.route) return '';
      const { backend, vendor, profile, provider, model, effort } = this.route;
      return [
        this.$options.backendLabels[backend],
        vendor || profile || provider,
        model,
        effort || (model ? this.$options.i18n.defaultEffort : ''),
      ]
        .filter(Boolean)
        .join(' · ');
    },
    selectorLabel() {
      if (!this.route) return '';
      const { selector, selector_protocol: protocol } = this.route;
      if (!selector && !protocol) return '';
      if (protocol === 'jev' && selector && selector !== protocol) {
        return sprintf(this.$options.i18n.jevWithModel, { model: selector });
      }
      return sprintf(this.$options.i18n.selector, {
        selector:
          protocol === 'jev' || selector === 'jev' ? this.$options.i18n.jev : selector || protocol,
      });
    },
    contextLabel() {
      return this.$options.contextLabels[this.route?.context];
    },
    usage() {
      const events = this.task.events || [];
      const routeIndex = events.findLastIndex(({ stage }) => stage === 'execution_route');
      return events.slice(routeIndex + 1).findLast(({ stage }) => stage === 'context_usage');
    },
    observedModelLabel() {
      const model = this.usage?.reported_model;
      return model && model !== this.route?.model
        ? sprintf(this.$options.i18n.observedModel, { model })
        : '';
    },
    contextUsage() {
      const { usage } = this;
      if (!Number.isSafeInteger(usage?.input_tokens)) return '';
      const input = usage.input_tokens.toLocaleString();
      const capacity =
        usage.window_source === 'configured'
          ? this.$options.i18n.configuredCapacity
          : this.$options.i18n.contextCapacity;
      return usage.context_window
        ? sprintf(capacity, {
            input,
            window: usage.context_window.toLocaleString(),
          })
        : sprintf(this.$options.i18n.inputTokens, { input });
    },
    stillActive() {
      return isActive(this.task);
    },
    producing() {
      return (
        this.task.state === 'sending' ||
        (this.task.state === 'running' && !this.timeline.some(({ marker }) => marker === 'waiting'))
      );
    },
    isOpen() {
      return (
        this.expanded ?? (Boolean(this.error) || (this.stillActive && this.task.state !== 'queued'))
      );
    },
    attemptLabel() {
      return this.task.attempts > 0
        ? sprintf(s__('RealAgent|Attempts: %{count}'), { count: this.task.attempts })
        : '';
    },
    isPausing() {
      return isPausing(this.task);
    },
    error() {
      if (this.task.failure) return this.$options.failureLabels[this.task.failure];
      if (this.task.state === 'needs_review') return this.$options.i18n.reviewOutcome;
      if (this.task.state === 'failed') return this.$options.i18n.unknownFailure;
      return '';
    },
  },
  i18n: {
    process: s__('RealAgent|Execution progress'),
    settings: s__('RealAgent|Execution settings'),
    request: s__('RealAgent|Original request'),
    selector: s__('RealAgent|Selected by %{selector}'),
    jev: s__('RealAgent|Jev'),
    jevWithModel: s__('RealAgent|Selected by Jev (%{model})'),
    defaultEffort: s__('RealAgent|Model default'),
    observedModel: s__('RealAgent|Model reported by CLI: %{model}'),
    inputTokens: s__('RealAgent|Latest reported input: %{input} tokens'),
    contextCapacity: s__('RealAgent|Latest reported input: %{input} of %{window} tokens'),
    configuredCapacity: s__(
      'RealAgent|Latest reported input: %{input} tokens · Configured window: %{window}',
    ),
    failure: s__('RealAgent|Failure details'),
    reviewOutcome: s__('RealAgent|The outcome needs review before any further action.'),
    unknownFailure: s__('RealAgent|No specific failure reason was recorded.'),

    pausing: s__('RealAgent|The current execution is finishing before its state can be saved.'),
  },
  backendLabels: {
    'claude-code': s__('RealAgent|Claude Code'),
    opencode: s__('RealAgent|OpenCode'),
  },
  contextLabels: {
    new: s__('RealAgent|New session'),
    resumed: s__('RealAgent|Resumed session'),
    isolated: s__('RealAgent|Isolated context'),
  },
  failureLabels: {
    stream: s__('RealAgent|The provider response stream was interrupted.'),
    rate_limit: s__('RealAgent|The provider temporarily limited requests.'),
    quota: s__('RealAgent|The provider quota is exhausted.'),
    auth: s__('RealAgent|The provider rejected authentication.'),
    reply_unconfirmed: s__('RealAgent|GitLab has not confirmed delivery of the reply.'),
    baseline_unavailable: s__(
      'RealAgent|The merge request baseline could not be verified before execution.',
    ),
    preflight_timeout: s__('RealAgent|The checks before starting the Worker timed out.'),
    developer_access_required: s__(
      'RealAgent|The requester does not have the project access required for this task.',
    ),
    source_access: s__('RealAgent|The Agent could not read the source project.'),
    workspace_conflict: s__(
      'RealAgent|The saved workspace could not be safely reconciled with the merge request.',
    ),
    task_route_unavailable: s__('RealAgent|The selected execution settings were unavailable.'),
    execution_timeout: s__('RealAgent|Execution exceeded its deadline.'),
    execution_failed: s__('RealAgent|The Worker reported an execution failure.'),
    outcome_unconfirmed: s__('RealAgent|The Worker outcome could not be confirmed.'),
    reply_refused: s__('RealAgent|GitLab rejected the reply.'),
  },
};
</script>

<template>
  <div class="gl-mt-2">
    <gl-link v-if="task.delivery_mr" :href="task.delivery_mr.url">MR !{{ task.delivery_mr.iid }}</gl-link>
    <p v-if="task.issue_report" class="gl-whitespace-pre-wrap" data-testid="real-agent-source-report">{{ task.issue_report }}</p>
    <div class="gl-flex gl-flex-wrap gl-items-center gl-gap-x-3 gl-gap-y-1">
      <gl-button
        category="tertiary"
        size="small"
        class="-gl-ml-2 !gl-pl-2"
        :aria-expanded="String(isOpen)"
        :aria-controls="detailsId"
        data-testid="real-agent-process-toggle"
        @click="$emit('expand', !isOpen)"
      >
        <span class="gl-inline-flex gl-items-center gl-gap-2">
          <gl-animated-chevron-right-down-icon class="execution-chevron" :is-on="isOpen" />
          {{ $options.i18n.process }}
        </span>
      </gl-button>
      <span
        class="gl-inline-flex gl-items-center gl-gap-2 gl-text-sm"
        :class="task.state === 'failed' ? 'gl-text-danger' : 'gl-text-subtle'"
        role="status"
        :title="isPausing ? $options.i18n.pausing : null"
        data-testid="real-agent-task-status"
      >
        <span v-if="producing" class="execution-live" aria-hidden="true"></span>
        {{ status }}
      </span>
      <div v-if="actions.length" class="gl-flex gl-flex-wrap gl-gap-1">
        <gl-button
          v-for="{ type, label, icon, variant, category } in actions"
          :key="type"
          :icon="icon"
          :variant="variant"
          :category="category || 'tertiary'"
          size="small"
          :title="label"
          :aria-label="label"
          :data-testid="`real-agent-${type}`"
          :disabled="disabled"
          :loading="pendingAction === type"
          @click="$emit('action', type)"
        >
          {{ label }}
        </gl-button>
      </div>
    </div>
    <gl-collapse :id="detailsId" :visible="isOpen" class="execution-details">
      <ol v-if="timeline.length" class="gl-mb-2 gl-list-none gl-p-0 gl-pt-2">
        <li
          v-for="({ event, marker, icon }, index) in timeline"
          :key="`${event.stage}:${event.at}:${index}`"
          class="execution-step"
        >
          <span :data-marker="marker" class="execution-marker" aria-hidden="true">
            <gl-icon v-if="icon" :name="icon" :size="12" />
          </span>
          <activity-event
            :event="event"
            :current="marker === 'waiting' || marker === 'running'"
            :show-time="index === timeline.length - 1 && !error"
            :data-testid="index === timeline.length - 1 ? 'real-agent-latest-event' : null"
          />
        </li>
      </ol>
      <details
        v-if="error"
        :open="!hasReply"
        class="execution-disclosure gl-my-2 gl-text-base"
        data-testid="real-agent-failure"
      >
        <summary>
          <gl-icon name="chevron-right" :size="12" class="execution-disclosure-chevron" />
          {{ $options.i18n.failure }}
        </summary>
        <div class="gl-ml-5 gl-mt-1 gl-text-sm">
          <p class="gl-mb-1">{{ error }}</p>
          <code v-if="task.failure">{{ task.failure }}</code>
          <time-ago-tooltip
            v-if="task.finished_at"
            :time="task.finished_at"
            class="gl-ml-2 gl-text-subtle"
          />
          <span v-if="attemptLabel" class="gl-ml-2 gl-text-subtle">{{ attemptLabel }}</span>
        </div>
      </details>
      <details
        v-if="routeLabel || observedModelLabel || contextUsage || (attemptLabel && !error)"
        class="execution-disclosure gl-my-2 gl-text-base"
        data-testid="real-agent-execution-settings"
      >
        <summary>
          <gl-icon name="chevron-right" :size="12" class="execution-disclosure-chevron" />
          {{ $options.i18n.settings }}
        </summary>
        <div class="gl-ml-5 gl-mt-1 gl-break-words gl-text-sm gl-text-subtle">
          <p v-if="routeLabel" class="gl-mb-1">{{ routeLabel }}</p>
          <p v-if="selectorLabel || contextLabel || contextUsage" class="gl-mb-1">
            {{ [selectorLabel, contextLabel, contextUsage].filter(Boolean).join(' · ') }}
          </p>
          <p v-if="observedModelLabel || (attemptLabel && !error)" class="gl-mb-0">
            {{ [observedModelLabel, error ? '' : attemptLabel].filter(Boolean).join(' · ') }}
          </p>
        </div>
      </details>
      <gl-link :href="originUrl" class="gl-text-sm">{{ $options.i18n.request }}</gl-link>
    </gl-collapse>
  </div>
</template>

<style scoped>
.execution-chevron {
  color: var(--gl-text-color-link);
}

.execution-disclosure > summary {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  cursor: pointer;
  list-style: none;
  color: var(--gl-text-color-subtle);
}

.execution-disclosure > summary::-webkit-details-marker {
  display: none;
}

.execution-disclosure[open] .execution-disclosure-chevron {
  transform: rotate(90deg);
}

.execution-disclosure-chevron {
  inline-size: 1rem;
}

.execution-live {
  inline-size: 0.375rem;
  block-size: 0.375rem;
  border-radius: 50%;
  background-color: var(--gl-icon-color-info);
}

.execution-step {
  position: relative;
  display: grid;
  grid-template-columns: 1rem minmax(0, 1fr);
  column-gap: 0.5rem;
  padding-block-end: 0.5rem;
}

.execution-step:last-child {
  padding-block-end: 0;
}

.execution-step:not(:last-child)::before {
  position: absolute;
  inset-block: 0.625rem -0.625rem;
  inset-inline-start: 0.5rem;
  inline-size: 1px;
  background-color: var(--gl-border-color-default);
  content: '';
}

.execution-marker {
  z-index: 1;
  display: grid;
  place-items: center;
  inline-size: 1rem;
  block-size: 1rem;
  margin-block-start: 0.125rem;
  border-radius: 50%;
  color: var(--gl-icon-color-success);
  background-color: var(--gl-background-color-default);
}

.execution-marker[data-marker='waiting'] {
  color: var(--gl-icon-color-warning);
}

.execution-marker[data-marker='failed'] {
  color: var(--gl-icon-color-danger);
}

.execution-marker[data-marker='stopped'] {
  color: var(--gl-icon-color-subtle);
}

.execution-marker[data-marker='running']::after {
  inline-size: 0.75rem;
  block-size: 0.75rem;
  border: 1px solid var(--gl-icon-color-info);
  border-inline-end-color: transparent;
  border-radius: 50%;
  content: '';
}

@media (prefers-reduced-motion: no-preference) {
  .execution-details.collapsing {
    transition-duration: 180ms;
  }

  .execution-marker[data-marker='running']::after {
    animation: execution-marker-spin 1s linear infinite;
  }

  .execution-live {
    animation: execution-live-pulse 1.4s ease-in-out infinite alternate;
  }

  .execution-disclosure-chevron {
    transition: transform 180ms ease-out;
  }
}

@keyframes execution-marker-spin {
  to {
    transform: rotate(1turn);
  }
}

@keyframes execution-live-pulse {
  from {
    opacity: 0.45;
  }
}
</style>
