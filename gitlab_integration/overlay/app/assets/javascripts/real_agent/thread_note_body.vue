<script>
import { GlButton } from '@gitlab/ui';
import { MountingPortal } from 'portal-vue';
import ImageLightbox from '~/behaviors/components/image_lightbox.vue';
import LazyLoader from '~/lazy_loader';
import { s__ } from '~/locale';
import SafeHtml from '~/vue_shared/directives/safe_html';
import { isShortMessage } from './thread_messages';

export default {
  name: 'RealAgentThreadNoteBody',
  components: { GlButton, ImageLightbox, MountingPortal },
  directives: { SafeHtml },
  props: { html: { type: String, required: true } },
  data() {
    return { expanded: false, isLong: false, isBubble: false, images: [], observer: null };
  },
  watch: {
    html() {
      this.$nextTick(this.updateBody);
    },
  },
  mounted() {
    this.observer = new ResizeObserver(this.measure);
    this.observer.observe(this.$refs.viewport);
    this.observer.observe(this.$refs.content);
    window.addEventListener('resize', this.measure);
    this.updateBody();
  },
  beforeDestroy() {
    this.observer?.disconnect();
    window.removeEventListener('resize', this.measure);
  },
  methods: {
    updateBody() {
      const { content } = this.$refs;
      if (!content) return;

      const paragraph = content.firstElementChild;
      this.isBubble =
        content.childElementCount === 1 &&
        paragraph.matches('p') &&
        !paragraph.querySelector('br, img, picture, video, audio, iframe, .media-container') &&
        isShortMessage(paragraph.textContent.replace(/\s+/g, ' '));

      content
        .querySelectorAll('img.lazy[data-src]')
        .forEach((image) => LazyLoader.loadImage(image));
      this.measure();
    },
    ensureFocusedElementVisible(event) {
      if (
        event.target.getBoundingClientRect().bottom >
        this.$refs.viewport.getBoundingClientRect().bottom
      ) {
        this.expanded = true;
      }
    },
    measure() {
      const { viewport } = this.$refs;
      if (viewport) this.isLong = viewport.scrollHeight > viewport.clientHeight + 1;
    },
    openImage(event) {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const image = event.target.closest('a.no-attachment-icon')?.querySelector('img');
      if (!image || !image.parentElement.href) return;
      event.preventDefault();
      this.images = [{ imageSrc: image.parentElement.href, imageAlt: image.alt }];
    },
  },
  safeHtmlConfig: { ADD_TAGS: ['gl-emoji', 'copy-code'] },
  i18n: {
    expand: s__('RealAgent|Show full message'),
    collapse: s__('RealAgent|Collapse message'),
  },
};
</script>

<template>
  <div class="gl-min-w-0">
    <div
      ref="viewport"
      class="real-agent-note-viewport gl-overflow-x-auto"
      :class="{
        'real-agent-note-collapsed': !expanded,
        'real-agent-message-bubble': isBubble,
      }"
      @click="openImage"
      @focusin="ensureFocusedElementVisible"
    >
      <div
        ref="content"
        v-safe-html:[$options.safeHtmlConfig]="html"
        class="md gl-break-words"
      ></div>
    </div>
    <gl-button
      v-if="expanded || isLong"
      variant="link"
      size="small"
      :aria-expanded="String(expanded)"
      data-testid="real-agent-expand-message"
      @click="expanded = !expanded"
    >
      {{ expanded ? $options.i18n.collapse : $options.i18n.expand }}
    </gl-button>
    <mounting-portal v-if="images.length" mount-to="body" append>
      <image-lightbox visible :images="images" @change="images = []" />
    </mounting-portal>
  </div>
</template>

<style scoped>
.real-agent-note-collapsed {
  max-height: 14rem;
  overflow-y: hidden;
}

.real-agent-note-viewport ::v-deep table {
  display: block;
  max-width: 100%;
  overflow-x: auto;
}

.real-agent-note-viewport ::v-deep img {
  max-width: 100%;
}
</style>
