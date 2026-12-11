import { issuePanelProps } from '~/real_agent/issue_panel';
import { resetHTMLFixture, setHTMLFixture } from 'helpers/fixtures';

describe('REAL Agent Issue panel', () => {
  afterEach(() => resetHTMLFixture());

  it('binds the shared MR panel to the currently displayed project and Issue', () => {
    setHTMLFixture('<div data-real-agent-issues-path="/group/repo/-/issues" data-project-path="group/repo"></div>');

    expect(issuePanelProps('other/repo', '7')).toBeNull();
    expect(issuePanelProps('group/repo', '../other')).toBeNull();
    expect(issuePanelProps('group/repo', '7').urls.threadUrl).toBe('/group/repo/-/issues/7/real_agent/thread');
    expect(issuePanelProps('group/repo', '8').urls.stopUrl).toBe('/group/repo/-/issues/8/real_agent/stop');
  });
});
