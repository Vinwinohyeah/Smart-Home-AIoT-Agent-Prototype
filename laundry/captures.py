"""One residential balcony, multiple evidence collections; originals are preserved."""
import base64
import shutil
import tempfile
import uuid
from .residence import normalized_png
from . import spatial


def control(app, data, config):
    op, home_id = data['operation'], data['home_id']
    if op == 'captures': return {'captures': app.store.captures(home_id)}
    if op == 'capture_frame':
        c=owned(app,data)
        n=data.get('index')
        if type(n) is not int or not 0<=n<len(c['views']): raise ValueError('视角不存在')
        path=paths(app,c)[n]
        return {'image':'data:image/png;base64,'+base64.b64encode(path.read_bytes()).decode()}
    if app.active: raise ValueError('请等待当前分析完成后再修改阳台资料')
    if op in ('capture_upload','capture_group'):
        if len([c for c in app.store.captures(home_id) if not c.get('removed')])>=12: raise ValueError('最多保留12组阳台资料，请先移除旧组')
        cid=str(uuid.uuid4())
        capture={'id':cid,'home_id':home_id,'balcony_id':home_id+'-balcony','label':'同一个阳台',
                 'created_at':app.now().isoformat(),'analysis':None,'removed':False,'revision':0,'views':[],'source':'photos'}
        photos=[]
        if op == 'capture_group':
            ids=data.get('photo_ids')
            if not isinstance(ids,list) or not 1<=len(ids)<=3 or any(not isinstance(i,str) for i in ids) or len(set(ids))!=len(ids): raise ValueError('请选择同一阳台的1至3张不同照片')
            for pid in ids:
                p=app.store.photo(pid)
                if p['home_id']!=home_id or p.get('removed') or p['kind']!='balcony': raise ValueError('请选择当前住宅未移除的阳台照片')
                capture['views'].append({'photo_id':pid,'label':'视角 '+str(len(capture['views'])+1)})
            app.store.save_capture(capture)
            return {'capture':capture}
        images,video=data.get('images'),data.get('video')
        if bool(images)==bool(video): raise ValueError('请选择最多3张照片，或者1段视频，不能混合提交')
        folder=app.runtime/'captures';folder.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=str(folder),prefix='upload-') as temporary:
            from pathlib import Path
            temp=Path(temporary)
            if video:
                capture['source']='video'
                meta=spatial.extract_video(video,temp,app.runtime/'video-frames')
                capture['duration']=meta['duration']
                capture['views']=[{'file':f['file'],'seconds':f['seconds'],'label':f'视频 {f["seconds"]:.1f} 秒'} for f in meta['frames']]
            else:
                if not isinstance(images,list) or not 1<=len(images)<=3: raise ValueError('一次最多上传3张照片')
                raw=[normalized_png(v) for v in images]  # Validate the entire batch before writing.
                for i,content in enumerate(raw):
                    name=f'frame-{i+1}.png';(temp/name).write_bytes(content)
                    capture['views'].append({'file':name,'label':f'视角 {i+1}'})
            destination=folder/cid
            shutil.copytree(temp,destination)
            try: app.store.save_capture(capture)
            except Exception:
                shutil.rmtree(destination)
                raise
        return {'capture':capture}
    c=owned(app,data)
    if op in ('capture_remove','capture_restore'):
        if op=='capture_restore' and len([v for v in app.store.captures(home_id) if not v.get('removed')])>=12: raise ValueError('最多保留12组阳台资料')
        c['removed']=op=='capture_remove';c['revision']+=1;app.store.save_capture(c)
        if c['removed']:
            home=config['homes'][home_id]
            home['photo_observations']=[o for o in home.get('photo_observations',[]) if o.get('capture_id')!=c['id']]
            app.store.set_residences(config,config['revision'])
        return {'capture':c,'residences':config}
    if op=='capture_reject':
        if data.get('capture_revision')!=c['revision']: raise ValueError('分析已改变，请刷新后操作')
        c.update(rejected=True,svg=None,revision=c['revision']+1);app.store.save_capture(c)
        home=config['homes'][home_id]
        home['photo_observations']=[o for o in home.get('photo_observations',[]) if o.get('capture_id')!=c['id']]
        app.store.set_residences(config,config['revision'])
        return {'capture':c,'residences':config}
    if op=='capture_confirm':
        if c.get('removed') or c.get('rejected') or not c.get('analysis') or c['analysis']['plan']['status']=='insufficient': raise ValueError('没有可确认的阳台结构')
        if data.get('home_revision')!=config['revision'] or data.get('capture_revision')!=c['revision']: raise ValueError('资料已更新，请刷新后核对')
        home=config['homes'][home_id]
        # Replace earlier interpretations of this same balcony, including old single-photo claims.
        old_photos={p['id'] for p in app.store.photos(home_id) if p['kind']=='balcony'}
        observations=[o for o in home.get('photo_observations',[]) if o.get('balcony_id')!=c['balcony_id'] and o.get('photo_id') not in old_photos]
        observations.append({'capture_id':c['id'],'capture_revision':c['revision'],'balcony_id':c['balcony_id'],'features':[f['label'] for f in c['analysis']['features']],
                             'unknowns':c['analysis']['unknowns'],'source':'同一阳台联合分析后用户确认','confirmed_at':app.now().isoformat()})
        home['photo_observations']=observations;app.store.set_residences(config,config['revision'])
        return {'residences':config}
    raise ValueError('未知阳台资料操作')


def owned(app,data):
    c=app.store.capture(data.get('capture_id'))
    if c['home_id']!=data.get('home_id'): raise ValueError('这组资料不属于当前住宅')
    return c


def paths(app,c):
    result=[]
    for v in c['views']:
        if 'photo_id' in v:
            p=app.store.photo(v['photo_id'])
            if p['home_id']!=c['home_id'] or p.get('removed'): raise ValueError('这组资料中有照片已移除，请先恢复')
            result.append(app.runtime/'photos'/(p['id']+'.png'))
        else: result.append(app.runtime/'captures'/c['id']/v['file'])
    return result


def analyze(app,data):
    if data.get('consent') is not True: raise ValueError('请确认将这组视角交给模型联合分析')
    c=owned(app,data)
    if c.get('removed'): raise ValueError('这组资料已移除')
    notes=data.get('correction',c.get('correction',''))
    if not isinstance(notes,str) or len(notes)>1500: raise ValueError('结构补充说明最多1500字')
    context={'user_clarification':notes,'same_balcony':True,'source':c['source'],'views':[{'number':i+1,'label':v['label']} for i,v in enumerate(c['views'])],'call_timeout':180}
    answer=app.vision.complete(context,spatial.SCHEMA,spatial.PROMPT,paths(app,c))
    analysis=spatial.validate(answer,len(c['views']))
    svg=spatial.render_svg(analysis) if analysis['plan']['status']=='partial' else None
    with app.lock:
        latest=app.store.capture(c['id'])
        if latest['revision']!=c['revision'] or latest.get('removed'): raise ValueError('资料已改变，分析结果未覆盖现有资料')
        paths(app,c)
        latest.update(analysis=analysis,svg=svg,rejected=False,correction=notes,analysis_version='2.4',revision=c['revision']+1)
        app.store.save_capture(latest)
        config=app.store.residences()
        home=config['homes'][c['home_id']]
        previous=home.get('photo_observations',[])
        observations=[o for o in previous if o.get('capture_id')!=c['id']]
        if observations!=previous:
            home['photo_observations']=observations
            app.store.set_residences(config,config['revision'])
    return latest
