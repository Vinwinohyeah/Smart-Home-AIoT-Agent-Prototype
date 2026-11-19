'use strict';
const $ = id => document.getElementById(id);
let residenceConfig, editingHomeId=null;
let session, bootstrap, item = 'cover', pending = false, dirty = false, displayedRequest = '', profile = {};
const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (cls) n.className = cls; return n; };
const request = () => ({ date: $('date').value, item, wash_minutes: Number($('wash').value), available_start: $('start').value, available_end: $('end').value, weather_mode: $('weather').value, observation: $('observation').value });
function fill(r) { item = r.item; $('date').value = r.date; $('wash').value = r.wash_minutes; $('start').value = r.available_start; $('end').value = r.available_end; $('weather').value = r.weather_mode; $('observation').value = r.observation; document.querySelectorAll('[data-item]').forEach(b => { b.classList.toggle('selected', b.dataset.item === item); b.setAttribute('aria-pressed', b.dataset.item === item ? 'true' : 'false'); }); }
function setBusy(yes, model=false) { pending = yes; document.querySelectorAll('button,input,select,textarea').forEach(n => n.disabled = yes); $('busy').classList.toggle('hidden', !yes); $('busy-text').textContent = model ? '正在理解你的安排，随后查询与计算…' : '正在记录情况、读取天气并评估…'; if(!yes && session) lockExecuted(); }
function error(text) { $('error').textContent = text || ''; $('error').classList.toggle('hidden', !text); }
const signature = r => JSON.stringify([r.date,r.item,r.wash_minutes,r.available_start,r.available_end,r.weather_mode,r.observation]);
function markDirty() { if(signature(request()) === displayedRequest && !dirty)return; dirty = true; $('result-tag').textContent = '参数已改变 · 请重新计算'; $('result-title').textContent = '按你的新安排，再算一次'; $('result-summary').textContent = '旧建议已暂时隐藏，避免与当前条件混淆。'; $('schedule').classList.add('hidden'); $('hourly').classList.add('hidden'); $('chart-empty').classList.remove('hidden'); $('latest').textContent = ''; $('weather-credit').textContent = '等待新的计算结果'; $('forecast-label').textContent = '等待计算'; $('evidence-content').replaceChildren(el('p','条件已改变，重新计算后显示对应依据。')); }
function showPlan(p) {
  if (!p) return;
  dirty = false; displayedRequest = signature(p.request); $('result-card').classList.toggle('warning', p.status !== 'possible');
  $('result-tag').textContent = p.weather.label; $('result-title').textContent = p.title; $('result-summary').textContent = p.summary;
  const schedule = $('schedule'); schedule.replaceChildren(); schedule.classList.toggle('hidden', !p.best);
  if (p.best) [['开始洗涤',p.best.start],['晾到阳台',p.best.hang],['检查是否干透',p.best.finish]].forEach(([label,value])=>{const n=el('div');n.append(el('span',label),el('b',value));schedule.append(n)});
  $('latest').textContent = p.latest_start ? `在本次条件下，最晚建议 ${p.latest_start} 开始洗涤。` : '';
  const fetched = p.weather.fetched_at ? new Date(p.weather.fetched_at).toLocaleString('zh-CN',{timeZone:bootstrap.home.timezone,month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}) : '合成测试情景';
  $('weather-credit').textContent = `${p.id || '历史结果'} · ${p.request.date} · ${p.weather.source} · ${fetched}${p.weather.cached?' · 缓存':''}`;
  $('forecast-label').textContent = p.request.date + (p.weather.mode === 'live' ? ' · 预报' : ' · 演示');
  $('chart-empty').classList.add('hidden'); $('hourly').classList.remove('hidden'); $('hourly').replaceChildren();
  for (const h of p.hourly) { const n=el('div',undefined,'hour'); n.title=`${h.hour} · ${h.reason}\n温度 ${h.temperature??'未知'}℃ · 湿度 ${h.humidity??'未知'}% · 降雨概率 ${h.rain_probability??'未知'}%`;const bar=el('div',undefined,`bar ${h.rate===0?'bad':h.rate<.55?'slow':''}`);bar.style.height=Math.max(5,Math.min(75,h.rate*55))+'px';n.append(el('span',h.temperature===null?'—':Math.round(h.temperature)+'°','hour-temp'),bar,el('span',h.hour.slice(0,2)));$('hourly').append(n); }
  const content=$('evidence-content'); content.replaceChildren(el('h4','计算方法'),el('p',p.method_detail));
  content.append(el('h4','需要保留的不确定性')); const list=el('ul'); [...p.warnings,...p.assumptions].forEach(t=>list.append(el('li',t))); content.append(list);
}
function showMessages() {
  if (!session.messages.length) return;
  $('messages').replaceChildren();
  for(const m of session.messages){const n=el('div',undefined,'message '+m.role);if(m.provider)n.append(el('small',m.provider));n.append(el('div',m.text));if(m.trace?.length){const d=el('details');d.append(el('summary','查看实际工具执行 · '+m.trace.length+' 步'));m.trace.forEach(t=>{const row=el('div',`${t.tool} → ${t.result}`,'trace-row');if(t.output){const detail=el('details');detail.append(el('summary','本步工具原始结果'),el('pre',JSON.stringify(t.output,null,2)));row.append(detail)}d.append(row)});n.append(d)}$('messages').append(n)}
  $('messages').scrollTop=$('messages').scrollHeight;
}
async function api(path, data) { const res=await fetch(path,data?{method:'POST',headers:{'Content-Type':'application/json','X-Local-Token':bootstrap.token},body:JSON.stringify(data)}:{});const body=await res.json();if(!res.ok)throw Error(body.error||'请求失败');return body; }
async function submit(kind, message) {
  if(pending)return; error(''); setBusy(true,kind==='chat'&&$('provider').value==='codex');
  try{
    const job=await api('/api/'+kind,{session_id:session.id,request:request(),message,provider:$('provider').value});
    const started=Date.now();
    while(true){await new Promise(r=>setTimeout(r,1200));const state=await api('/api/jobs/'+job.job_id);if(state.status==='error')throw Error(state.error);if(state.status==='done'){session=state.session;profile=state.profile||profile;localStorage.setItem('qingjian-session',session.id);fill(session.request);if(state.result)showPlan(state.result);else if(!session.last_plan)clearPlan();showMessages();showState();if(kind==='plan')navigate('today');if(kind==='chat')$('message').value='';break}const elapsed=Math.round((Date.now()-started)/1000);$('busy-text').textContent=`${state.progress||'正在计算'} · ${elapsed} 秒 · 已完成 ${state.trace?.length||0} 步`;if(elapsed>240)throw Error('等待超时。请稍后刷新查看结果，不要重复发送。');}
  }catch(e){error(e.message);$('result-tag').textContent='本轮未生成新建议';}finally{setBusy(false);}
}
async function init(newSession=false) {
  if(location.protocol==='file:'){error('这是静态页面文件，无法连接智能体。请先运行“启动晴间.command”，再打开 http://127.0.0.1:8765/ 。');const link=el('a','打开本机晴间服务 ↗');link.href='http://127.0.0.1:8765/';$('error').append(el('br'),link);document.querySelectorAll('button,input,select,textarea').forEach(n=>n.disabled=true);return;}
  try{bootstrap=await api('/api/bootstrap?session_id='+encodeURIComponent(newSession?'':localStorage.getItem('qingjian-session')||''));session=bootstrap.session;profile=bootstrap.profile||{};localStorage.setItem('qingjian-session',session.id);fill(session.request);showRecent();$('model-note').textContent=bootstrap.model.message;if(!bootstrap.model.available)$('provider').value='rules';showMessages();if(session.last_plan)showPlan(session.last_plan);showState();$('home-address').textContent=bootstrap.home.location; $('task-home-name').textContent=bootstrap.home.name+' · '+bootstrap.home.timezone; document.querySelector('.location').textContent=bootstrap.home.timezone; residenceConfig=bootstrap.residences;showHomes();navigate(location.hash.slice(1)||'today');
    const links=$('source-links');links.replaceChildren();bootstrap.home.sources.forEach(s=>{const a=el('a',s.title+' ↗');a.href=s.url;a.target='_blank';a.rel='noopener noreferrer';links.append(a)});
    const hd=$('home-details');hd.replaceChildren();for(const [title,values] of [['资料事实',bootstrap.home.facts],['实验假设',bootstrap.home.assumptions]]){hd.append(el('h4',title));const list=el('ul');values.forEach(v=>list.append(el('li',v)));hd.append(list)}hd.append(el('p',bootstrap.home.preferences.note),el('p','作息可在本页长期偏好中修改；未确认的项目使用实验默认值。')); 
  }catch(e){error('启动失败：'+e.message)}
}
document.querySelectorAll('[data-item]').forEach(b=>b.addEventListener('click',()=>{item=b.dataset.item;fill(request());markDirty()}));
document.querySelectorAll('#plan-form input,#plan-form select').forEach(n=>n.addEventListener('change',markDirty));
$('plan-form').addEventListener('submit',e=>{e.preventDefault();submit('plan')});
$('chat-form').addEventListener('submit',e=>{e.preventDefault();const msg=$('message').value.trim();if(msg)submit('chat',msg)});
$('message').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();$('chat-form').requestSubmit()}});
document.querySelectorAll('[data-prompt]').forEach(b=>b.addEventListener('click',()=>{$('message').value=b.dataset.prompt;$('message').focus()}));
$('provider').addEventListener('change',()=>{$('model-note').textContent=$('provider').value==='codex'?bootstrap.model.message:'仅支持有限表达；由规则解析，不是大模型回答。'});
$('new-chat').addEventListener('click',()=>{localStorage.removeItem('qingjian-session');location.reload()});

function clearPlan(){displayedRequest='';markDirty();$('result-title').textContent='等待本次任务的新判断';$('result-summary').textContent='请结合当前目标和实际进度继续对话。';}
function button(label, handler){const b=el('button',label,'secondary');b.type='button';b.addEventListener('click',handler);return b;}
function showState(){
  const task=session.task;if(!task)return;
  $('task-status').textContent=bootstrap.status_labels[task.status];$('task-goal').value=task.goal||'';
  // Server stores an explicit Sydney offset; render wall time, not browser timezone.
  $('task-deadline').value=(task.deadline||'').slice(0,16);
  const accepted=task.accepted_plan;
  $('accepted-plan').textContent=accepted?`${['washing','hanging','completed','cancelled'].includes(task.status)?'原计划（仅供对照）':'已确认'} ${accepted.request.date} · ${accepted.weather.label} · ${accepted.best.start} 洗 / ${accepted.best.hang} 晾 / ${accepted.best.finish} 检查干燥`:'还没有确认执行计划。计算与比较不会自动开始任务。';
  $('task-note').textContent=task.schedule_note||'进度由你确认；本版尚无后台提醒或设备控制。';
  const transitions={draft:['cancelled'],planned:['cancelled'],washing:['cancelled'],hanging:['completed','cancelled']};
  $('task-actions').replaceChildren();(transitions[task.status]||[]).forEach(s=>$('task-actions').append(button(s==='cancelled'?'取消本次任务':`确认${bootstrap.status_labels[s]}`,()=>control({operation:'status',status:s}))));
  $('task-events').replaceChildren();task.events.forEach(e=>$('task-events').append(el('p',`${e.at.slice(0,16).replace('T',' ')} · ${e.label||bootstrap.status_labels[e.status]||'反馈'} · ${e.source}`)));
  $('pending-changes').replaceChildren();session.pending_changes.forEach(p=>{const n=el('div',undefined,'proposal');n.append(el('strong','待你确认：'+p.label+(p.kind==='memory'?' → '+memoryValue(p.value):'')),el('p','尚未保存；确认后才会生效。'));if(p.kind==='feedback'){const f=p.feedback_data;n.append(el('p',`现在能否处理：${f.can_handle==='yes'?'能':f.can_handle==='no'?'不能':'未说明'}${f.available_until?' · 最晚处理到 '+f.available_until.slice(0,16).replace('T',' '):''}`));}n.append(button('确认',()=>control({operation:'confirm',proposal_id:p.id})),button('忽略',()=>control({operation:'dismiss',proposal_id:p.id})));$('pending-changes').append(n)});
  $('candidates').replaceChildren();if(!session.candidates.length)$('candidates').append(el('p','尚无待确认方案。可在对话中要求比较其他日期。','muted'));
  session.candidates.forEach(p=>{const n=el('article',undefined,'candidate');n.append(el('strong',`${p.request.date} · ${p.id}`),el('p',p.summary),el('p',`${p.weather.label} · ${p.request.available_start}—${p.request.available_end}`,'source'));n.append(button('查看依据',()=>{showPlan(p);$('result-card').scrollIntoView({behavior:'smooth',block:'center'});}));if(p.status==='possible')n.append(button(p.weather.mode==='live'?'确认采用此计划':'确认采用此演示计划',()=>control({operation:'adopt',plan_id:p.id})));$('candidates').append(n)});
  $('personal-notes').value=profile.personal_notes?.value||'';
  $('memory-list').replaceChildren();const entries=Object.entries(profile);if(!entries.length)$('memory-list').append(el('p','暂无你确认的长期偏好。住宅档案中的作息仍是实验默认值。','muted'));
  showFocus();showReview();lockExecuted();
  entries.forEach(([key,record])=>{const row=el('div',undefined,'memory-row');const label=el('div',`${bootstrap.memory_labels[key]}：${memoryValue(record.value)}`);label.append(el('div',`用户确认 · ${record.confirmed_at.slice(0,16).replace('T',' ')}`,'small muted'));row.append(label,button('删除',()=>control({operation:'memory_delete',key,expected:record})));$('memory-list').append(row)});
}
const memoryValue=v=>v===null?'删除这条偏好':v==='yes'?'是':v==='no'?'否':v;
async function control(payload){if(pending)return;error('');setBusy(true);try{const state=await api('/api/control',{session_id:session.id,revision:session.task.revision,...payload});session=state.session;profile=state.profile;fill(session.request);showState();showMessages();if(session.last_plan)showPlan(session.last_plan);else clearPlan();}catch(e){error(e.message)}finally{setBusy(false)}}
$('task-form').addEventListener('submit',e=>{e.preventDefault();control({operation:'constraints',goal:$('task-goal').value,deadline:$('task-deadline').value})});
$('memory-key').addEventListener('change',()=>{const key=$('memory-key').value;const bool=['has_dryer','prefer_weekends'].includes(key);$('memory-bool').classList.toggle('hidden',!bool);$('memory-time').classList.toggle('hidden',bool);if(profile[key]){if(bool)$('memory-bool').value=profile[key].value;else $('memory-time').value=profile[key].value}});
$('memory-form').addEventListener('submit',e=>{e.preventDefault();const key=$('memory-key').value;control({operation:'memory_save',key,value:['has_dryer','prefer_weekends'].includes(key)?$('memory-bool').value:$('memory-time').value,expected:profile[key]||null})});


function showRecent(){
  $('recent-tasks').replaceChildren();
  (bootstrap.recent_sessions||[]).forEach(s=>{const b=button(`${s.title} · ${bootstrap.status_labels[s.status]||s.status}${s.id===session.id?' · 当前':''}`,()=>{localStorage.setItem('qingjian-session',s.id);location.hash='today';location.reload();});$('recent-tasks').append(b);});
  if(!bootstrap.recent_sessions?.length)$('recent-tasks').append(el('p','保存或对话后，任务会出现在这里。','muted small'));
}
function navigate(name){
  const view=({workspace:'today','home-section':'settings'})[name]||name;
  const target=['today','plan','settings'].includes(view)?view:'today';
  document.querySelectorAll('[data-page]').forEach(n=>n.classList.toggle('hidden',n.dataset.page!==target));
  document.querySelectorAll('[data-view]').forEach(n=>{n.classList.toggle('active',n.dataset.view===target);if(n.dataset.view===target)n.setAttribute('aria-current','page');else n.removeAttribute('aria-current');});
  if(location.hash!=='#'+target)history.replaceState(null,'','#'+target);
  window.scrollTo({top:0});
  if(target==='today')$('messages').scrollTop=$('messages').scrollHeight;
}
window.addEventListener('hashchange',()=>navigate(location.hash.slice(1)));
function lockExecuted(){
  const locked=!['draft','planned'].includes(session.task.status);
  document.querySelectorAll('.forecast-card,.candidates-card,#planning-options').forEach(n=>n.classList.toggle('hidden',locked));
  $('result-card').classList.toggle('hidden',locked&&!session.last_plan);
  document.querySelectorAll('#plan-form button,#plan-form input,#plan-form select,#task-form input,#task-form button').forEach(n=>n.disabled=pending||locked);
  $('planning-note').textContent=locked?'任务已执行或结束，开始前设置已锁定。请在首页反馈实际变化。':'选择物品、时间与天气来源。所有时间按当前任务住宅时区。';
}
const prettyTime=s=>s?s.slice(0,16).replace('T',' '):'';
function showFocus(){
  const t=session.task,r=session.last_review,active=['washing','hanging'].includes(t.status);
  const prompts=active?[['衣物还有点潮','我摸了一下，衣物还有点潮。'],['现在下雨了','我观察到阳台正在下雨。'],['现在该怎么做','按已经确认的进度，现在该怎么办？']]:[['明天洗被套','明天想洗被套，帮我看看来得及吗？'],['下午才有空','我下午两点才有空'],['看看判断依据','为什么这样建议？']];
  document.querySelectorAll('[data-prompt]').forEach((b,i)=>{b.textContent=prompts[i][0];b.dataset.prompt=prompts[i][1];});
  const area=$('focus-actions');area.replaceChildren();
  let title=t.goal||'把你的安排告诉我',summary='想洗什么、什么时候方便？和晴间聊聊，或先设定一份计划。',reason='',source='本次洗晒',meta='',checkpoint='';
  document.querySelector('.focus-card').classList.remove('attention');
  const add=(text,fn,primary=false)=>{const b=button(text,fn);if(primary)b.className='primary';area.append(b);};
  if(active){
    title=t.status==='washing'?'已经在洗，接着安排。':'已经晾出，留意接下来的变化。';
    if(r){summary=r.summary;reason=r.reason;source=r.weather.label;meta=prettyTime(r.evaluated_at)+' 评估 · '+r.id;checkpoint=r.checkpoint?'下次主动复查：'+prettyTime(r.checkpoint)+'（不是自动提醒）':'';
      document.querySelector('.focus-card').classList.toggle('attention',r.urgency==='attention');
      if(r.task_revision!==t.revision || JSON.stringify(r.profile_snapshot)!==JSON.stringify(profile) || Date.now()-Date.parse(r.evaluated_at)>30*60000){title='情况可能变了，重新看一眼。';reason='以下为上次评估，时间或偏好已经变化；请重新评估后再决定。';checkpoint='';}
    }else{summary='已记录实际进度，重新评估后查看下一步建议。';}
    add('反馈实际情况',()=>openFeedback(),true);
    add('重新评估',()=>control({operation:'review'}));
    if(t.status==='hanging')add('已收回，完成任务',()=>control({operation:'status',status:'completed'}));
  }else if(['completed','cancelled'].includes(t.status)){
    title=t.status==='completed'?'这次洗晒，告一段落。':'这次任务已取消。';summary=t.status==='completed'?'已经记录你收回了衣物。下一次洗晒可以开启新任务。':'这次计划不会继续执行。准备好后，再开始新任务。';add('开启新任务',()=> $('new-chat').click(),true);
  }else if(t.accepted_plan){
    const p=t.accepted_plan;title='计划准备好了，按你的节奏开始。';summary=p.summary;source=p.weather.label;meta=p.request.date+' · '+p.id;reason='这是已确认的计划；真正开始后，请记录实际时间。';add('记录开始或晾出',()=>openFeedback(),true);add('查看计划',()=>navigate('plan'));
  }else{
    const p=session.last_plan;if(p){title=p.status==='possible'?'有一个可尝试的安排。':'这次安排，需要再调整。';summary=p.summary;source=p.weather.label;meta=p.request.date+' · '+p.id;
      if(p.status==='possible' && session.candidates.some(x=>x.id===p.id))add(p.weather.mode==='live'?'采用这个计划':'采用此演示计划',()=>control({operation:'adopt',plan_id:p.id}),true);
    }
    add('设置洗晒计划',()=>{navigate('plan');$('planning-options').open=true;},!p||p.status!=='possible');
    add('我已经开始了',()=>openFeedback());
  }
  const previous=t.accepted_plan||session.last_plan;
  if(!active && !['completed','cancelled'].includes(t.status) && previous){
    meta+=' · '+prettyTime(previous.evaluated_at)+' 计算';
    if(previous.weather.mode==='live' && Date.now()-Date.parse(previous.weather.fetched_at)>30*60000){
      title='上次的判断，需要更新了。';reason='以下是历史计算结果；天气已经超过缓存有效期，请重新生成建议后再安排。';
      if(t.status==='draft'){area.replaceChildren();add('更新这次建议',()=>submit('plan'),true);add('调整计划',()=>{navigate('plan');$('planning-options').open=true;});}
    }
  }
  const current=t.execution_request||t.accepted_plan?.request||session.request;source=(bootstrap.items[current.item]?.name||'本次洗晒')+' · '+source;
  $('focus-title').textContent=title;$('focus-summary').textContent=summary;$('focus-reason').textContent=reason;$('focus-source').textContent=source;$('focus-meta').textContent=meta;$('focus-time').textContent=checkpoint;$('focus-time').classList.toggle('hidden',!checkpoint);
}
function showReview(){
  const r=session.last_review;$('review-card').classList.toggle('hidden',!r);if(!r)return;
  $('review-id').textContent=r.id+' · '+prettyTime(r.evaluated_at);$('review-summary').textContent=r.summary;$('review-reason').textContent=r.reason;
  $('review-facts').replaceChildren();r.facts.forEach(f=>$('review-facts').append(el('p',f,'small muted')));
  const d=$('review-details');d.replaceChildren();if(r.previous_schedule)d.append(el('p',`原计划：${r.previous_schedule.start} 开始 / ${r.previous_schedule.hang} 晾出 / ${r.previous_schedule.finish} 检查干燥（历史对照）`));r.warnings.forEach(w=>d.append(el('p',w,'small muted')));d.append(el('p','天气来源：'+r.weather.label+(r.weather.fetched_at?' · '+prettyTime(r.weather.fetched_at):'')));
}
function openFeedback(){
  const status=session.task.status;
  const types=['draft','planned'].includes(status)?['washing','hanging']:status==='washing'?['hanging','rain','shade','sun','availability']:['damp','wet','dry','rain','shade','sun','availability'];
  $('feedback-kind').replaceChildren();types.forEach(key=>{const o=el('option',bootstrap.feedback_labels[key]);o.value=key;$('feedback-kind').append(o);});
  $('feedback-at').value='';$('feedback-until').value='';$('feedback-handle').value='unknown';$('feedback-dialog').showModal();
}
$('close-feedback').addEventListener('click',()=>$('feedback-dialog').close());
$('feedback-form').addEventListener('submit',e=>{e.preventDefault();const payload={operation:'feedback',feedback:$('feedback-kind').value,occurred_at:$('feedback-at').value,can_handle:$('feedback-handle').value,available_until:$('feedback-until').value};$('feedback-dialog').close();control(payload);});
function showHomes(){
  const list=$('home-list');list.replaceChildren();
  const example=button('公开样例 · 悉尼（开启样例任务）',()=>useHome('sydney-public-01'));list.append(example);
  Object.values(residenceConfig?.homes||{}).forEach(h=>{const row=el('div',undefined,'home-choice');row.append(el('strong',h.name),el('span',h.timezone+' · '+h.balcony.orientation,'small muted'),button('资料与照片',()=>editHome(h.id)),button('使用此住宅并开启新任务',()=>useHome(h.id)));list.append(row);});
  if(!Object.keys(residenceConfig?.homes||{}).length)list.append(el('p','分别添加“悉尼的家”和“广州的家”，即可独立管理资料。','small muted'));
}
async function houseApi(payload){return api('/api/residence',{home_revision:residenceConfig.revision,...payload});}
function editHome(id=null){
  editingHomeId=id;const h=residenceConfig.homes[id];
  $('home-editor').open=true;$('home-name').value=h?.name||'悉尼的家';$('home-city').value=h?.timezone==='Asia/Shanghai'?'guangzhou':'sydney';
  $('home-street').value=h?.location||'';$('home-unit').value=h?.unit||'';$('home-timezone').value=h?.timezone||'Australia/Sydney';$('home-direction').value=h?.direction||'';$('home-latitude').value=h?.latitude??'';$('home-longitude').value=h?.longitude??'';$('home-notes').value=h?.notes||'';
  $('address-results').replaceChildren();$('photo-section').classList.toggle('hidden',!h);$('home-editor-status').textContent=h?'正在编辑：'+h.name+'。保存不会改变已经执行中的旧任务。':'新住宅：先保存地址，再添加这套房子的照片。';
  if(h)loadPhotos();
}
async function useHome(id){
  if(pending)return;error('');setBusy(true);
  try{await houseApi({operation:'select',home_id:id});localStorage.removeItem('qingjian-session');location.hash='today';location.reload();}catch(e){error(e.message);setBusy(false);}
}
$('new-home').addEventListener('click',()=>editHome());
$('home-city').addEventListener('change',()=>{const gz=$('home-city').value==='guangzhou';$('home-timezone').value=gz?'Asia/Shanghai':'Australia/Sydney';if(['悉尼的家','广州的家',''].includes($('home-name').value))$('home-name').value=gz?'广州的家':'悉尼的家';$('home-latitude').value='';$('home-longitude').value='';$('address-results').replaceChildren();});
$('home-street').addEventListener('input',()=>{$('home-latitude').value='';$('home-longitude').value='';$('address-results').replaceChildren();});
$('home-form').addEventListener('submit',async e=>{e.preventDefault();if(pending)return;error('');setBusy(true);try{const data=await houseApi({operation:'save',home_id:editingHomeId,name:$('home-name').value,home:{address:$('home-street').value,unit:$('home-unit').value,timezone:$('home-timezone').value,latitude:$('home-latitude').value,longitude:$('home-longitude').value,direction:$('home-direction').value,notes:$('home-notes').value}});const previous=new Set(Object.keys(residenceConfig.homes));residenceConfig=data.residences;const id=editingHomeId||Object.keys(residenceConfig.homes).find(k=>!previous.has(k));showHomes();editHome(id);$('home-editor-status').textContent='已保存。可以添加照片；点击“使用此住宅并开启新任务”开始。';}catch(e){error(e.message)}finally{setBusy(false);}});
$('lookup-address').addEventListener('click',async()=>{if(pending)return;error('');setBusy(true);$('busy-text').textContent='正在向 Apple 查询街道地址…';try{const data=await houseApi({operation:'lookup',address:$('home-street').value,consent:true});const area=$('address-results');area.replaceChildren();if(!data.results.length)area.append(el('p','没有找到匹配位置，请补充城市和街道，或手动填写坐标。'));data.results.forEach(r=>{const row=el('div',undefined,'candidate');row.append(el('strong',r.label),el('p',`${r.latitude}, ${r.longitude} · ${r.timezone||'时区待确认'}`),el('p',r.source,'small muted'));row.append(button('使用这个位置（仍需保存）',()=>{$('home-latitude').value=r.latitude;$('home-longitude').value=r.longitude;if(r.timezone)$('home-timezone').value=r.timezone;area.replaceChildren(el('p','已填入：'+r.label+'。请核对后保存住宅资料。'));}));area.append(row);});}catch(e){error(e.message)}finally{setBusy(false);}});
async function normalizedPhoto(file){
  if(!file||!['image/png','image/jpeg'].includes(file.type)||file.size>15*1024*1024)throw Error('请选择15MB以内的PNG或JPEG图片；HEIC请先导出为JPEG。');
  const url=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(Error('无法读取图片'));reader.readAsDataURL(file);});
  const picture=new Image();await new Promise((resolve,reject)=>{picture.onload=resolve;picture.onerror=()=>reject(Error('图片无法解码'));picture.src=url;});
  const factor=Math.min(1,1200/Math.max(picture.naturalWidth,picture.naturalHeight));const canvas=document.createElement('canvas');canvas.width=Math.max(1,Math.round(picture.naturalWidth*factor));canvas.height=Math.max(1,Math.round(picture.naturalHeight*factor));canvas.getContext('2d').drawImage(picture,0,0,canvas.width,canvas.height);return canvas.toDataURL('image/png');
}
$('photo-form').addEventListener('submit',async e=>{e.preventDefault();if(pending)return;error('');setBusy(true);try{await houseApi({operation:'upload',home_id:editingHomeId,kind:$('photo-kind').value,image:await normalizedPhoto($('photo-file').files[0])});$('photo-file').value='';await loadPhotos();}catch(e){error(e.message)}finally{setBusy(false);}});
async function photoAction(op,p){if(pending)return;error('');setBusy(true);try{const data=await houseApi({operation:op,home_id:p.home_id,photo_id:p.id});if(data.residences){residenceConfig=data.residences;showHomes();}await loadPhotos();}catch(e){error(e.message)}finally{setBusy(false);}}
async function analyzePhoto(p){
  if(pending)return;error('');setBusy(true,true);try{const job=await api('/api/photo-analysis',{session_id:session.id,photo_id:p.id,consent:true});const start=Date.now();while(true){await new Promise(r=>setTimeout(r,1000));const state=await api('/api/jobs/'+job.job_id);if(state.status==='error')throw Error(state.error);if(state.status==='done'){await loadPhotos();break;}$('busy-text').textContent='正在分析所选图片 · '+Math.round((Date.now()-start)/1000)+' 秒';if(Date.now()-start>90000)throw Error('图片分析等待超时；图片仍保存在本机，稍后刷新可查看结果。');}}catch(e){error(e.message)}finally{setBusy(false);}}
async function loadPhotos(){
  const homeId=editingHomeId;if(!homeId)return;
  try{const data=await houseApi({operation:'photos',home_id:homeId});if(homeId!==editingHomeId)return;const gallery=$('photo-gallery'),removed=$('removed-photos');gallery.replaceChildren();removed.replaceChildren();
    await loadCaptures(homeId);if(homeId!==editingHomeId)return;
    for(const p of data.photos){const card=el('article',undefined,'photo-card');if(p.removed){card.append(el('p',p.label+' · '+prettyTime(p.created_at)),button('恢复',()=>photoAction('photo_restore',p)));removed.append(card);continue;}
      const picture=el('img');picture.alt=p.label+' · '+prettyTime(p.created_at);card.append(picture,el('strong',p.label),el('p',prettyTime(p.created_at),'small muted'));
      if(p.kind==='balcony'){const label=el('label',undefined,'photo-select');const check=el('input');check.type='checkbox';check.value=p.id;check.name='group-photo';label.append(check,document.createTextNode('作为同一阳台的一个视角'));card.append(label);}else card.append(button('分析这张户型图',()=>analyzePhoto(p)));
      card.append(button('移除',()=>photoAction('photo_remove',p)));
      if(p.analysis && p.kind==='floorplan'){const a=p.analysis;card.append(el('h4','图片分析 · 待核实'),el('p',a.summary));const list=el('ul');a.visible_features.forEach(f=>list.append(el('li',f)));card.append(list);a.unknowns.forEach(f=>card.append(el('p','尚不确定：'+f,'small muted')));if(a.question)card.append(el('p',a.question));
        const confirmed=residenceConfig.homes[homeId].photo_observations?.some(x=>x.photo_id===p.id);card.append(el('p',confirmed?'可见结构描述已由你确认；朝向仍以住宅表单为准。':'只有确认后的结构描述才会提供给洗晒智能体。','small muted'),button(confirmed?'重新确认这些可见结构':'确认这些可见结构',()=>photoAction('confirm_photo',p)));
        if(a.direction){card.append(el('p','朝向建议：'+a.direction+'；依据：'+a.direction_evidence),button('核对后填入朝向（仍需保存）',()=>{$('home-direction').value=a.direction;$('home-editor').open=true;$('home-direction').focus();}));}}
      if(p.analysis && p.kind==='balcony'){const history=el('details');history.append(el('summary','旧版单张分析（未进行视角对齐）'),el('p',p.analysis.summary));card.append(history);}
      gallery.append(card);const response=await houseApi({operation:'photo_get',home_id:homeId,photo_id:p.id});if(homeId!==editingHomeId)return;picture.src=response.image;
    }
    if(!data.photos.some(p=>!p.removed))gallery.append(el('p','还没有照片。可先上传阳台全景或户型图。','muted small'));
  }catch(e){error(e.message);}
}

function fileData(file){return new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(Error('文件读取失败'));reader.readAsDataURL(file);});}
$('capture-form').addEventListener('submit',async e=>{
  e.preventDefault();if(pending)return;error('');setBusy(true);
  try{const files=Array.from($('capture-files').files);const video=files.filter(f=>f.type.startsWith('video/')||/\.(mp4|mov)$/i.test(f.name));let payload={home_id:editingHomeId};
    if(video.length){if(files.length!==1)throw Error('视频每次只能上传一段，不能与照片混合。');if(video[0].size>60*1024*1024)throw Error('视频最多60MB。');payload.video=await fileData(video[0]);}
    else{if(!files.length||files.length>3)throw Error('每次请选择1至3张照片。');payload.images=await Promise.all(files.map(normalizedPhoto));}
    $('busy-text').textContent=video.length?'正在检查视频时长并提取画面…':'正在保存同一阳台的多个视角…';
    await api('/api/capture-upload',payload);$('capture-files').value='';await loadPhotos();
  }catch(e){error(e.message)}finally{setBusy(false);}
});
$('group-photos').addEventListener('click',async()=>{
  if(pending)return;const ids=Array.from(document.querySelectorAll('input[name="group-photo"]:checked')).map(n=>n.value);
  if(!ids.length||ids.length>3){error('请勾选同一阳台的1至3张已有照片。');return;}
  error('');setBusy(true);try{await houseApi({operation:'capture_group',home_id:editingHomeId,photo_ids:ids});await loadPhotos();}catch(e){error(e.message)}finally{setBusy(false);}
});
async function captureAction(op,c){if(pending)return;error('');setBusy(true);try{const data=await houseApi({operation:op,home_id:c.home_id,capture_id:c.id,capture_revision:c.revision});if(data.residences){residenceConfig=data.residences;showHomes();}await loadPhotos();}catch(e){error(e.message)}finally{setBusy(false);}}
async function analyzeCapture(c,correction=c.correction||''){
  if(pending)return;error('');setBusy(true,true);
  try{const job=await api('/api/capture-analysis',{session_id:session.id,home_id:c.home_id,capture_id:c.id,correction,consent:true});const start=Date.now();
    while(true){await new Promise(r=>setTimeout(r,1200));const state=await api('/api/jobs/'+job.job_id);if(state.status==='error')throw Error(state.error);if(state.status==='done'){if(state.residences){residenceConfig=state.residences;showHomes();}await loadPhotos();break;}$('busy-text').textContent='视觉模型正在联合分析 '+c.views.length+' 个视角并生成草图 · '+Math.round((Date.now()-start)/1000)+' 秒';if(Date.now()-start>210000)throw Error('等待超时，资料仍在本机；请稍后刷新查看。');}
  }catch(e){error(e.message)}finally{setBusy(false);}
}
async function loadCaptures(homeId){
  const data=await houseApi({operation:'captures',home_id:homeId});if(editingHomeId!==homeId)return;
  const gallery=$('capture-gallery'),removed=$('removed-captures');gallery.replaceChildren();removed.replaceChildren();
  for(const c of data.captures){const card=el('article',undefined,'capture-card');
    if(c.removed){card.append(el('p','阳台资料组 · '+prettyTime(c.created_at)),button('恢复这组资料',()=>captureAction('capture_restore',c)));removed.append(card);continue;}
    card.append(el('h4','同一个阳台 · '+(c.source==='video'?'视频采集':'多视角照片')),el('p',prettyTime(c.created_at)+' · '+c.views.length+' 个视角'+(c.source==='video'?' · 原视频 '+c.duration.toFixed(1)+' 秒':''),'small muted'));
    const framesDetail=el('details');framesDetail.append(el('summary','查看模型实际收到的 '+c.views.length+' 个视角'));const views=el('div',undefined,'capture-views');framesDetail.append(views);card.append(framesDetail);
    if(c.source==='video'&&c.views.length<=8)card.append(el('p','这组是旧版稀疏取帧。重新上传原视频可使用新版首尾覆盖与密集取帧。','small muted'));
    for(let i=0;i<c.views.length;i++){const figure=el('figure');const img=el('img');img.alt=c.source==='video'?'视角 '+(i+1)+' · '+c.views[i].label:'视角 '+(i+1);figure.append(img,el('figcaption',img.alt));views.append(figure);try{const frame=await houseApi({operation:'capture_frame',home_id:homeId,capture_id:c.id,index:i});img.src=frame.image;}catch(e){figure.append(el('p',e.message));}}
    card.append(button(c.analysis?'重新联合分析（符合条件才绘图）':'交给视觉模型分析（符合条件才绘图）',()=>analyzeCapture(c)),button('移除这组资料',()=>captureAction('capture_remove',c)));
    if(c.analysis){const a=c.analysis;const detail=el('details');detail.append(el('summary','查看视角对应、结构证据与不确定项'),el('p',a.alignment,'small muted'));card.append(el('h4','联合判断 · 待核实'),el('p',a.summary));
      if(a.quality){const q=a.quality;const lighting={daylight:'白天光照',night_like:'疑似夜间或极暗',uncertain:'时段无法判断'},weather={clear_like:'可见晴朗线索',overcast_like:'可见阴天线索',rain_visible:'可见降雨',fog_like:'疑似雾或朦胧',unknown:'天气无法判断'};
        card.append(el('p',lighting[q.lighting]+' · '+weather[q.weather]+'（仅描述拍摄画面）','small muted'),el('p',q.reason));q.issues.forEach(issue=>detail.append(el('p',issue,'small muted')));
        if(!q.can_draw||c.rejected||a.plan.status==='insufficient')card.append(el('p','本组还没有足够依据生成结构示意。'+(q.retake_tip||'请补充能看清缺失边界或连接处的画面。'),'checkpoint'));
      }
      if(c.svg && !c.rejected && a.quality?.can_draw){card.append(window.balcony3D(a.plan));const flat=el('details');flat.append(el('summary','查看二维俯视草图'));const image=el('img');image.className='balcony-plan';image.alt='同一阳台俯视结构草图，未测量，非按比例';image.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(c.svg);flat.append(image);card.append(flat);}
      const correction=el('details');correction.append(el('summary','结构不对？补充说明后重新分析'));const noteLabel=el('label','告诉我需要纠正的位置或连接关系');const notes=el('textarea');notes.maxLength=1500;notes.value=c.correction||'';notes.placeholder='例如：绿色墙在通道尽头，通道另一端连着圆柱区域。';noteLabel.append(notes);correction.append(noteLabel,el('p','补充说明会与本组画面一起交给模型；推断仍会标注，重分析后需要重新确认。','small muted'),button('结合我的说明重新分析',()=>analyzeCapture(c,notes.value)));card.append(correction);
      detail.append(el('p',a.plan.layout_note));const ul=el('ul');a.features.forEach(f=>ul.append(el('li',f.label+'（视角 '+f.views.join('、')+'）')));detail.append(ul);
      a.unknowns.forEach(u=>detail.append(el('p','待确认：'+u,'small muted')));card.append(detail);if(a.question)card.append(el('p',a.question,'checkpoint'));
      const confirmed=residenceConfig.homes[homeId].photo_observations?.some(o=>o.capture_id===c.id&&o.capture_revision===c.revision);
      card.append(el('p',confirmed?'这组可见结构已纳入住宅资料；草图仍是非实测推断。':(a.plan.status==='insufficient'||c.rejected?'请补拍后再分析，本组尚未纳入住宅依据。':'核实后可将可见结构用于洗晒建议；草图不会被当作实测尺寸或日照数据。'),'small muted'));
      if(a.plan.status==='partial'&&!c.rejected&&a.quality?.can_draw)card.append(button('我已核实，采用这组可见结构',()=>captureAction('capture_confirm',c)));
      if(!c.rejected)card.append(button(c.svg?'识别不准确，撤下草图':'识别不准确，需要重新采集',()=>captureAction('capture_reject',c)));
    }
    gallery.append(card);
  }
}

$('personal-form').addEventListener('submit',e=>{e.preventDefault();const value=$('personal-notes').value.trim();if(!value){error('请写下偏好，或点击“清除这些偏好”。');return;}control({operation:'memory_save',key:'personal_notes',value,expected:profile.personal_notes||null});});
$('clear-personal').addEventListener('click',()=>{if(profile.personal_notes)control({operation:'memory_delete',key:'personal_notes',expected:profile.personal_notes});else $('personal-notes').value='';});
init();
