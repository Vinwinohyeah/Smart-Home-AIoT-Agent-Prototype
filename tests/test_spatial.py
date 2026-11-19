import copy
import unittest
from unittest.mock import patch
import test_residence as fixtures
from laundry import spatial, captures
from laundry.model import ModelError


def result():
    return dict(quality=dict(lighting='daylight',weather='unknown',visibility='clear',can_draw=True,reason='结构可见',issues=[],retake_tip='白天补拍连接处'),summary='同一阳台',alignment='两个相反视角',features=[dict(label='玻璃护栏',views=[1,2])],unknowns=['尺寸未测量'],question='能补拍连接处吗？',
                plan=dict(status='partial',layout_note='连接待确认',areas=[dict(label='可见通道',points=[dict(x=10,y=10),dict(x=90,y=10),dict(x=90,y=90),dict(x=10,y=90)],views=[1,2])],
                          elements=[dict(label='玻璃护栏',kind='glass',points=[dict(x=10,y=10),dict(x=90,y=10)],confidence='observed',views=[1,2])]))


class SpatialTests(unittest.TestCase):
    setUp=fixtures.ResidenceTests.setUp
    house=fixtures.ResidenceTests.house
    add_home=fixtures.ResidenceTests.add_home

    def group(self,h=None):
        h=h or self.add_home()
        ps=[self.house('upload',home_id=h,kind='balcony',image=fixtures.png_fixture())['photo']['id'] for _ in range(3)]
        return self.house('capture_group',home_id=h,photo_ids=ps)['capture']

    def test_batch_limits_atomic_validation_and_metadata_strip(self):
        h=self.add_home()
        for images in ([],[fixtures.png_fixture()]*4,[fixtures.png_fixture(),'bad']):
            with self.assertRaises(ValueError): self.house('capture_upload',home_id=h,images=images)
        self.assertEqual(self.app.store.captures(h),[])
        c=self.house('capture_upload',home_id=h,images=[fixtures.png_fixture(True)]*3)['capture']
        self.assertEqual(len(c['views']),3)
        for p in captures.paths(self.app,c): self.assertNotIn(b'GPS',p.read_bytes())

    def test_no_video_photo_mix(self):
        h=self.add_home()
        with self.assertRaises(ValueError): self.house('capture_upload',home_id=h,images=[fixtures.png_fixture()],video='video')

    def test_group_ownership_duplicate_and_restore(self):
        c=self.group();h=self.add_home('其他住宅')
        with self.assertRaises(ValueError): self.house('capture_group',home_id=h,photo_ids=[v['photo_id'] for v in c['views']])
        with self.assertRaises(ValueError): self.house('capture_group',home_id=c['home_id'],photo_ids=[c['views'][0]['photo_id']]*2)
        with self.assertRaises(ValueError): self.house('capture_frame',home_id=h,capture_id=c['id'],index=0)
        self.house('capture_remove',home_id=c['home_id'],capture_id=c['id'])
        with self.assertRaises(ValueError): captures.analyze(self.app,dict(home_id=c['home_id'],capture_id=c['id'],consent=True))
        self.house('capture_restore',home_id=c['home_id'],capture_id=c['id'])
        self.assertEqual(len(captures.paths(self.app,c)),3)

    def test_joint_model_sees_all_views_without_private_address(self):
        c=self.group();data=dict(home_id=c['home_id'],capture_id=c['id'],consent=True)
        with patch.object(self.app.vision,'complete',return_value=result()) as model:
            out=captures.analyze(self.app,data)
        args=model.call_args[0]
        self.assertEqual(len(args[3]),3)
        self.assertEqual(len(args[0]['views']),3)
        self.assertNotIn('公开测试地址',str(args[0]))
        self.assertTrue(args[0]['same_balcony']);self.assertIn('非按比例',out['svg'])
        self.assertEqual(self.app.store.residences()['homes'][c['home_id']]['photo_observations'],[])
        self.house('capture_confirm',home_id=c['home_id'],capture_id=c['id'],capture_revision=out['revision'])
        self.house('photo_remove',home_id=c['home_id'],photo_id=c['views'][0]['photo_id'])
        self.assertEqual(self.app.store.residences()['homes'][c['home_id']]['photo_observations'],[])
        with self.assertRaises(ValueError): captures.paths(self.app,c)

    def test_consent_timeout_and_stale_confirmation(self):
        c=self.group();data=dict(home_id=c['home_id'],capture_id=c['id'],consent=False)
        with patch.object(self.app.vision,'complete') as model:
            with self.assertRaises(ValueError): captures.analyze(self.app,data)
            model.assert_not_called()
        data['consent']=True
        with patch.object(self.app.vision,'complete',side_effect=ModelError('timeout')):
            with self.assertRaises(ModelError): captures.analyze(self.app,data)
        self.assertIsNone(self.app.store.capture(c['id'])['analysis'])
        with patch.object(self.app.vision,'complete',return_value=result()): out=captures.analyze(self.app,data)
        with self.assertRaises(ValueError): self.house('capture_confirm',home_id=c['home_id'],capture_id=c['id'],capture_revision=0)

    def test_geometry_invalid_citations_injection_and_nonfinite(self):
        a=result();a['features'][0]['views']=[4]
        with self.assertRaises(ValueError): spatial.validate(a,3)
        a=result();a['plan']['areas'][0]['points'][0]['x']=float('nan')
        with self.assertRaises(ValueError): spatial.validate(a,3)
        a=result();a['plan']['areas'][0]['points']=[dict(x=10,y=10),dict(x=90,y=90),dict(x=90,y=10),dict(x=10,y=90)]
        with self.assertRaises(ValueError): spatial.validate(a,3)
        a=result();a['plan']['elements'][0]['label']='<script>alert(1)</script>'
        svg=spatial.render_svg(spatial.validate(a,3))
        self.assertNotIn('<script>',svg);self.assertIn('&lt;script&gt;',svg)

    def test_non_balcony_has_no_fabricated_plan(self):
        a=result();a['plan']=dict(status='insufficient',layout_note='不是阳台',areas=[],elements=[])
        spatial.validate(a,3)
        a['plan']['areas']=result()['plan']['areas']
        with self.assertRaises(ValueError): spatial.validate(a,3)

    def test_actual_video_duration_checked_and_original_erased(self):
        import tempfile,json,base64
        from pathlib import Path
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);helper=root/'helper';helper.touch()
            encoded='data:video/mp4;base64,'+base64.b64encode(b'invalid-video').decode()
            for duration in (31,0,float('inf')):
                with patch('laundry.spatial.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(dict(duration=duration,frames=[])))):
                    with self.assertRaises(ValueError): spatial.extract_video(encoded,root,helper)
                self.assertFalse((root/'source.mov').exists())

    def test_poor_weather_visibility_blocks_even_model_proposed_plan(self):
        for lighting,weather in [('night_like','unknown'),('daylight','fog_like'),('daylight','rain_visible')]:
            a=result();a['quality'].update(lighting=lighting,weather=weather,visibility='poor')
            out=spatial.validate(a,3)
            self.assertEqual(out['plan']['status'],'insufficient')
            self.assertEqual(out['plan']['areas'],[])
            self.assertFalse(out['quality']['can_draw'])
        a=result();a['quality']['weather']='overcast_like'
        self.assertEqual(spatial.validate(a,3)['plan']['status'],'partial')

    def test_user_rejection_removes_drawing_and_confirmed_observations(self):
        c=self.group();data=dict(home_id=c['home_id'],capture_id=c['id'],consent=True)
        with patch.object(self.app.vision,'complete',return_value=result()): c=captures.analyze(self.app,data)
        self.house('capture_confirm',home_id=c['home_id'],capture_id=c['id'],capture_revision=c['revision'])
        self.house('capture_reject',home_id=c['home_id'],capture_id=c['id'],capture_revision=c['revision'])
        self.assertIsNone(self.app.store.capture(c['id'])['svg'])
        self.assertEqual(self.app.store.residences()['homes'][c['home_id']]['photo_observations'],[])
        with self.assertRaises(ValueError): self.house('capture_confirm',home_id=c['home_id'],capture_id=c['id'],capture_revision=c['revision']+1)

    def test_partial_coverage_preserves_supported_region(self):
        a=result();a['quality'].update(visibility='limited',can_draw=True,reason='右侧未拍全，通道清楚')
        out=spatial.validate(a,3)
        self.assertEqual(out['plan']['status'],'partial')
        self.assertTrue(out['plan']['areas'])
        a['quality']['can_draw']=False
        self.assertEqual(spatial.validate(a,3)['plan']['areas'],[])

    def test_correction_reanalysis_requires_new_confirmation(self):
        c=self.group();data=dict(home_id=c['home_id'],capture_id=c['id'],consent=True)
        with patch.object(self.app.vision,'complete',return_value=result()): c=captures.analyze(self.app,data)
        self.house('capture_confirm',home_id=c['home_id'],capture_id=c['id'],capture_revision=c['revision'])
        data['correction']='绿色墙位于通道末端'
        with patch.object(self.app.vision,'complete',return_value=result()) as model: c=captures.analyze(self.app,data)
        self.assertEqual(model.call_args[0][0]['user_clarification'],data['correction'])
        self.assertEqual(c['correction'],data['correction'])
        self.assertEqual(self.app.store.residences()['homes'][c['home_id']]['photo_observations'],[])
        data['correction']='x'*1501
        with self.assertRaises(ValueError): captures.analyze(self.app,data)

    def test_dense_video_frames_accepted_and_bounded(self):
        import tempfile,json,base64
        from pathlib import Path
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);helper=root/'helper';helper.touch()
            encoded='data:video/mp4;base64,'+base64.b64encode(b'video-fixture').decode()
            frames=[]
            for i in range(24):
                name=f'frame-{i+1}.png';(root/name).write_bytes(b'fixture');frames.append(dict(file=name,seconds=i))
            for count in (24,25):
                meta=dict(duration=27,frames=frames if count==24 else frames+[dict(file='frame-25.png',seconds=25)])
                with patch('laundry.spatial.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(meta))):
                    if count==24: self.assertEqual(len(spatial.extract_video(encoded,root,helper)['frames']),24)
                    else:
                        with self.assertRaises(ValueError): spatial.extract_video(encoded,root,helper)
