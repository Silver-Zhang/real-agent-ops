<script>
import { s__, sprintf } from '~/locale';
import TimeAgoTooltip from '~/vue_shared/components/time_ago_tooltip.vue';

const STAGES = {
  checking_mr: s__('RealAgent|Checking merge request'),
  checking_issue: s__('RealAgent|Checking issue'),
  selecting_route: s__('RealAgent|Selecting execution settings'),
  preparing_worker: s__('RealAgent|Preparing workspace'),
  running_agent: s__('RealAgent|Running agent'),
  waiting_compute: s__('RealAgent|Waiting for compute resources'),
  running_compute: s__('RealAgent|Running computation'),
  waiting_retry: s__('RealAgent|Waiting to retry'),
  manual_retry: s__('RealAgent|Manual retry requested'),
  pause_requested: s__('RealAgent|Waiting for a safe checkpoint'),
  stop_requested: s__('RealAgent|Stop requested'),
  agent_update: s__('RealAgent|Agent update'),
};

const ACTIVITIES = {
  inspect_diff: s__('RealAgent|Inspecting the merge request diff'),
  inspect_ci: s__('RealAgent|Reviewing pipeline results'),
  compare_versions: s__('RealAgent|Comparing versions'),
  verify_finding: s__('RealAgent|Checking evidence for a finding'),
  prepare_check: s__('RealAgent|Preparing a build or test'),
  confirmed_finding: s__('RealAgent|Agent confirmed a finding'),
  unconfirmed_finding: s__('RealAgent|Agent could not confirm a finding'),
  build_passed: s__('RealAgent|Agent reported that the build passed'),
  build_failed: s__('RealAgent|Agent reported that the build failed'),
  tests_result: s__('RealAgent|Agent reported test results'),
  writing_summary: s__('RealAgent|Writing the summary'),
};

export default {
  name: 'RealAgentActivityEvent',
  components: { TimeAgoTooltip },
  props: {
    event: { type: Object, required: true },
    current: { type: Boolean, required: false, default: false },
    showTime: { type: Boolean, required: false, default: false },
  },
  computed: {
    title() {
      const { stage, activity } = this.event;
      if (stage === 'agent_update' && Object.hasOwn(ACTIVITIES, activity)) {
        return ACTIVITIES[activity];
      }
      return Object.hasOwn(STAGES, stage) ? STAGES[stage] : s__('RealAgent|Progress updated');
    },
    testResult() {
      const { stage, activity, passed, failed } = this.event;
      if (
        stage === 'agent_update' &&
        activity === 'tests_result' &&
        [passed, failed].every((value) => Number.isSafeInteger(value) && value >= 0)
      ) {
        return sprintf(s__('RealAgent|%{passed} passed, %{failed} failed'), {
          passed,
          failed,
        });
      }
      return '';
    },
    retryLabel() {
      const { retry, reason } = this.event;
      const label =
        reason === 'rate_limit'
          ? s__('RealAgent|Retry %{retry} after a temporary rate limit.')
          : s__('RealAgent|Retry %{retry} after the response stream was interrupted.');
      return sprintf(label, { retry });
    },
    retryTime() {
      return new Date(this.event.retry_at * 1000).toISOString();
    },
  },
  i18n: {
    scheduled: s__('RealAgent|Retry scheduled'),
    previousFailure: s__('RealAgent|Previous failure'),
  },
};
</script>

<template>
  <div>
    <div class="gl-flex gl-flex-wrap gl-items-baseline gl-gap-x-3 gl-text-sm">
      <span :class="{ 'gl-font-bold': current }">{{ title }}</span>
      <span v-if="testResult" class="gl-text-subtle">{{ testResult }}</span>
      <time-ago-tooltip
        v-if="showTime && event.at"
        :time="event.at"
        class="gl-text-sm gl-text-subtle"
      />
    </div>
    <p v-if="event.stage === 'manual_retry' && event.reason" class="gl-mb-0 gl-mt-1 gl-text-sm">
      {{ $options.i18n.previousFailure }} <code>{{ event.reason }}</code>
    </p>
    <div v-if="event.stage === 'waiting_retry'" class="gl-mt-1 gl-text-sm gl-text-subtle">
      {{ retryLabel }}
      <div v-if="event.retry_at">
        {{ $options.i18n.scheduled }}
        <time-ago-tooltip :time="retryTime" />
      </div>
    </div>
  </div>
</template>
