const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const assert = require('node:assert/strict');
const timeCore = require('../../backend/static/js/timeline_time_core.js');
const SOURCE = fs.readFileSync(path.join(__dirname, '../../backend/static/js/timeline.js'), 'utf8');
function node(tag = 'div') {
  const n = { tagName: tag.toUpperCase(), style: {}, dataset: {}, children: [], classList: {add(){},remove(){},toggle(){}}, addEventListener(){}, appendChild(c){this.children.push(c);}, getBoundingClientRect(){return {left:0,top:0,width:1000,height:2000};}, setAttribute(){}, removeAttribute(){} };
  Object.defineProperty(n, 'innerHTML', {set(){this.children=[];},get(){return '';}});
  if (tag === 'canvas') n.getContext = () => ({font:'',measureText(text){return {width: Array.from(text).length * .6 * Number.parseFloat(this.font.split('px')[0].split(' ').at(-1))};}});
  return n;
}
function harness() {
  const layer=node(), nodes=new Map([['textOverlayPreviewLayer',layer]]);
  const sandbox = { console, ...timeCore, currentVideo:{stem:'title'},currentVideoVersion:'raw',currentVideoData:null,
    canvasSettings:{aspect_ratio:'original'}, navigator:{userAgent:'node'},
    mainPlayer:{duration:10,currentTime:0,paused:true,src:'/input.mp4',videoWidth:1000,videoHeight:2000,getBoundingClientRect(){return {left:0,top:0,width:1000,height:2000};},load(){},pause(){},addEventListener(){},play(){return Promise.resolve();}},
    document:{getElementById(id){return nodes.get(id)||null;},querySelectorAll(){return [];},querySelector(){return null;},addEventListener(){},createElement:node,body:{classList:{add(){},remove(){},toggle(){}},appendChild(){}},documentElement:{style:{}}},
    localStorage:{getItem(){return null;},setItem(){},removeItem(){}},fetch:async()=>({ok:true,json:async()=>({})}),
    setTimeout(){return 1;},clearTimeout(){},setInterval(){return 1;},clearInterval(){},requestAnimationFrame(fn){fn();return 1;},cancelAnimationFrame(){},
    getVideoDisplayRect(){return {left:0,top:0,width:1000,height:2000};},getEditedTimelineTime(){return sandbox.mainPlayer.currentTime;},showToast(){},formatTime(t){return String(t);},renderMediaList(){},loadAudioWaveform(){},maybeSwitchToProxy(){}
  };
  vm.createContext(sandbox); vm.runInContext('globalThis.window=globalThis;',sandbox);
  const hooks=';videoClipsState=[{id:"video",start:0,end:10,at:0}]; selectedClipId="video";globalThis.api={layout:titleFramePreviewLayout,render:_renderTextOverlayPreviewNow,select:selectTextClip,remove:deleteTextClipById,export:buildTimelineRenderPayload,snapshot:getTimelineProjectSnapshot,set(text,overlay=[],music=[]){getTextTrack().clips=text;getOverlayTrack().clips=overlay;getMusicTrack().clips=music;selectedTextClipId=null;},selected(id){selectedTextClipId=id;}};';
  vm.runInContext(SOURCE+hooks,sandbox,{filename:'timeline.js'});return {s:sandbox,api:sandbox.api,layer};
}
const title = (extra={}) => ({id:'txt_title',kind:'title',text:'TITLE RIÊNG',at:0,dur:2,pos:{x:.5,y:.2},boxWidthPct:.9,boxWidthLocked:true,style:{fontSize:160,color:'#FFFFFF',outlineWidth:0,bold:true},titleFrame:{background:'#000000',heightPct:.14,hideSubtitles:true},...extra});
test('title frame rectangle uses fixed normalized dimensions and clamps entire bounds',()=>{
  const h=harness(),c=title({pos:{x:0,y:1}}),r=h.api.layout(c,{width:1000,height:2000});
  assert.equal(r.width,900);assert.equal(r.height,280);assert.equal(r.x,.45);assert.equal(r.y,.93);
  c.boxWidthPct=2;c.titleFrame.heightPct=2;const max=h.api.layout(c,{width:1000,height:2000});assert.equal(max.width,1000);assert.equal(max.height,1200);
});
test('long multilingual title wraps/shrinks inside frame without changing rectangle size',()=>{
  const h=harness(),c=title({text:'Tiêu đề thật dài với tiếng Việt 中文 '.repeat(20)});const r=h.api.layout(c,{width:1000,height:2000});
  assert.equal(r.width,900);assert.equal(r.height,280);assert.ok(r.fontSize<160*2000/1920);assert.ok(r.lines.length*r.fontSize*1.2<=r.height-2*r.paddingY+.001);
});
for(const background of ['#000000','#FFFFFF']) test('preview uses actual fixed '+background+' frame and zero outline',()=>{
  const h=harness(),c=title();c.titleFrame.background=background;h.api.set([c]);h.api.render();
  assert.equal(h.layer.children.length,1);const box=h.layer.children[0],text=box.children[0];assert.equal(box.style.background,background);assert.equal(box.style.width,'900px');assert.equal(box.style.height,'280px');assert.equal(text.style.textShadow,'none');assert.ok(text.style.webkitTextStroke.startsWith('0px'));
});
test('empty title still shows rectangle, only during its time interval',()=>{
  const h=harness();h.api.set([title({text:'',at:1,dur:2})]);h.api.render();assert.equal(h.layer.children.length,0);h.s.mainPlayer.currentTime=1.5;h.api.render();assert.equal(h.layer.children.length,1);h.s.mainPlayer.currentTime=3.1;h.api.render();assert.equal(h.layer.children.length,0);
});
test('music/voice data URLs never render as broken overlay images; real image overlays remain',()=>{
  const h=harness();h.api.set([title()],[{id:'ov_pic',src:'data:image/png;base64,AAAA',at:0,dur:2,pos:{x:.5,y:.5}}],[{id:'mus_title',src:'data:audio/wav;base64,AAAA',titleClipId:'txt_title',at:0,dur:2}]);h.api.render();
  assert.equal(h.layer.children.length,2);assert.equal(h.layer.children.filter(n=>n.tagName==='IMG').length,1);assert.ok(!h.layer.children.some(n=>String(n.src||'').startsWith('data:audio/')));
});
test('title selection and deletion route to dedicated editor and voice-aware removal',()=>{
  const h=harness(),calls=[];h.s.StudioTitleFrames={open(id){calls.push(['open',id]);},remove(id){calls.push(['remove',id]);}};h.api.set([title()]);h.api.select('txt_title');h.api.remove('txt_title');assert.deepEqual(calls,[['open','txt_title'],['remove','txt_title']]);
});
test('title export and project snapshot retain frame colors height hide and exact zero stroke',()=>{
  const h=harness(),c=title();h.api.set([c]);const exported=h.api.export().text_clips[0];assert.equal(exported.kind,'title');assert.equal(exported.boxWidthLocked,true);assert.equal(exported.style.outlineWidth,0);assert.equal(exported.titleFrame.heightPct,.14);assert.equal(exported.titleFrame.hideSubtitles,true);assert.equal(exported.titleFrame.background,'#000000');
  const snapshot=h.api.snapshot();assert.ok(snapshot.tracks.some(track=>track.clips.some(clip=>clip.id==='txt_title'&&clip.titleFrame.heightPct===.14)));
});
