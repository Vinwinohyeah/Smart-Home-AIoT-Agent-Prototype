import base64
import copy
import json
import struct
import unittest
import zlib
from datetime import timedelta
from unittest.mock import patch

import test_agent as fixtures
from test_agent import ScriptedModel, finish
from test_core import ARGS, NOW
from laundry.agent import AgentRun, RuleLoop
from laundry.model import ModelError
from laundry.protocol import action
from laundry.residence import normalized_png, public_home, validate_photo_result


def png_fixture(metadata=False):
    def chunk(kind, value):
        return struct.pack('>I',len(value))+kind+value+struct.pack('>I',zlib.crc32(kind+value)&0xffffffff)
    raw=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',8,8,8,6,0,0,0))
    if metadata: raw+=chunk(b'tEXt',b'GPS\x00test-private-metadata')
    raw+=chunk(b'IDAT',zlib.compress((b'\x00'+b'\xaa\xcc\xaa\xff'*8)*8))+chunk(b'IEND',b'')
    return 'data:image/png;base64,'+base64.b64encode(raw).decode()


class ResidenceTests(unittest.TestCase):
    setUp=fixtures.AgentTests.setUp
    control=fixtures.AgentTests.control
    run_agent=fixtures.AgentTests.run_agent

    def house(self, op, **data):
        return self.app.residence_control(dict(operation=op,home_revision=self.app.store.residences()['revision'],**data))

    def add_home(self, name='悉尼的家', timezone='Australia/Sydney', direction='N', latitude=-33.87, longitude=151.21):
        before=self.app.store.residences()['homes']
        state=self.house('save',name=name,home=dict(address='公开测试地址 '+name,unit='测试室号',timezone=timezone,direction=direction,latitude=latitude,longitude=longitude,notes='有顶棚'))
        return next(k for k in state['residences']['homes'] if k not in before)

    def test_free_preferences_persist_and_enter_model_context(self):
        text='我喜欢周末慢慢做家务，不着急时优先自然晾晒。'
        self.control(operation='memory_save',key='personal_notes',value=text,expected=None)
        model=ScriptedModel(action('read_profile'),finish)
        self.run_agent(model)
        self.assertEqual(model.contexts[0]['confirmed_preferences']['personal_notes']['value'],text)
        self.assertNotIn('personal_notes',model.contexts[0]['experimental_defaults'])

    def test_free_preference_update_conflict_delete(self):
        self.control(operation='memory_save',key='personal_notes',value='我喜欢简短的建议',expected=None)
        with self.assertRaises(ValueError): self.control(operation='memory_save',key='personal_notes',value='另一页修改',expected=None)
        self.control(operation='memory_delete',key='personal_notes',expected=self.app.store.profile()['personal_notes'])
        self.assertNotIn('personal_notes',self.app.store.profile())

    def test_model_can_propose_long_freeform_preference(self):
        value='我喜欢自然晾晒。'*60
        self.run_agent(ScriptedModel(action('propose_memory',memory_key='personal_notes',memory_value=value),finish))
        self.assertNotIn('personal_notes',self.app.store.profile())
        self.control(operation='confirm',proposal_id=self.session['pending_changes'][0]['id'])
        self.assertEqual(self.app.store.profile()['personal_notes']['value'],value)

    def test_two_homes_keep_tasks_and_timezones_separate(self):
        syd=self.add_home()
        gz=self.add_home('广州的家','Asia/Shanghai','S',23.12,113.26)
        self.house('select',home_id=syd)
        s=self.app.get_session(None);self.app.store.save(s)
        self.house('select',home_id=gz)
        g=self.app.get_session(None)
        self.assertEqual(self.app.home_for(s)['id'],syd)
        self.assertEqual(self.app.home_for(g)['id'],gz)
        self.assertEqual(self.app.now_for(self.app.home_for(g)).hour,6)
        self.assertEqual(self.app.now_for(self.app.home_for(s)).hour,8)

    def test_unsaved_new_session_retains_selected_home_on_first_post(self):
        h=self.add_home();self.house('select',home_id=h)
        s=self.app.get_session(None)
        fetched=self.app.get_session(s['id'])
        self.assertEqual(fetched['task']['home_id'],h)

    def test_legacy_task_does_not_move_to_new_home(self):
        self.app.store.save(self.session)
        h=self.add_home('广州的家','Asia/Shanghai','S',23.12,113.26);self.house('select',home_id=h)
        old=self.app.get_session(self.session['id'])
        self.assertEqual(self.app.home_for(old)['id'],'sydney-public-01')

    def test_unknown_direction_does_not_inherit_north(self):
        h=self.add_home(direction='')
        home=self.app.store.residences()['homes'][h]
        p=self.app.evaluate(ARGS,home=home)
        self.assertEqual(p['status'],'needs_check')
        self.assertIsNone(p['best'])
        self.assertIsNone(home['balcony']['width_m'])

    def test_unknown_coordinates_cannot_produce_plan(self):
        h=self.add_home(latitude=None,longitude=None)
        with self.assertRaises(ValueError): self.app.evaluate(ARGS,home=self.app.store.residences()['homes'][h])

    def test_unknown_location_allows_recording_feedback_without_fake_weather(self):
        h=self.add_home(latitude=None,longitude=None);self.house('select',home_id=h)
        self.session=self.app.get_session(None);self.session['request']=dict(ARGS)
        self.control(operation='feedback',feedback='hanging')
        self.assertEqual(self.session['last_review']['weather']['label'],'天气暂不可用')

    def test_candidate_invalidated_by_home_changes(self):
        h=self.add_home();self.house('select',home_id=h)
        self.session=self.app.get_session(None);self.session['request']=dict(ARGS)
        self.run_agent(ScriptedModel(action('evaluate_laundry'),finish))
        p=self.session['candidates'][0]
        self.house('save',home_id=h,name='悉尼的家',home=dict(address='更正后的地址',timezone='Australia/Sydney',direction='S',latitude=-33.87,longitude=151.21))
        with self.assertRaises(ValueError): self.control(operation='adopt',plan_id=p['id'])

    def test_running_task_freezes_home_and_context_redacts_address(self):
        h=self.add_home();self.house('select',home_id=h)
        self.session=self.app.get_session(None);self.session['request']=dict(ARGS)
        self.control(operation='feedback',feedback='hanging')
        self.house('save',home_id=h,name='悉尼的家',home=dict(address='更正后的地址',timezone='Australia/Sydney',direction='S',latitude=-33.87,longitude=151.21))
        home=self.app.home_for(self.session)
        self.assertEqual(home['direction'],'N')
        run=AgentRun(self.app,self.session,ARGS,'',RuleLoop())
        context=run.context()
        self.assertNotIn('测试室号',json.dumps(context,ensure_ascii=False))
        self.assertNotIn('公开测试地址',json.dumps(context,ensure_ascii=False))

    def test_home_edit_conflict_and_invalid_timezone(self):
        self.add_home()
        with self.assertRaises(ValueError): self.app.residence_control(dict(operation='select',home_id='sydney-public-01',home_revision=0))
        with self.assertRaises(ValueError): self.add_home(timezone='wrong/timezone')
        with self.assertRaises(ValueError): self.add_home(latitude=float('nan'))

    def test_png_metadata_removed_and_bad_files_rejected(self):
        data=normalized_png(png_fixture(metadata=True))
        self.assertNotIn(b'GPS',data)
        with self.assertRaises(ValueError): normalized_png('data:image/png;base64,'+base64.b64encode(b'%PDFbad').decode())
        with self.assertRaises(ValueError): normalized_png('data:image/png;base64,broken')

    def test_uploads_are_isolated_between_homes(self):
        a=self.add_home();b=self.add_home('广州的家','Asia/Shanghai','S',23.12,113.26)
        photo=self.house('upload',home_id=a,kind='balcony',image=png_fixture())['photo']
        self.assertEqual(self.house('photos',home_id=b)['photos'],[])
        with self.assertRaises(ValueError): self.house('photo_get',home_id=b,photo_id=photo['id'])

    def test_image_analysis_requires_consent_and_does_not_auto_confirm(self):
        h=self.add_home();p=self.house('upload',home_id=h,kind='balcony',image=png_fixture())['photo']
        answer=dict(summary='可见顶棚',visible_features=['有顶棚'],unknowns=['无法确定朝向'],question='能否补充户型图？',direction='N',direction_evidence='错误推测')
        self.app.jobs['photo']={'status':'running'}
        with patch.object(self.app.model,'complete',return_value=answer) as complete:
            self.app.run_job('photo',self.session,dict(photo_id=p['id'],consent=False),'photo_analysis')
            complete.assert_not_called()
            self.assertEqual(self.app.jobs['photo']['status'],'error')
            self.app.jobs['photo']={'status':'running'}
            self.app.run_job('photo',self.session,dict(photo_id=p['id'],consent=True),'photo_analysis')
        result=self.app.store.photo(p['id'])
        self.assertIsNone(result['analysis']['direction'])
        self.assertEqual(self.app.store.residences()['homes'][h]['photo_observations'],[])
        self.house('confirm_photo',home_id=h,photo_id=p['id'])
        self.assertEqual(len(self.app.store.residences()['homes'][h]['photo_observations']),1)
        self.house('photo_remove',home_id=h,photo_id=p['id'])
        self.assertEqual(self.app.store.residences()['homes'][h]['photo_observations'],[])
        self.house('photo_restore',home_id=h,photo_id=p['id'])
        self.assertFalse(self.app.store.photo(p['id'])['removed'])

    def test_photo_timeout_preserves_image(self):
        h=self.add_home();p=self.house('upload',home_id=h,kind='floorplan',image=png_fixture())['photo']
        self.app.jobs['photo']={'status':'running'}
        with patch.object(self.app.model,'complete',side_effect=ModelError('超时')):
            self.app.run_job('photo',self.session,dict(photo_id=p['id'],consent=True),'photo_analysis')
        self.assertEqual(self.app.jobs['photo']['status'],'error')
        self.assertIsNone(self.app.store.photo(p['id'])['analysis'])
        self.assertTrue((self.app.runtime/'photos'/(p['id']+'.png')).exists())

    def test_bad_model_image_results_rejected(self):
        with self.assertRaises(ValueError): validate_photo_result({'summary':'伪造'},'floorplan')

    def test_lookup_requires_explicit_submission(self):
        with self.assertRaises(ValueError): self.house('lookup',address='Sydney')
        with patch('laundry.server.geocode',return_value={'results':[]}) as lookup:
            self.house('lookup',address='Sydney',unit='private',consent=True)
        self.assertEqual(lookup.call_args[0][0],'Sydney')
