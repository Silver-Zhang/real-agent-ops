import Vue from 'vue';
import MrTaskPanel from './mr_task_panel.vue';

export default function mountRealAgent() {
  const mount = document.querySelector('[data-real-agent-panel]');
  const layout = mount?.closest('.js-page-layout');
  if (!layout) return null;

  const { mrUrl, ...urls } = mount.dataset;
  return new Vue({
    el: mount,
    name: 'RealAgentMrTaskPanelRoot',
    render(h) {
      return h(MrTaskPanel, {
        props: { mrUrl, urls, currentUsername: window.gon?.current_username ?? '' },
      });
    },
  });
}
