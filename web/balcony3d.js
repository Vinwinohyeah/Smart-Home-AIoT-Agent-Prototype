'use strict';
// Orthographic 3D projection of validated schematic geometry; no measured heights.
window.balcony3D = function(plan) {
  const root=document.createElement('section');root.className='balcony-3d';
  const title=document.createElement('h4');title.textContent='阳台 3D 结构示意 · 待核实';
  const note=document.createElement('p');note.className='small muted';note.textContent='拖动旋转，滚轮缩放。仅展示有依据的局部结构；长度、比例和高度未测量，竖向高度仅用于区分构件。此图不用于日照模拟。';
  const canvas=document.createElement('canvas');canvas.width=1000;canvas.height=650;canvas.tabIndex=0;canvas.setAttribute('aria-label','可旋转阳台三维结构示意图。可使用下方按钮调整视角，结构说明见图例。');
  const controls=document.createElement('div');controls.className='view-controls';
  root.append(title,note,canvas,controls);
  let yaw=-0.5,pitch=0.85,zoom=1,drag=null;
  const ctx=canvas.getContext('2d');
  const colors={wall:'#607d75',glass:'#78b6c8',screen:'#b5a172',door:'#7ea280',column:'#78808d',drain:'#467fba',obstacle:'#c48f67',unknown:'#a490bb'};
  const vertices=plan.areas.flatMap(a=>a.points);
  const xs=vertices.map(p=>p.x),ys=vertices.map(p=>p.y);
  const cx=(Math.min(...xs)+Math.max(...xs))/2,cy=(Math.min(...ys)+Math.max(...ys))/2;
  const span=Math.max(35,Math.max(...xs)-Math.min(...xs),Math.max(...ys)-Math.min(...ys));
  function project(p,z=0){const x=p.x-cx,y=p.y-cy;const u=x*Math.cos(yaw)-y*Math.sin(yaw),v=x*Math.sin(yaw)+y*Math.cos(yaw);const scale=470/span*zoom;return {x:500+u*scale,y:365+(v*Math.sin(pitch)-z*Math.cos(pitch))*scale,depth:v*Math.cos(pitch)+z*Math.sin(pitch)};}
  function draw(){
    ctx.clearRect(0,0,1000,650);ctx.fillStyle='#f4f6f1';ctx.fillRect(0,0,1000,650);
    const faces=[],marks=[];
    function face(points,color,dashed=false){faces.push({points,color,dashed,depth:points.reduce((s,p)=>s+p.depth,0)/points.length});}
    plan.areas.forEach(a=>face(a.points.map(p=>project(p)), '#dce6da',true));
    plan.elements.forEach((e,i)=>{
      const color=colors[e.kind]||colors.unknown,pt=e.points[0];
      const height={wall:e.label.includes('矮墙')?12:23,glass:/门|窗/.test(e.label)?24:12,screen:26,door:24,column:28,drain:0,obstacle:5,unknown:0}[e.kind];
      const uncertain=e.confidence!=='observed'||e.kind==='unknown';
      if(e.points.length===2){const end=e.points[1];
        if(e.kind==='unknown')face([project(pt),project(end)],color,true);
        else face([project(pt),project(end),project(end,height),project(pt,height)],color,uncertain);
      } else if(e.kind==='column'){
        for(let j=0;j<12;j++){const a=j*Math.PI/6,b=(j+1)*Math.PI/6;const p={x:pt.x+2*Math.cos(a),y:pt.y+2*Math.sin(a)},q={x:pt.x+2*Math.cos(b),y:pt.y+2*Math.sin(b)};face([project(p),project(q),project(q,height),project(p,height)],color,uncertain);}
      } else {const r=e.kind==='drain'?1.1:2.5;face([{x:pt.x-r,y:pt.y-r},{x:pt.x+r,y:pt.y-r},{x:pt.x+r,y:pt.y+r},{x:pt.x-r,y:pt.y+r}].map(p=>project(p,height)),color,uncertain);}
      marks.push({p:project(pt,height),text:String(i+1)});
    });
    faces.sort((a,b)=>a.depth-b.depth).forEach(f=>{ctx.beginPath();f.points.forEach((p,i)=>i?ctx.lineTo(p.x,p.y):ctx.moveTo(p.x,p.y));if(f.points.length>2)ctx.closePath();ctx.globalAlpha=.8;ctx.fillStyle=f.color;if(f.points.length>2)ctx.fill();ctx.globalAlpha=1;ctx.strokeStyle='#456259';ctx.lineWidth=2;ctx.setLineDash(f.dashed?[7,5]:[]);ctx.stroke();});
    ctx.setLineDash([]);ctx.font='bold 17px sans-serif';marks.forEach(m=>{ctx.fillStyle='#fff';ctx.beginPath();ctx.arc(m.p.x,m.p.y,12,0,2*Math.PI);ctx.fill();ctx.fillStyle='#243e38';ctx.textAlign='center';ctx.fillText(m.text,m.p.x,m.p.y+6);});
    ctx.textAlign='left';ctx.fillStyle='#435950';ctx.font='19px sans-serif';ctx.fillText('局部结构示意 · 非实测模型',24,35);ctx.font='16px sans-serif';ctx.fillText('虚线表示近似范围或未确认结构；未显示的区域不代表不存在。',24,625);
  }
  function control(label,fn){const b=document.createElement('button');b.type='button';b.className='secondary';b.textContent=label;b.addEventListener('click',()=>{fn();draw();});controls.append(b);}
  control('左转',()=>yaw-=.3);control('右转',()=>yaw+=.3);control('俯视',()=>pitch=Math.PI/2);control('放大',()=>zoom=Math.min(1.7,zoom+.15));control('缩小',()=>zoom=Math.max(.5,zoom-.15));control('复位',()=>{yaw=-.5;pitch=.85;zoom=1;});
  canvas.addEventListener('pointerdown',e=>{drag=[e.clientX,e.clientY];canvas.setPointerCapture(e.pointerId);});
  canvas.addEventListener('pointermove',e=>{if(!drag)return;yaw+=(e.clientX-drag[0])*.008;pitch=Math.max(.15,Math.min(Math.PI/2,pitch+(e.clientY-drag[1])*.008));drag=[e.clientX,e.clientY];draw();});
  canvas.addEventListener('pointerup',()=>drag=null);canvas.addEventListener('pointercancel',()=>drag=null);canvas.addEventListener('lostpointercapture',()=>drag=null);
  canvas.addEventListener('wheel',e=>{e.preventDefault();zoom=Math.max(.5,Math.min(1.7,zoom-e.deltaY*.001));draw();},{passive:false});
  const legend=document.createElement('ul');legend.className='small';plan.elements.forEach((e,i)=>{const li=document.createElement('li');li.textContent=`${i+1}. ${e.label} · ${{observed:'可见结构',inferred:'位置推断',unknown:'待确认'}[e.confidence]} · 视角 ${e.views.join('、')}`;legend.append(li);});root.append(legend);draw();return root;
};
