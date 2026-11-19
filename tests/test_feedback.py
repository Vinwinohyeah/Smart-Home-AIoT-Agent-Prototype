import copy
from datetime import timedelta
from unittest.mock import patch

import unittest
import test_agent as fixtures
from test_agent import ScriptedModel
from test_core import ARGS, NOW
from laundry.feedback import reassess
from laundry.protocol import action
from laundry.weather import WeatherError


class FeedbackTests(unittest.TestCase):
    setUp = fixtures.AgentTests.setUp
    control = fixtures.AgentTests.control
    run_agent = fixtures.AgentTests.run_agent

    def start(self, phase='hanging'):
        self.control(operation='feedback', feedback=phase)

    def test_late_start_uses_actual_time_not_original_plan(self):
        self.app.now = lambda: NOW.replace(hour=14)
        self.start('washing')
        review = self.session['last_review']
        self.assertIn('不要继续依赖', review['summary'])
        self.assertIn('15:15', review['reason'])
        self.assertIsNone(review['schedule'])

    def test_execution_request_frozen(self):
        self.start()
        self.session['request']['item'] = 'clothes'
        review = reassess(self.app, self.session)
        self.assertEqual(review['request']['item'], 'cover')

    def test_damp_generates_checkpoint_not_dry_percentage(self):
        self.app.now = lambda: NOW.replace(hour=11)
        self.start()
        self.control(operation='feedback', feedback='damp')
        review = self.session['last_review']
        self.assertIsNotNone(review['checkpoint'])
        self.assertIsNone(review['schedule'])
        self.assertIn('不是保证干透', review['reason'])
        self.assertEqual(self.session['task']['status'], 'hanging')

    def test_actual_rain_overrides_sunny_forecast(self):
        self.start()
        self.control(operation='feedback', feedback='rain', can_handle='yes')
        self.assertIn('现在先把衣物移到', self.session['last_review']['summary'])
        self.assertIn('现场情况', self.session['last_review']['reason'])

    def test_unavailable_rain_no_claim_of_action_or_reminder(self):
        self.start()
        self.control(operation='feedback', feedback='rain', can_handle='no')
        self.assertIn('回家后先检查', self.session['last_review']['summary'])
        self.assertIn('若确实淋雨', self.session['last_review']['summary'])
        self.assertEqual(self.session['task']['status'], 'hanging')

    def test_no_dryer_confirmed(self):
        self.control(operation='memory_save', key='has_dryer', value='no', expected=None)
        self.start()
        self.control(operation='feedback', feedback='rain')
        self.assertIn('没有烘干机', self.session['last_review']['summary'])
        self.assertNotIn('可转入烘干机', self.session['last_review']['summary'])

    def test_weather_outage_keeps_observation_and_local_advice(self):
        self.session['request']['weather_mode'] = 'live'
        with patch.object(self.app.weather, 'get', side_effect=WeatherError('离线')):
            self.start()
            self.control(operation='feedback', feedback='rain', can_handle='yes')
        self.assertEqual(self.session['task']['environment']['feedback'], 'rain')
        self.assertIn('现在先把衣物移到', self.session['last_review']['summary'])
        self.assertEqual(self.session['last_review']['weather']['label'], '天气暂不可用')

    def test_future_feedback_rejected_atomically(self):
        self.start()
        old = copy.deepcopy(self.session)
        with self.assertRaises(ValueError):
            self.control(operation='feedback', feedback='damp', occurred_at=(NOW + timedelta(minutes=1)).isoformat())
        self.assertEqual(self.app.store.get(self.session['id'], ARGS), old)

    def test_out_of_order_feedback_rejected(self):
        self.start()
        with self.assertRaises(ValueError):
            self.control(operation='feedback', feedback='damp', occurred_at=(NOW - timedelta(hours=1)).isoformat())

    def test_damp_before_hanging_rejected(self):
        self.start('washing')
        with self.assertRaises(ValueError):
            self.control(operation='feedback', feedback='damp')

    def test_dry_is_not_auto_collected(self):
        self.app.now = lambda: NOW.replace(hour=11)
        self.start()
        self.control(operation='feedback', feedback='dry')
        self.assertIn('可以收回', self.session['last_review']['summary'])
        self.assertEqual(self.session['task']['status'], 'hanging')
        self.control(operation='status', status='completed')
        self.assertIsNone(self.session['last_review'])

    def test_temporary_availability_does_not_write_memory(self):
        self.app.now = lambda: NOW.replace(hour=11)
        self.start()
        self.control(operation='feedback', feedback='availability', available_until='2026-09-26T11:10:00+10:00')
        self.assertEqual(self.session['last_review']['checkpoint'][11:16], '11:10')
        self.assertEqual(self.app.store.profile(), {})

    def test_completed_task_rejects_feedback(self):
        self.start()
        self.control(operation='status', status='completed')
        with self.assertRaises(ValueError):
            self.control(operation='feedback', feedback='damp')

    def test_model_feedback_proposal_requires_confirm_and_reassesses(self):
        self.start()
        end = action('answer'); end['message'] = '请确认现场情况。'
        self.run_agent(ScriptedModel(action('propose_feedback', feedback='rain', can_handle='no'), end))
        self.assertNotIn('environment', self.session['task'])
        self.control(operation='confirm', proposal_id=self.session['pending_changes'][0]['id'])
        self.assertIn('回家后先检查', self.session['last_review']['summary'])

    def test_model_reads_review_as_tool_evidence(self):
        self.start()
        def answer(context):
            review = context['tool_results'][0]['output']['reviews'][0]
            a = action('answer'); a['message'] = review['summary']; a['evidence_ids'] = [review['id']]
            return a
        run, text, plan, trace = self.run_agent(ScriptedModel(action('assess_progress'), answer))
        self.assertIn('R-', text)
        self.assertIsNone(plan)
        self.assertEqual(trace[0]['tool'], 'assess_progress')

    def test_stale_observation_is_not_current_rain(self):
        self.start()
        self.control(operation='feedback', feedback='rain', can_handle='yes')
        self.app.now = lambda: NOW.replace(hour=11)
        self.control(operation='review')
        self.assertTrue(any('超过 60' in w for w in self.session['last_review']['warnings']))
        self.assertNotIn('你报告现场下雨', self.session['last_review']['reason'])

    def test_expired_wash_timer_does_not_auto_hang(self):
        self.start('washing')
        self.app.now = lambda: NOW + timedelta(hours=2)
        self.control(operation='review')
        self.assertIn('先确认洗衣机', self.session['last_review']['summary'])
        self.assertEqual(self.session['task']['status'], 'washing')

    def test_later_rain_invalidates_previous_dry_observation(self):
        self.app.now = lambda: NOW.replace(hour=10)
        self.start()
        self.control(operation='feedback', feedback='dry')
        self.app.now = lambda: NOW.replace(hour=10, minute=10)
        self.control(operation='feedback', feedback='rain')
        self.app.now = lambda: NOW.replace(hour=12)
        self.control(operation='feedback', feedback='sun')
        self.assertNotIn('你已检查干透，可以收回', self.session['last_review']['summary'])

    def test_dry_when_unavailable_does_not_urge_immediate_collection(self):
        self.app.now = lambda: NOW.replace(hour=11)
        self.start()
        self.control(operation='feedback', feedback='dry', can_handle='no')
        self.assertIn('现在无法处理', self.session['last_review']['summary'])

    def test_old_running_task_can_be_reviewed_without_new_fields(self):
        self.session['task'].update(status='hanging', hanging_at=NOW.isoformat())
        review = reassess(self.app, self.session)
        self.assertTrue(review['id'].startswith('R-'))

    def test_model_failure_preserves_new_review(self):
        from laundry.model import ModelError
        self.start()
        run, text, plan, trace = self.run_agent(ScriptedModel(action('assess_progress'), ModelError('模拟超时')))
        self.assertIn('已完成进度评估', text)
        self.assertIsNotNone(self.session['last_review'])

    def test_recent_tasks_survive_new_session(self):
        self.control(operation='constraints', goal='第一件任务', deadline='')
        original = self.session['id']
        other = self.app.store.get(None, ARGS)
        self.app.store.save(other)
        self.assertIn(original, {x['id'] for x in self.app.store.recent()})

    def test_rules_hypothetical_status_does_not_propose_execution(self):
        from laundry.agent import RuleLoop
        run, text, plan, trace = self.run_agent(RuleLoop(), message='如果已经开始洗，接下来怎么办？')
        self.assertFalse(any(x['kind']=='status' for x in self.session['pending_changes']))
