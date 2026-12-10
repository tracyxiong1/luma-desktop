from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'shell'))
from actions import ActionError, DockActions
from workspace_actions import WorkspaceActions


class WorkspaceIntentTests(unittest.TestCase):
    def setUp(self):
        self.registration=DockActions()
        self.registration.register('epoch-one',1,True)
        self.actions=WorkspaceActions(self.registration)
        self.state=dict(revision='7',active='1',entries=[dict(id='1'),dict(id='2')])

    def test_original_revision_cannot_be_replaced_after_workspace_round_trip(self):
        handle=self.actions.begin(self.state,'move','2','9','3')
        changed=dict(self.state,revision='9',active='1')
        with self.assertRaisesRegex(ActionError,'workspace_changed'):
            self.actions.finish(handle,changed,'4')
        with self.assertRaisesRegex(ActionError,'press_unavailable'):
            self.actions.finish(handle,self.state,'4')

    def test_focus_updates_do_not_retarget_a_captured_window(self):
        handle=self.actions.begin(self.state,'move','2','9','3')
        action=self.actions.finish(handle,dict(self.state,last_window='10'),'4')
        self.assertEqual(action.message()['action'],dict(type='workspace',revision='7',operation='move',workspace='2',window='9'))
        self.assertEqual(action.message()['trigger'],dict(press='3',release='4'))

    def test_reconnection_cannot_adopt_an_older_press(self):
        handle=self.actions.begin(self.state,'create','','','3')
        self.registration.register('epoch-two',2,True)
        with self.assertRaisesRegex(ActionError,'shell_generation_mismatch'):
            self.actions.finish(handle,self.state,'4')

    def test_accessibility_invocations_share_the_registration_counter(self):
        first=self.actions.accessible(self.state,'switch','2','')
        dock=self.registration.accessible('9')
        self.assertEqual((first.invocation,dock.invocation),('1','2'))
        self.assertNotIn('trigger',first.message())

if __name__=='__main__':unittest.main()
