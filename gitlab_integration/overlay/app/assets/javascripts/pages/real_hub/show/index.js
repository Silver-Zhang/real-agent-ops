import Vue from 'vue';
import RealHub from '~/real_agent/real_hub.vue';

const mount = document.querySelector('#js-real-hub');

if (mount) {
  const { apiUrl, projectId } = mount.dataset;
  new Vue({
    el: mount,
    name: 'RealHubRoot',
    render: (h) => h(RealHub, { props: { apiUrl, projectId: Number(projectId) || null } }),
  });
}
