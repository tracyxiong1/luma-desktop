import unittest

from shell.menu_label import workspace_summaries


class WorkspaceSummaryTests(unittest.TestCase):
    def setUp(self):
        self.first = dict(id=1, role='application', workspace='1', mapped=True, visible=True,
                          minimized=False, title='Private document.txt')
        self.files = dict(desktop_id='org.luma.Files.desktop', name='Files',
                          identity_source='session_launch', root_window_ids=[1])
        self.state = dict(overview=dict(scope='workspace', active_workspace='1', workspaces=['1', '2', '3']),
                          applications=[self.files], windows=[self.first])

    def test_count_mapped_roots_on_all_displays_and_ignore_children_and_stale_entries(self):
        self.files.update(root_window_ids=[1, 2, 4, 5, 6, 7])
        self.state['windows'].extend([
            dict(self.first, id=2, workspace='2', visible=False, display=2),
            dict(self.first, id=3, parent=1),
            dict(self.first, id=4, mapped=False),
            dict(self.first, id=5, role='shell'),
            dict(self.first, id=6, workspace='8'),
        ])
        result = workspace_summaries(self.state, lambda context, name: '文件管理器')
        self.assertEqual(result, {
            '1': dict(count=1, primary='文件管理器'),
            '2': dict(count=1, primary='文件管理器'),
            '3': dict(count=0, primary=''),
        })

    def test_window_titles_and_concealed_apps_never_become_desktop_labels(self):
        for window, app in [
            (self.first, dict(self.files, identity_source='window', name=self.first['title'])),
            (self.first, dict(self.files, desktop_id=None)),
            (dict(self.first, visible=False), self.files),
            (dict(self.first, minimized=True), self.files),
            (dict(self.first, workspace='2', minimized=True, visible=False), self.files),
        ]:
            self.state.update(windows=[window], applications=[app])
            self.assertEqual(workspace_summaries(self.state)[window['workspace']], dict(count=1, primary=''))

    def test_more_windows_win_and_ties_stay_stable(self):
        notes = dict(desktop_id='org.luma.Notes.desktop', name='Luma Notes',
                     identity_source='portal_launch', root_window_ids=[2])
        self.state['windows'].extend([dict(self.first, id=2), dict(self.first, id=3)])
        self.state['applications'].append(notes)
        self.assertEqual(workspace_summaries(self.state)['1'], dict(count=2, primary='Files'))
        self.state['applications'].append(dict(notes, root_window_ids=[3]))
        self.assertEqual(workspace_summaries(self.state)['1'], dict(count=3, primary='Luma Notes'))

    def test_no_workspace_data_outside_workspace_overview(self):
        for overview in (None, {}, dict(scope='application', workspaces=['1'])):
            self.state['overview'] = overview
            self.assertEqual(workspace_summaries(self.state), {})
