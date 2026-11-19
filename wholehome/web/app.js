const $=s=>document.querySelector(s);
let token='',state=null,room='living',busy=false,lastJob=null,recognition=null,recording=false,voiceEnabled=false,voiceJob=null,auditTick=0;
let memberData=null,currentMember='default',loadedProfileMember=null,jobBusy=false,captureBusy=false;
let speakerStartPending=false,speakerUiFeedback=null,memberLoadSequence=0;
let voiceMode='idle',voiceModePending=false,voiceTransitionVersion=0,commandListening=false,speakerFinishPending=false;
const names={living:'客厅',bedroom:'主卧',study:'书房',guest:'次卧'};
const el=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n;};
function toast(message){$('#toast').textContent=message;$('#toast').style.display='block';clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('#toast').style.display='none',6000);}
async function api(path,data){const response=await fetch(path,data===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Home-Token':token},body:JSON.stringify(data)});const result=await response.json();if(!response.ok){const error=Error(result.error||'本机请求失败');error.status=response.status;throw error;}return result;}
function enrollmentMode(){return voiceMode==='enrollment'||speakerStartPending;}
function setBusy(value){jobBusy=value;busy=value||captureBusy||voiceModePending;const blocked=busy||enrollmentMode();$('#send').disabled=blocked;$('#message').disabled=blocked;$('#provider').disabled=blocked;$('#advance').disabled=blocked;$('#browserMic').disabled=blocked;document.querySelectorAll('[data-scene],.routine-mutation,[data-say]').forEach(b=>b.disabled=blocked);document.querySelectorAll('#profile button,#profile input').forEach(b=>b.disabled=jobBusy||captureBusy);renderVoiceControls();}
function renderVoiceControls(){
 const listening=commandListening&&!enrollmentMode();
 $('#mic').textContent=listening?'◉ 停止指令监听':'◉ 开始指令监听';
 $('#mic').classList.toggle('recording',listening);
 $('#mic').disabled=captureBusy||voiceModePending||speakerStartPending;
 $('#startCommands').disabled=commandListening||captureBusy||voiceModePending||speakerStartPending||jobBusy;
 $('#startCommands').textContent=commandListening?'指令监听已开启':'开始指令监听';
 $('#exitEnrollment').disabled=!enrollmentMode()||voiceModePending||speakerStartPending;
 $('#voiceModeStatus').textContent=enrollmentMode()?'声纹录入模式 · 不接收家居语音指令':commandListening?'指令监听 · 说“小方”加上你的要求':'待命 · 麦克风已关闭';
 $('#voiceModeStatus').classList.toggle('enrollment',enrollmentMode());
 $('#commandModeHint').textContent=enrollmentMode()?'正在录入声纹。文字、浏览器语音和模式操作暂停；完成后请手动点击“开始指令监听”。':'录入与指令监听分别开启；录入结束不会自动开启家居语音指令。';
}
function render(){if(!state)return;const container=$('#rooms');container.replaceChildren();for(const [key,r]of Object.entries(state.rooms)){const card=el('div','room'+(state.user_room===key?' selected':''));card.tabIndex=0;card.setAttribute('role','button');card.setAttribute('aria-label',`选择${r.name}`);card.setAttribute('aria-pressed',String(state.user_room===key));const top=el('div','room-top',r.name);top.append(el('small','',r.online?'● 在线模拟':'○ 离线 · 读数已冻结'));top.append(el('span','here',state.user_room===key?'我在这里':'点击选取此区域'));card.append(top);const readings=el('div','readings');for(const [value,unit,label]of [[r.temperature,'°C','空气温度'],[r.humidity,'%','相对湿度']]){const reading=el('div','reading');const strong=el('strong','',value.toFixed(1));strong.append(el('em','',unit));reading.append(strong,el('span','',label));readings.append(reading);}card.append(readings);const devices=el('div','devices');for(const [field,label]of [['ac_on','空调'],['fan_on','风扇'],['dehumidifier_on','除湿'],['humidifier_on','加湿'],['ventilation_on','通风'],['light_on','主灯']])devices.append(el('span','device'+(r[field]?' on':''),label+(r[field]?(field==='ac_on'?` ${r.target_temperature}°`:' ON'):' OFF')));card.append(devices);if(r.light_on){const light=el('div','light-strip',`主灯 ${r.brightness}% · ${r.color_temperature}K ${r.color_temperature<=3200?'暖光':'自然/冷光'}`);light.style.background=r.color_temperature<=3200?'#ffe0a6':'#e4efff';light.style.opacity=String(.45+r.brightness/180);card.append(light);}if(key==='study'){const desk=el('div','desk-light'+(r.desk_light_on?' lit':''),r.desk_light_on?`◒ 书桌灯 ${r.desk_brightness}% · ${r.desk_color_temperature}K`:'◒ 书桌灯 OFF · 独立区域');if(r.desk_light_on)desk.style.background=r.desk_color_temperature<=3200?'#ffe0a6':'#e4efff';card.append(desk);}card.append(el('div','air-flow',`气流 ${r.air_speed||.05} m/s · ${r.ventilation_on?'新风 '+r.ventilation_level+' 档':'新风关闭'}（模拟）`));const good=r.temperature>=state.profile.temperature-.8&&r.temperature<=state.profile.temperature+.8&&r.humidity>=state.profile.humidity_min&&r.humidity<=state.profile.humidity_max;card.append(el('div','room-status'+(good?' good':''),!r.online?'离线设备不可控制':good?'处于当前偏好范围':r.temperature>state.profile.temperature+.8?'温度偏高 · 可按需调节':r.humidity>state.profile.humidity_max?'湿度偏高 · 可按需除湿':'偏离舒适偏好'));const locate=async()=>{try{state=(await api('/api/location',{room:key})).state;room=key;render();$('#progress').textContent='当前位置已设为'+names[key]+' · 小方待命';await api('/api/voice/context',{room,provider:$('#provider').value});}catch(error){toast(error.message);}};card.onclick=locate;card.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();locate();}};container.append(card);}$('#activeRoom').textContent=state.user_room?'我在：'+names[state.user_room]:'位置未选取';$('#chartTitle').textContent=names[room]+' · 环境变化';$('#simTime').textContent=String(Math.floor(state.minutes/60)).padStart(2,'0')+':'+String(Math.floor(state.minutes%60)).padStart(2,'0');$('#prefSource').textContent=state.profile.source;drawChart();}
function drawChart(){const canvas=$('#chart'),ctx=canvas.getContext('2d'),w=900,h=220,pad=40;ctx.clearRect(0,0,w,h);const history=state.history;ctx.font='12px -apple-system';ctx.lineWidth=1;for(let i=0;i<=4;i++){const y=20+i*40;ctx.strokeStyle='#e9ece4';ctx.beginPath();ctx.moveTo(pad,y);ctx.lineTo(w-pad,y);ctx.stroke();ctx.fillStyle='#98a08f';ctx.fillText(String(36-i*4)+'°',0,y+4);ctx.fillText(String(90-i*15)+'%',w-32,y+4);}const first=history[0]?.minute||0,last=Math.max(first+1,history.at(-1)?.minute||1);for(const [field,color,min,max]of [['temperature','#729465',20,36],['humidity','#bc8b58',30,90]]){ctx.strokeStyle=color;ctx.lineWidth=3;ctx.beginPath();history.forEach((point,i)=>{const x=pad+(point.minute-first)/(last-first)*(w-2*pad),y=180-(point.rooms[room][field]-min)/(max-min)*160;i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.stroke();}ctx.fillStyle='#98a08f';ctx.fillText(first.toFixed(1)+' min',pad,208);ctx.fillText(last.toFixed(1)+' min',w-100,208);}
function bubble(text,role,meta){const b=el('div','bubble '+role,text);if(meta)b.append(el('small','',meta));$('#chat').append(b);$('#chat').scrollTop=$('#chat').scrollHeight;}
function renderTrace(trace){const container=$('#trace');container.replaceChildren();for(const item of trace){const d=el('details'),s=el('summary');s.append(el('span','node',item.node+' · '+item.elapsed+'s'),document.createTextNode(item.detail));d.append(s);const data=item.arguments||item.result||item.action;if(data)d.append(el('pre','',JSON.stringify(data,null,2)));container.append(d);}container.scrollLeft=container.scrollWidth;}
const presentedJobs=new Set();
async function pollJob(id){try{const job=await api('/api/jobs/'+id);if(job.user_id&&job.user_id!==currentMember)return;lastJob=job;renderTrace(job.trace);const talking=job.readback_status==='speaking';$('#progress').textContent=talking?'正在播报 · 可说“好了好了停止”打断':job.trace.at(-1)?.detail||'正在连接 MCP 服务…';if(job.status!=='running'&&!presentedJobs.has(id)){presentedJobs.add(id);bubble(job.text,'assistant',providerLabel(job.provider)+(job.elapsed?' · '+job.elapsed+'s':''));if(job.readback?.text)bubble(job.readback.text,'assistant',job.readback.rooms?.length?'调整后房间状态 · 实际模拟读数':'模式 / 任务反馈');}if(job.status==='running'||talking){setBusy(true);setTimeout(()=>pollJob(id),800);return;}$('#progress').textContent=job.status==='done'?(job.readback_status==='interrupted'?'播报已打断 · 已填模式参数保留':job.readback_status==='spoken'?'播报完成 · 可继续对话':'本轮完成 · 可继续对话'):'本轮停止 · 查看执行记录';if(job.readback_status==='failed')toast(job.readback_error);setBusy(false);await refresh();}catch(error){if(error.status===403){setBusy(false);return;}toast(error.message);$('#progress').textContent='连接中断 · 正在重连当前任务';setTimeout(()=>pollJob(id),2000);}}
$('#composer').onsubmit=async e=>{e.preventDefault();const message=$('#message').value.trim();if(!message)return;if(enrollmentMode())return toast('声纹录入期间不接收家居指令，请手动点击“开始指令监听”后再操作。');if(isBargeIn(message)){interruptSpeech();return;}if(busy)return;setBusy(true);try{const job=await api('/api/chat',{message,room,provider:$('#provider').value,user_id:currentMember,identity_source:'manual'});if(job.status==='ignored'){bubble(job.text,'assistant','未执行设备控制');toast(job.text);$('#progress').textContent=job.text;setBusy(false);return;}bubble(message,'user',names[room]+' · 当前房间');$('#message').value='';pollJob(job.id);}catch(error){toast(error.message);setBusy(false);}};
$('#message').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();$('#composer').requestSubmit();}};
document.querySelectorAll('[data-say]').forEach(b=>b.onclick=()=>{$('#message').value=b.dataset.say;$('#message').focus();});
document.querySelectorAll('[data-scene]').forEach(b=>b.onclick=async()=>{try{const result=await api('/api/reset',{scenario:b.dataset.scene});state=result.state;render();toast('已重置模拟读数与设备；个人偏好保留');}catch(error){toast(error.message);}});
$('#advance').onclick=async()=>{try{state=(await api('/api/advance',{minutes:5})).state;render();toast('已推进 5 分钟模拟时间');}catch(error){toast(error.message);}};
$('#profile').onsubmit=async e=>{e.preventDefault();const f=e.target;try{state=(await api('/api/profile',{temperature:Number(f.temperature.value),humidity_min:Number(f.humidity_min.value),humidity_max:Number(f.humidity_max.value),quiet:f.quiet.checked})).state;render();toast('舒适偏好已保存在本机');}catch(error){toast(error.message);}};
$('#export').onclick=()=>{if(!lastJob)return toast('请先完成一轮对话');const blob=new Blob([JSON.stringify({run:lastJob,state,exported_at:new Date().toISOString()},null,2)],{type:'application/json'});const a=el('a');a.href=URL.createObjectURL(blob);a.download='qingjian-demo-'+lastJob.id+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);};
function updateVoice(voice){if(!voice)return;voiceEnabled=voice.enabled===true;if(['idle','enrollment','commands'].includes(voice.mode))voiceMode=voice.mode;commandListening=voiceMode==='commands'&&voiceEnabled;$('#voiceStatus').textContent=(enrollmentMode()?'声纹录入模式 · 不接收家居语音指令\n':'')+(voice.detail||'待命')+(voiceMode==='commands'&&voice.transcript?'\n听到：'+voice.transcript:'');setBusy(jobBusy);renderCapturePrompt();if(!enrollmentMode()&&!captureBusy&&voice.job_id&&voice.job_id!==voiceJob&&(!lastJob||voice.job_id!==lastJob.id)){voiceJob=voice.job_id;setBusy(true);api('/api/jobs/'+voice.job_id).then(job=>{bubble(job.message,'user',job.source==='automation'?'定时 / 条件触发':(job.identity_source==='voiceprint'?'本机声纹已匹配':'手动选择身份')+' · '+memberName(job.user_id));pollJob(job.id);}).catch(error=>{toast(error.message);setBusy(false);});}}
async function applyVoiceResponse(result,expected){const voice=result.voice||(await api('/api/state')).voice;if(!voice||voice.mode!==expected)throw Error(voice?.detail||'语音模式未能切换，请重试。');updateVoice(voice);return voice;}
async function startCommandListening(){
 if(voiceModePending||captureBusy||speakerStartPending||jobBusy)return;
 voiceModePending=true;voiceTransitionVersion+=1;setBusy(jobBusy);
 try{
  if(recording)recognition?.stop();
  if(enrollmentMode())await applyVoiceResponse(await api('/api/speaker/exit',{}),'idle');
  const result=await api('/api/voice/start',{room,provider:$('#provider').value,mode:'commands'});
  const voice=await applyVoiceResponse(result,'commands');
  if(voice.enabled!==true)throw Error(voice.detail||'指令监听未开启，请检查 Mac 权限。');
  toast('指令监听已开启，请说“小方”加上你的要求。');
 }catch(error){toast(error.message);$('#voiceStatus').textContent=error.message;}
 finally{voiceModePending=false;setBusy(jobBusy);await loadMembers();}
}
async function stopCommandListening(){
 if(voiceModePending)return;voiceModePending=true;voiceTransitionVersion+=1;setBusy(jobBusy);
 try{if(recording)recognition?.stop();await applyVoiceResponse(await api('/api/voice/stop',{}),'idle');toast('指令监听已停止，麦克风已关闭。');}
 catch(error){toast(error.message);}
 finally{voiceModePending=false;setBusy(jobBusy);}
}
async function exitSpeakerEnrollment(){
 if(voiceModePending||speakerStartPending)return;voiceModePending=true;voiceTransitionVersion+=1;setBusy(jobBusy);
 try{await applyVoiceResponse(await api('/api/speaker/exit',{}),'idle');speakerUiFeedback=null;await loadMembers();toast('已结束录入，麦克风已关闭。当前未保存的录音已取消，以往已接受的片段保留。');}
 catch(error){toast(error.message);}
 finally{voiceModePending=false;setBusy(jobBusy);}
}
function setupVoice(){
 $('#mic').onclick=()=>commandListening?stopCommandListening():startCommandListening();
 $('#provider').onchange=()=>api('/api/voice/context',{room,provider:$('#provider').value}).catch(error=>toast(error.message));
 const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
 $('#browserMic').onclick=()=>{if(enrollmentMode())return toast('请先点击“开始指令监听”，再使用浏览器语音备选。');if(!SR)return toast('此浏览器不支持语音识别，请使用左侧 Mac 语音监听。');if(recording){recognition.stop();return;}recognition=new SR();recognition.lang='zh-CN';recognition.continuous=false;recognition.interimResults=true;recognition.onstart=()=>{recording=true;$('#browserMic').textContent='正在听…';};recognition.onresult=e=>{const text=Array.from(e.results).map(r=>r[0].transcript).join('');$('#message').value=text;if(busy&&isBargeIn(text)){interruptSpeech();return;}$('#voiceStatus').textContent='浏览器听到：'+text;if(Array.from(e.results).some(r=>r.isFinal)){if(!busy&&!enrollmentMode())$('#composer').requestSubmit();}};recognition.onerror=e=>toast('浏览器语音：'+e.error+'，请改用 Mac 语音监听');recognition.onend=()=>{recording=false;$('#browserMic').textContent='浏览器语音备选';};try{recognition.start();}catch(error){toast(error.message);}};
}
async function refresh(){const transition=voiceTransitionVersion;const result=await api('/api/state');state=result.state;room=state.user_room||room;setBusy(result.busy);render();await loadMembers();if(transition===voiceTransitionVersion)updateVoice(result.voice);if(++auditTick%3===0){loadAudit();loadRoutines();}}
async function boot(){try{const data=await api('/api/bootstrap');token=data.token;renderMembers(data.members);$('#readback').checked=data.readback_enabled!==false;state=data.state;room=state.user_room||room;$('#modelStatus').textContent=data.model.available?'● ChatGPT 订阅已登录':'○ '+data.model.message;const p=state.profile,f=$('#profile');for(const key of ['temperature','humidity_min','humidity_max'])f[key].value=p[key];f.quiet.checked=p.quiet;for(const run of data.recent.slice(0,3).reverse()){bubble(run.message,'user');bubble(run.text,'assistant','历史记录 · '+providerLabel(run.provider));}const active=data.active_job;if(active){setBusy(true);pollJob(active.id);}else if(data.recent[0]){lastJob=data.recent[0];renderTrace(lastJob.trace||[]);}render();setupVoice();updateVoice(data.voice);loadAudit();loadRoutines();setInterval(()=>refresh().catch(()=>{$('#modelStatus').textContent='本机服务连接中断';}),2000);setInterval(renderCapturePrompt,250);}catch(error){toast(error.message);$('#modelStatus').textContent='服务连接失败，请刷新';}}
boot();

async function loadAudit(){try{const data=await api('/api/voice/audit');$('#auditScore').textContent=data.positive_total?`带唤醒词：${data.positive_passed}/${data.positive_total} 正确（${data.positive_rate}%） · 无唤醒词：${data.negative_total} 条 / ${data.false_wakes} 次误触发 · ${data.accepted?'达到本轮演示验收门槛':'样本或结果尚未达到验收门槛'}`:'尚未标注真实语音样本，不能宣称达到85%。';const list=$('#auditList');list.replaceChildren();for(const event of data.events.slice(0,12)){const row=el('div','audit-row');row.append(el('small','',new Date(event.at*1000).toLocaleTimeString()+' · '+(event.wake_method==='english_verified'?'英文通道校验唤醒':event.wake_method==='user_reported_miss'?'人工记录漏识别':'原始转写')));row.append(el('p','',event.transcript||'未产生转写'));if(event.raw_transcript!==event.transcript)row.append(el('small','',`中文原文：${event.raw_transcript} · 英文：${event.english_transcript}`));row.append(el('p','caption',event.response||event.detail||''));const controls=el('div','audit-actions');for(const [label,expected,correct]of [['我说了小方，且结果正确',true,true],['我说了小方，但识别/执行有误',true,false],['我没说小方',false,true]]){const b=el('button','',label);b.onclick=async()=>{try{await api('/api/voice/mark',{id:event.id,expected_wake:expected,correct});loadAudit();}catch(error){toast(error.message);}};controls.append(b);}if(typeof event.expected_wake==='boolean')row.append(el('strong','',event.expected_wake?(event.correct?'已标注：带唤醒词 / 结果正确':'已标注：带唤醒词 / 结果有误'):'已标注：无唤醒词样本'));row.append(controls);list.append(row);}}catch(error){console.warn(error.message);}}
$('#auditRefresh').onclick=loadAudit;
$('#missedVoice').onclick=async()=>{try{await api('/api/voice/missed',{});loadAudit();toast('已计入一次真实语音漏识别失败样本');}catch(error){toast(error.message);}};

$('#clearLocation').onclick=async()=>{try{state=(await api('/api/location',{room:null})).state;render();toast('已清除当前位置，省略房间的请求将先询问位置');}catch(error){toast(error.message);}};

$('#readback').onchange=async()=>{try{await api('/api/readback',{enabled:$('#readback').checked});toast($('#readback').checked?'已开启执行后房间状态播报':'已关闭自动播报');}catch(error){toast(error.message);}};

function providerLabel(provider){return provider==='codex'?'Codex 订阅模型':provider==='scheduler'?'本机模式 / 自动任务':'离线规则演示 · 未调用大模型';}
function isBargeIn(text){return /好了好了(?:停止|停)?[，。！\s]*$|不用说了|不要说了|别说了|停止播报|停止说话|^小[方芳]?[，\s]*停一下$/.test(text);}
async function interruptSpeech(){try{await api('/api/interrupt',{});$('#progress').textContent='播报已停止 · 已填模式参数保留';toast('已停止播报并暂停配置；设备保持当前状态');loadRoutines();}catch(error){toast(error.message);}}
async function routineAction(data){if(enrollmentMode())return toast('声纹录入期间模式操作暂停，请先点击“开始指令监听”。');try{setBusy(true);const job=await api('/api/automation/action',data);bubble(data.mode_name||'任务操作','user','客户端操作');pollJob(job.id);}catch(error){toast(error.message);setBusy(false);}}
function chosenScope(requireKnown=false){if($('#modeScope').value==='all')return Object.keys(names);if(state.user_room)return[state.user_room];if(requireKnown)throw Error('请先选取房间，或把模式范围选为全屋');return[];}
$('#modeForm').onsubmit=e=>{e.preventDefault();const name=$('#modeName').value.trim();if(!name)return toast('请填写以“模式”结尾的名称');routineAction({operation:'upsert_mode',mode_name:name,rooms:chosenScope(),parameters:{}});};
$('#saveCurrentMode').onclick=()=>{try{const name=$('#modeName').value.trim();if(!name)return toast('请填写模式名称');routineAction({operation:'save_current_mode',mode_name:name,rooms:chosenScope(true)});}catch(error){toast(error.message);}};
$('#stopSpeaking').onclick=interruptSpeech;
$('#refreshRoutines').onclick=()=>loadRoutines();
const settingNames={ac_on:'空调开关',target_temperature:'空调温度 °C',target_humidity:'湿度目标 %',dehumidifier_on:'除湿开关',humidifier_on:'加湿开关',fan_on:'风扇开关',ventilation_on:'新风开关',ventilation_level:'新风档位',light_on:'主灯开关',brightness:'主灯亮度 %',color_temperature:'主灯色温 K',desk_light_on:'书桌灯开关',desk_brightness:'书桌亮度 %',desk_color_temperature:'书桌色温 K'};
async function loadRoutines(){try{const data=await api('/api/automations');$('#wizardState').textContent=data.active_wizard?`正在配置 ${data.active_wizard.name}：${data.active_wizard.question}（可直接回答，3分钟内有效；说“好了好了停止”暂停）`:'暂无进行中的模式问答；未填参数会保留为“未设置”。';const modes=$('#modeList');modes.replaceChildren();if(!data.modes.length)modes.append(el('p','caption','还没有保存模式。可先说“小方，我需要创建一个阅读模式”。'));for(const mode of data.modes){const card=el('div','mode-card');card.append(el('h3','',mode.name),el('p','caption',(mode.rooms.map(r=>names[r]).join('、')||'范围未设置')+' · v'+mode.version+' · '+({ready:'已保存',incomplete:'尚有未设置项目',paused:'问答已暂停'}[mode.status]||mode.status)));const details=el('details'),summary=el('summary','', '查看已保存参数 / 未设置项目');details.append(summary);if(!mode.rooms.length){const pending=el('div','parameter-grid');for(const[field,label]of Object.entries(settingNames)){const value=mode.parameters?.[field];pending.append(el('span','',label),el('span','',value===null||value===undefined?'未设置':typeof value==='boolean'?(value?'开启':'关闭'):String(value)));}details.append(pending);}for(const r of mode.rooms){details.append(el('strong','',names[r]));const grid=el('div','parameter-grid');for(const[field,value]of Object.entries(mode.configs[r]||{})){grid.append(el('span','',settingNames[field]||field),el('span','',value===null?'未设置':typeof value==='boolean'?(value?'开启':'关闭'):String(value)));}details.append(grid);}card.append(details);const actions=el('div','mode-actions');for(const[label,operation]of[['应用模式','apply_mode'],['继续配置','resume_mode']]){const b=el('button','routine-mutation',label);b.disabled=busy||enrollmentMode();b.onclick=()=>routineAction({operation,mode_name:mode.name,rooms:[]});actions.append(b);}card.append(actions);modes.append(card);}const tasks=$('#taskList');tasks.replaceChildren();if(!data.tasks.length)tasks.append(el('p','caption','暂无任务。用语音创建延时、指定时刻或温湿度条件任务。'));for(const task of data.tasks){const row=el('div','task-row');row.append(el('strong','',task.label),el('span','task-status',({pending:'等待执行',running:'执行中',completed:'已完成',failed:'执行失败',cancelled:'已取消',expired:'条件等待超时',missed:'错过执行窗口'}[task.status]||task.status)));row.append(el('p','caption','编号 '+task.id.slice(0,8)+' · '+(task.repeat==='daily'?'每天':'一次')+' · '+(task.trigger==='condition'?'条件满足后触发':new Date(task.due_at*1000).toLocaleString('zh-CN',{timeZone:'Australia/Sydney'})+' 悉尼时间')));if(task.conditions.length)row.append(el('p','',task.conditions.map(c=>names[c.room]+(c.field==='temperature'?'温度':'湿度')+c.operator+c.value+(c.field==='temperature'?'°C':'%')).join(' 且 ')+`，持续 ${task.hold_seconds} 秒`));if(task.last_error||task.note)row.append(el('p','caption',task.last_error||task.note));if(task.status==='pending'){const cancel=el('button','routine-mutation','取消此任务');cancel.disabled=busy||enrollmentMode();cancel.onclick=()=>routineAction({operation:'cancel_task',task_id:task.id});row.append(cancel);if(task.repeat==='once'&&task.trigger!=='condition'){const test=el('button','routine-mutation','测试：提前执行本次');test.disabled=busy||enrollmentMode();test.onclick=()=>routineAction({operation:'run_task_now',task_id:task.id});row.append(test);}}if(task.test_advanced)row.append(el('p','caption','此任务由用户提前测试；完成后不会在原预约时间再次执行。原时间：'+new Date(task.original_due_at*1000).toLocaleString('zh-CN',{timeZone:'Australia/Sydney'})));tasks.append(row);}}catch(error){console.warn(error.message);}}

function memberName(id){return memberData?.members.find(m=>m.id===id)?.name||'默认成员';}
function speakerResultKey(result){return result?JSON.stringify([result.capture_id,result.at,result.kind,result.status,result.user_id,result.expected_user_id,result.samples,result.reason,result.passed]):'';}
function capturePromptText(capture,processing,pending,samples,now=Date.now()/1000,mode='idle',lastResult=null){
 const kept=`已录入 ${samples}/3 段保留。`;
 if(capture){
  if(processing||capture.phase==='processing')return `录音已结束，正在本机提取声音特征，请稍候。${kept}`;
  if(capture.phase==='recording'&&typeof capture.recording_started_at==='number'&&Number.isFinite(capture.recording_started_at)){
   const minimum=Number.isFinite(capture.min_duration_seconds)?capture.min_duration_seconds:15;
   const maximum=Number.isFinite(capture.max_duration_seconds)?capture.max_duration_seconds:30;
   const silence=Number.isFinite(capture.silence_seconds)?capture.silence_seconds:1.6;
   const elapsed=Math.max(0,now-capture.recording_started_at),remaining=Math.max(0,Math.ceil(maximum-elapsed));
   if(capture.finish_requested)return `已请求结束本段，等待 Mac 停止采集并上传，请稍候。${kept}`;
   if(remaining===0)return `已达到最长 ${maximum} 秒，等待 Mac 完成采集并上传；请勿重复点击。${kept}`;
   return `● 正在录音 · 已录 ${Math.floor(elapsed)} 秒 / 最长 ${maximum} 秒（上限剩余 ${remaining} 秒）。${elapsed<minimum?`请自然朗读，录满 ${minimum} 秒后停顿 ${silence} 秒会自动结束；`:`现在停顿 ${silence} 秒可自动结束；`}也可录满 5 秒后点击“我读完了，结束本段”。\n${capture.prompt||'请自然朗读完整句子，保持适当音量。'}`;
  }
  return `等待 Mac 麦克风准备就绪，请先不要朗读。看到网页或 Mac 窗口“● 正在录音”后再开始说话。${kept}`;
 }
 if(pending)return `正在连接 Mac 麦克风，请先不要朗读。看到“● 正在录音”后再开始说话。${kept}`;
 if(mode==='enrollment')return `${lastResult?.status==='enrolled'?'本段已保存，':'本段已结束，'}麦克风已关闭。${kept}${samples<3?`可录入第 ${samples+1} 段`:'可独立验证声音'}，或手动点击“开始指令监听”；不会自动接收家居语音指令。`;
 return samples>=3?'三段已录满，可验证声音；需要下达家居语音指令时请手动点击“开始指令监听”。':`点击录入第 ${samples+1} 段，等待“● 正在录音”后朗读；默认录满 15 秒后停顿 1.6 秒自动结束，持续说话最长 30 秒。${kept}`;
}
function renderCapturePrompt(){
 if(!memberData)return;
 const speaker=memberData.speaker||{},capture=speaker.capture,samples=(speaker.profiles||[]).find(p=>p.user_id===currentMember)?.samples||0;
 const pending=speakerStartPending&&speakerUiFeedback?.user_id===currentMember;
 const text=capturePromptText(capture,speaker.processing,pending,samples,Date.now()/1000,voiceMode,speaker.last_result);
 if($('#capturePrompt').textContent!==text)$('#capturePrompt').textContent=text;
 $('#capturePrompt').classList.toggle('capturing',!!capture||pending);
 $('#capturePrompt').setAttribute('aria-busy',String(!!capture||pending));
 const manualReady=capture?.phase==='recording'&&typeof capture.recording_started_at==='number'&&Date.now()/1000-capture.recording_started_at>=5;
 $('#finishCapture').disabled=!manualReady||speakerFinishPending||capture?.finish_requested===true;
 $('#finishCapture').textContent=capture?.finish_requested?'正在结束本段…':'我读完了，结束本段';
}
function renderSpeakerResult(speaker,samples){
 const result=speaker.last_result;
 const relevant=result&&(!result.user_id||result.user_id===currentMember||result.expected_user_id===currentMember);
 const feedback=speakerUiFeedback?.user_id===currentMember?speakerUiFeedback:null;
 const newResult=relevant&&(!feedback||speakerResultKey(result)!==feedback.previousResultKey);
 if(feedback&&!newResult){$('#speakerResult').textContent=feedback.text;return;}
 if(relevant){
  const failed=['error','expired','failed','insufficient_audio'].includes(result.status)||result.passed===false;
  const reason=result.reason||result.detail||result.message||(result.status==='matched'?'声音匹配成功；这是相似度判断，不是身份认证。':'本段已处理，请查看录入进度。');
  $('#speakerResult').textContent=failed?`${reason} 已录入 ${samples}/3 段保留；${samples<3?`可重新录入第 ${samples+1} 段。`:'可重新验证声音。'}`:reason;
  if(newResult)speakerUiFeedback=null;
 }else if(!feedback){$('#speakerResult').textContent='';}
}
function renderMembers(data){
 if(!data)return;memberLoadSequence+=1;memberData=data;
 const previous=currentMember;currentMember=data.current_user_id;
 const select=$('#memberSelect'),signature=data.members.map(m=>m.id+':'+m.name).join('|');
 if(select.dataset.signature!==signature){select.replaceChildren();for(const member of data.members){const option=el('option','',member.name);option.value=member.id;select.append(option);}select.dataset.signature=signature;}select.value=currentMember;
 if(previous!==currentMember){$('#chat').replaceChildren();bubble('已切换到 '+memberName(currentMember)+'。偏好、位置、模式与任务分别保存；设备仍为全家共享。','assistant');lastJob=null;speakerUiFeedback=null;renderTrace([]);$('#speakerConsent').checked=false;loadRoutines();}
 $('#identitySource').textContent=(data.identity_source==='voiceprint'?'本机声纹匹配':'手动选择身份')+' · '+memberName(currentMember);
 $('#autoIdentify').checked=data.auto_identify===true;
 const speaker=data.speaker||{},model=speaker.model||{},capture=speaker.capture,profile=(speaker.profiles||[]).find(p=>p.user_id===currentMember),samples=profile?.samples||0;
 captureBusy=!!(speakerStartPending||capture||speaker.processing);setBusy(jobBusy);
 $('#speakerModelStatus').textContent=({missing:'本机声纹模型尚未准备',preparing:'正在准备本机声纹模型…',ready:'本机声纹模型已就绪',error:'本机声纹模型准备失败'}[model.state]||'声纹状态未知')+(model.detail?' · '+model.detail:'');
 $('#prepareSpeaker').disabled=model.state==='preparing'||captureBusy;
 $('#prepareSpeaker').textContent=model.state==='ready'?'检查本机声纹模型':'准备本机声纹模型';
 $('#memberSpeakerState').textContent=profile?.ready?(profile.verified?'已注册并通过独立验证':'已录满 3 段 · 请独立验证'):`已录入 ${samples}/3 段`;
 $('#captureProgress').value=samples;
 $('#enrollSpeaker').textContent=`录入第 ${Math.min(samples+1,3)} 段 · 默认 15 秒`;
 $('#enrollSpeaker').disabled=busy||model.state!=='ready'||samples>=3;
 $('#verifySpeaker').disabled=busy||model.state!=='ready'||!profile?.ready;
 $('#cancelCapture').disabled=speakerStartPending||!capture;
 $('#clearSpeaker').disabled=jobBusy||captureBusy||!samples;
 $('#deleteMember').disabled=jobBusy||captureBusy||currentMember==='default';
 $('#memberSelect').disabled=captureBusy;$('#autoIdentify').disabled=captureBusy;
 renderCapturePrompt();renderSpeakerResult(speaker,samples);
 if(state&&loadedProfileMember!==currentMember){const f=$('#profile'),p=state.profile;for(const key of ['temperature','humidity_min','humidity_max'])f[key].value=p[key];f.quiet.checked=p.quiet;loadedProfileMember=currentMember;}
}
async function loadMembers(){const sequence=++memberLoadSequence;try{const data=await api('/api/members');if(sequence!==memberLoadSequence)return;renderMembers(data);}catch(error){if(sequence!==memberLoadSequence)return;const text='声纹状态暂时无法刷新：'+error.message;$('#speakerResult').textContent=speakerUiFeedback?.text||text;}}
$('#memberForm').onsubmit=async e=>{e.preventDefault();const name=$('#memberName').value.trim();if(!name)return;try{renderMembers(await api('/api/members',{name}));$('#memberName').value='';toast('成员已建立，请在列表中明确选择后录入声音');}catch(error){toast(error.message);}};
$('#memberSelect').onchange=async()=>{try{const data=await api('/api/members/select',{user_id:$('#memberSelect').value});state=(await api('/api/state')).state;renderMembers(data);room=state.user_room||'living';render();loadRoutines();await api('/api/voice/context',{room,provider:$('#provider').value});}catch(error){toast(error.message);loadMembers();}};
$('#deleteMember').onclick=async()=>{if(!confirm('删除 '+memberName(currentMember)+' 及其个人模式、任务、历史和声纹？共享设备状态不会因此复位。'))return;try{const data=await api('/api/members/delete',{user_id:currentMember,confirm:true});state=(await api('/api/state')).state;renderMembers(data);render();loadRoutines();}catch(error){toast(error.message);}};
$('#prepareSpeaker').onclick=async()=>{try{await api('/api/speaker/prepare',{});await loadMembers();toast('模型准备已在后台开始，可继续查看页面');}catch(error){toast(error.message);}};
$('#autoIdentify').onchange=async()=>{try{renderMembers(await api('/api/speaker/settings',{auto_identify:$('#autoIdentify').checked}));toast($('#autoIdentify').checked?'原生语音需先通过声纹识别；未知身份不会执行':'原生语音使用当前手动选择的成员');}catch(error){toast(error.message);loadMembers();}};
async function startSpeakerCapture(kind){
 if(speakerStartPending||captureBusy||jobBusy||voiceModePending)return;
 if(kind==='enroll'&&!$('#speakerConsent').checked)return toast('请先阅读并勾选当前成员的本机声纹录入同意说明');
 const owner=currentMember,consent=$('#speakerConsent').checked,samples=(memberData?.speaker?.profiles||[]).find(p=>p.user_id===owner)?.samples||0;
 const previousResultKey=speakerResultKey(memberData?.speaker?.last_result);
 speakerStartPending=true;voiceTransitionVersion+=1;
 speakerUiFeedback={user_id:owner,previousResultKey,text:`正在等待 Mac 麦克风就绪，请先不要朗读。已录入 ${samples}/3 段会保留。`};
 if(memberData)renderMembers(memberData);
 try{
  if(recording)recognition?.stop();
  const started=await api('/api/voice/start',{room,provider:$('#provider').value,mode:'enrollment'});
  if(started.voice)updateVoice(started.voice);
  if(started.voice?.enabled!==true||started.voice.mode!=='enrollment')throw Error(started.voice?.detail||'声纹录入模式未能启动，请检查 Mac 权限后重试。');
  const result=await api('/api/speaker/capture',{kind,user_id:owner,consent});
  if(!result.capture)throw Error('录音请求尚未建立，请检查 Mac 语音窗口后重试。');
  if(memberData)renderMembers({...memberData,speaker:result});
  toast('正在等待 Mac 麦克风就绪；出现“● 正在录音”后再朗读。');
 }catch(error){
  const text=`${error.message} 已录入 ${samples}/3 段保留；${samples<3?`可重试录入第 ${samples+1} 段。`:'可重新验证声音。'}`;
  speakerUiFeedback={user_id:owner,previousResultKey,text,error:true};
  $('#speakerResult').textContent=text;toast(text);
 }finally{
  speakerStartPending=false;
  if(memberData)renderMembers(memberData);
  await loadMembers();
 }
}
async function finishSpeakerCapture(){
 const capture=memberData?.speaker?.capture;
 if(speakerFinishPending||!capture||capture.phase!=='recording'||typeof capture.recording_started_at!=='number')return;
 if(Date.now()/1000-capture.recording_started_at<5)return toast('请至少录满 5 秒，再点击结束本段。');
 if(capture.finish_requested)return;
 speakerFinishPending=true;renderCapturePrompt();
 try{
  const result=await api('/api/speaker/finish',{capture_id:capture.id});
  if(memberData)renderMembers({...memberData,speaker:result.capture?result:{...memberData.speaker,capture:{...capture,finish_requested:true}}});
  toast('已请求结束本段，正在等待 Mac 停止采集并上传。');
 }catch(error){speakerUiFeedback={user_id:currentMember,previousResultKey:speakerResultKey(memberData?.speaker?.last_result),text:error.message,error:true};$('#speakerResult').textContent=error.message;toast(error.message);}
 finally{speakerFinishPending=false;renderCapturePrompt();await loadMembers();}
}
$('#enrollSpeaker').onclick=()=>startSpeakerCapture('enroll');
$('#verifySpeaker').onclick=()=>startSpeakerCapture('verify');
$('#finishCapture').onclick=finishSpeakerCapture;
$('#startCommands').onclick=startCommandListening;
$('#exitEnrollment').onclick=exitSpeakerEnrollment;
$('#cancelCapture').onclick=async()=>{try{await api('/api/speaker/cancel',{});speakerUiFeedback=null;await loadMembers();toast('本段已取消，已接受的片段仍保留');}catch(error){toast(error.message);}};
$('#clearSpeaker').onclick=async()=>{if(!confirm('清除 '+memberName(currentMember)+' 的全部本机声纹特征，并从第 1 段重新录入？'))return;try{await api('/api/speaker/delete',{user_id:currentMember,confirm:true});$('#speakerConsent').checked=false;$('#speakerResult').textContent='已清除本机声纹；个人偏好、模式和任务仍保留。';await loadMembers();}catch(error){toast(error.message);}};
