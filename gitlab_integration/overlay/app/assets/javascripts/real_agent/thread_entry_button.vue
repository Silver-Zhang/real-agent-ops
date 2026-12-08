<script>
import { GlButton } from '@gitlab/ui';
import { getIdFromGraphQLId } from '~/graphql_shared/utils';
import { s__ } from '~/locale';

export default {
  name: 'RealAgentThreadEntryButton',
  components: { GlButton },
  props: {
    noteId: { type: [Number, String], required: true },
  },
  computed: {
    eligibleNoteId() {
      if (!document.querySelector('#real-agent-rail, [data-real-agent-panel]')) return null;

      const id = String(this.noteId);
      const value = Number(id.startsWith('gid://') ? getIdFromGraphQLId(id) : id);
      return Number.isSafeInteger(value) && value > 0 ? value : null;
    },
  },
  methods: {
    openThread() {
      document.dispatchEvent(
        new CustomEvent('real-agent-open-thread', { detail: this.eligibleNoteId }),
      );
    },
  },
  label: s__('RealAgent|Open discussion in REAL Agent'),
};
</script>

<template>
  <gl-button
    v-if="eligibleNoteId"
    category="tertiary"
    size="small"
    icon="comment-dots"
    :title="$options.label"
    :aria-label="$options.label"
    data-testid="real-agent-origin-thread"
    @click="openThread"
  />
</template>
