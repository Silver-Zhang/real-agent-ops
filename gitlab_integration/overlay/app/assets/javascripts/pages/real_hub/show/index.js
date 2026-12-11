import Vue from 'vue';
import RealHub from '~/real_agent/real_hub.vue';
import RealHubDiscussion from '~/real_agent/real_hub_discussion.vue';

const mount = document.querySelector('#js-real-hub');

if (mount) {
  const { apiUrl, homeUrl, origin, projectId } = mount.dataset;
  new Vue({
    el: mount,
    name: 'RealHubRoot',
    render: (h) => (origin
      ? h(RealHubDiscussion, { props: { apiUrl, homeUrl, origin } })
      : h(RealHub, { props: { apiUrl, homeUrl, projectId: Number(projectId) || null } })),
  });
}
