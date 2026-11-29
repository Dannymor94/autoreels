/** Browser-only export of the existing isolated, silent three-second demo.
 * No general source paths, upload, server process, or real project rendering. */
import type {CutDemoView} from "./api/client";
import {muxFixtureMp4} from "./fixtureMp4";

const FPS=30,W=96,H=160,MAX_FRAMES=180;
type Frame={source:number;text:string;window:number};
export type CutExportPlan={frames:Frame[];crop:[number,number,number,number];revision:number;sha:string;uid:string;duration:number};
const finite=(n:number)=>Number.isFinite(n);
const near=(a:number,b:number)=>Math.abs(a-b)<0.00001;
const digest=(s:string)=>/^[a-f0-9]{64}$/.test(s);
export function savedCutPlan(view:CutDemoView):CutExportPlan{
  if(!view.enabled||view.source_duration!==3||!Number.isInteger(view.revision)||view.revision<0||
     !digest(view.plan_sha256)||!digest(view.clip_uid))throw Error("Демонстрационная ревизия недоступна.");
  const matches=view.plans.filter(p=>p.plan_sha256===view.plan_sha256);
  if(matches.length!==1)throw Error("Неоднозначная ревизия.");
  const p=matches[0];
  if(JSON.stringify(p.removed)!==JSON.stringify(view.current_removed))throw Error("Нарезка изменилась.");
  if(p.music?.length||p.graphic?.length||p.dip_ms)throw Error("Для локального тестового экспорта сначала отключите звук, графические слои и переходы.");
  if(!finite(p.duration)||p.duration<=0||p.duration>6||!p.windows.length||p.windows.length>3)
    throw Error("Длительность вне тестового диапазона.");
  const crop=p.crop??[0,0,W,H];
  if(crop.length!==4||!crop.every(Number.isInteger)||crop[0]<0||crop[1]<0||
     crop[2]<1||crop[3]<1||crop[0]+crop[2]>W||crop[1]+crop[3]>H)throw Error("Недопустимое кадрирование.");
  if(p.rates&&(p.rates.length!==p.windows.length||p.rates.some(r=>![50,100,200].includes(r))))
    throw Error("Неподдерживаемая скорость.");
  let end=0;
  for(const [i,w] of p.windows.entries()){
    if(![w.source_start,w.source_end,w.output_start,w.output_end].every(finite)||
       w.source_start<0||w.source_end>3||w.source_start>=w.source_end||
       !near(w.output_start,end)||w.output_end<=w.output_start||
       !near((w.output_end-w.output_start)*(p.rates?.[i]??100)/100,w.source_end-w.source_start))
      throw Error("Неподдерживаемые окна монтажа.");
    end=w.output_end;
  }
  if(!near(end,p.duration)||view.sentences.length!==3||view.sentences.some(s=>
      !Number.isInteger(s.number)||!finite(s.start)||!finite(s.end)||s.start<0||s.end>3||s.end<=s.start||
      typeof s.text!=="string"||s.text.length>80))throw Error("Неподдерживаемый текст.");
  const count=Math.round(p.duration*FPS);
  if(count<1||count>MAX_FRAMES)throw Error("Недопустимое число кадров.");
  const frames=Array.from({length:count},(_,i)=>{
    const t=Math.min((i+0.5)/FPS,p.duration-0.000001);
    const window=p.windows.findIndex(w=>t>=w.output_start&&t<w.output_end);
    if(window<0)throw Error("Разрыв монтажного плана.");
    const w=p.windows[window],source=w.source_start+(t-w.output_start)*(p.rates?.[window]??100)/100;
    const cue=view.sentences.find(s=>!p.removed.includes(s.number)&&s.start<=source&&source<s.end);
    return {source,text:cue?.text??"",window};
  });
  return {frames,crop:[crop[0],crop[1],crop[2],crop[3]],revision:view.revision,sha:view.plan_sha256,uid:view.clip_uid,duration:count/FPS};
}
function waitVideo(video:HTMLVideoElement,event:string,signal:AbortSignal,action:()=>void):Promise<void>{
  return new Promise((resolve,reject)=>{
    const cleanup=()=>{video.removeEventListener(event,ok);video.removeEventListener("error",bad);signal.removeEventListener("abort",bad);};
    const ok=()=>{cleanup();resolve();};
    const bad=()=>{cleanup();reject(Error("Декодирование исходника прервано."));};
    if(signal.aborted){bad();return;}
    video.addEventListener(event,ok,{once:true});video.addEventListener("error",bad,{once:true});
    signal.addEventListener("abort",bad,{once:true});
    try{action();}catch{bad();}
  });
}
export function abortable<T>(work:Promise<T>,signal:AbortSignal):Promise<T>{
  return new Promise((resolve,reject)=>{
    const cleanup=()=>signal.removeEventListener("abort",stop);
    const stop=()=>{cleanup();reject(Error("Экспорт отменён или превышен лимит времени."));};
    work.then(value=>{cleanup();resolve(value);},error=>{cleanup();reject(error);});
    if(signal.aborted)stop();else signal.addEventListener("abort",stop,{once:true});
  });
}
export async function renderSavedCut(plan:CutExportPlan,signal:AbortSignal,onProgress:(done:number)=>void):Promise<Blob>{
  if(!isSecureContext||typeof VideoEncoder==="undefined"||typeof VideoDecoder==="undefined"||typeof VideoFrame==="undefined")
    throw Error("Локальный H.264 недоступен в этом браузере.");
  const controller=new AbortController(),abort=()=>controller.abort();
  if(signal.aborted)abort();
  signal.addEventListener("abort",abort,{once:true});
  const timer=setTimeout(abort,25000);
  const live=()=>{if(controller.signal.aborted)throw Error("Экспорт отменён или превышен лимит времени.");};
  const video=document.createElement("video");video.muted=true;video.playsInline=true;video.preload="auto";
  const canvas=document.createElement("canvas");canvas.width=W;canvas.height=H;
  let encoder:VideoEncoder|undefined,decoder:VideoDecoder|undefined;
  let codecError=false;
  try{
    live();
    const ctx=canvas.getContext("2d");if(!ctx)throw Error("Canvas недоступен.");
    const config:VideoEncoderConfig={codec:"avc1.42001f",width:W,height:H,framerate:FPS,bitrate:250000,latencyMode:"realtime",avc:{format:"avc"}};
    const supported=await abortable(VideoEncoder.isConfigSupported(config),controller.signal);live();
    if(!supported.supported)throw Error("Кодирование H.264 не поддерживается.");
    await waitVideo(video,"loadeddata",controller.signal,()=>{video.src="/synthetic-editor-preview.mp4";video.load();});
    live();
    if(Math.abs(video.duration-3)>0.05||video.videoWidth!==W||video.videoHeight!==H)throw Error("Неожиданный тестовый исходник.");
    const chunks:EncodedVideoChunk[]=[];let description:VideoDecoderConfig|undefined,total=0;
    encoder=new VideoEncoder({output:(chunk,meta)=>{
      total+=chunk.byteLength;
      if(chunks.length>=plan.frames.length||!chunk.byteLength||chunk.byteLength>1024*1024||total>16*1024*1024){codecError=true;return;}
      chunks.push(chunk);if(meta?.decoderConfig)description=meta.decoderConfig;
    },error:()=>{codecError=true;}});
    encoder.configure(config);
    const stamps=plan.frames.map((_,i)=>Math.round(i*1e6/FPS));
    for(const [i,frame] of plan.frames.entries()){
      live();if(codecError)throw Error("Ошибка кодирования.");
      if(Math.abs(video.currentTime-frame.source)>0.000001||video.seeking)
        await waitVideo(video,"seeked",controller.signal,()=>{video.currentTime=frame.source;});
      live();
      if(video.readyState<2||Math.abs(video.currentTime-frame.source)>0.05)throw Error("Кадр исходника недоступен.");
      ctx.drawImage(video,...plan.crop,0,0,W,H);
      if(frame.text){
        ctx.fillStyle="#000000";ctx.fillRect(0,126,W,26);
        ctx.fillStyle="#ffffff";ctx.font="bold 12px sans-serif";ctx.textAlign="center";ctx.textBaseline="middle";
        ctx.fillText(frame.text,W/2,139,W-6);
      }
      const vf=new VideoFrame(canvas,{timestamp:stamps[i],duration:Math.round((i+1)*1e6/FPS)-stamps[i]});
      try{encoder.encode(vf,{keyFrame:i===0||frame.window!==plan.frames[i-1].window});}finally{vf.close();}
      if(encoder.encodeQueueSize>8)await abortable(encoder.flush(),controller.signal);
      if((i+1)%10===0||i+1===plan.frames.length)onProgress(i+1);
    }
    await abortable(encoder.flush(),controller.signal);live();
    if(codecError||!description||chunks.length!==stamps.length||chunks.some((c,i)=>c.timestamp!==stamps[i]))
      throw Error("Неподдерживаемый порядок H.264.");
    const dc=description;
    const decSupport=await abortable(VideoDecoder.isConfigSupported(dc),controller.signal);live();
    if(!decSupport.supported||!dc.description)throw Error("Проверка H.264 недоступна.");
    const seen=new Set<number>();
    decoder=new VideoDecoder({output:frame=>{
      try{
        if(!stamps.includes(frame.timestamp)||seen.has(frame.timestamp)||frame.displayWidth!==W||frame.displayHeight!==H)codecError=true;
        seen.add(frame.timestamp);
      }finally{frame.close();}
    },error:()=>{codecError=true;}});
    decoder.configure(dc);
    for(const c of chunks)decoder.decode(c);
    await abortable(decoder.flush(),controller.signal);live();
    if(codecError||seen.size!==stamps.length)throw Error("Проверка выходных кадров не пройдена.");
    const raw=dc.description;
    const avcc=ArrayBuffer.isView(raw)?new Uint8Array(raw.buffer,raw.byteOffset,raw.byteLength):new Uint8Array(raw);
    const data=chunks.map(c=>{const data=new Uint8Array(c.byteLength);c.copyTo(data);return {data,key:c.type==="key"};});
    return new Blob([muxFixtureMp4(data,avcc)],{type:"video/mp4"});
  }finally{
    clearTimeout(timer);signal.removeEventListener("abort",abort);controller.abort();
    if(encoder&&encoder.state!=="closed")encoder.close();
    if(decoder&&decoder.state!=="closed")decoder.close();
    video.removeAttribute("src");video.load();
  }
}
