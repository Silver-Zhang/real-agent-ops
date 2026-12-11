// GitLab can switch work items without reloading the project page.
export function issuePanelProps(projectPath, iid) {
  const scope = document.querySelector('[data-real-agent-issues-path]');
  if (!scope || scope.dataset.projectPath !== projectPath || !/^[1-9]\d*$/.test(iid)) return null;

  const mrUrl = `${scope.dataset.realAgentIssuesPath}/${iid}`;
  const progressUrl = `${mrUrl}/real_agent`;
  const urls = { progressUrl };
  ['discussions', 'thread', 'stop', 'pause', 'resume', 'retry'].forEach((action) => {
    urls[`${action}Url`] = `${progressUrl}/${action}`;
  });
  return { mrUrl, urls, issue: true, currentUsername: window.gon?.current_username ?? '' };
}
