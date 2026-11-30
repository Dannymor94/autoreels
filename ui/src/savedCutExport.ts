/** Browser-only export of the existing isolated, silent three-second demo.
 * No general source paths, upload, server process, or real project rendering. */
import type {CutDemoView} from "./api/client";
import {muxFixtureMp4} from "./fixtureMp4";
import {captionPresentation,type CaptionPresentation} from "./lib/captionStyle";

const FPS=30,W=96,H=160,MAX_FRAMES=180;
type Frame={source:number;text:string;window:number;time:number;dip:number};
type Layer={x:number;y:number;w:number;h:number;start:number;end:number;kind:number;endX:number;endY:number;easing:number;scale:number};
export type CutExportPlan={frames:Frame[];crop:[number,number,number,number];revision:number;sha:string;uid:string;duration:number;layers:Layer[];caption:CaptionPresentation|null};
const finite=(n:number)=>Number.isFinite(n);
const near=(a:number,b:number)=>Math.abs(a-b)<0.00001;
const digest=(s:string)=>/^[a-f0-9]{64}$/.test(s);
function parseLayers(code:number[]|null|undefined,duration:number):Layer[]{
  if(code==null)return [];
  const prefix=code[0],size=prefix===1002?11:prefix===1001?10:prefix===1000?9:7;
  const body=size===7?code:code.slice(1);
  if(!body.length||body.length%size||body.length/size>4||!body.every(Number.isInteger))
    throw Error("Некорректный стек слоёв.");
  const layers:Layer[]=[];
  for(let i=0;i<body.length;i+=size){
    const [x,y,w,h,start,end,kind,ex,ey,ease=0,scale=100]=body.slice(i,i+size);
    const fixed=size===7||(ex===100&&ey===100),endX=fixed?x:ex,endY=fixed?y:ey;
    if(x<0||y<0||w<5||h<5||x+w>100||y+h>100||start<0||end<=start||end>duration*1000+0.001||
       ![1,2,3,4].includes(kind)||![0,1].includes(ease)||scale<50||scale>200||
       (fixed&&(ease!==0||scale!==100))||(!fixed&&kind<3)||
       endX<0||endY<0||endX+w*scale/100>100||endY+h*scale/100>100||
       (kind===4&&end-start>1000))throw Error("Некорректный слой.");
    layers.push({x,y,w,h,start,end,kind,endX,endY,easing:ease,scale});
  }
  if([3,4].some(kind=>layers.filter(l=>l.kind===kind).length>1))throw Error("Повтор медиа в стеке.");
  return layers;
}
export function savedCutPlan(view:CutDemoView):CutExportPlan{
  if(!view.enabled||view.source_duration!==3||!Number.isInteger(view.revision)||view.revision<0||
     !digest(view.plan_sha256)||!digest(view.clip_uid))throw Error("Демонстрационная ревизия недоступна.");
  const matches=view.plans.filter(p=>p.plan_sha256===view.plan_sha256);
  if(matches.length!==1)throw Error("Неоднозначная ревизия.");
  const p=matches[0];
  if(JSON.stringify(p.removed)!==JSON.stringify(view.current_removed))throw Error("Нарезка изменилась.");
  if(p.music?.length)throw Error("Для локального тестового экспорта сначала отключите звук.");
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
  const layers=parseLayers(p.graphic,p.duration),dipMs=p.dip_ms??0;
  if(![0,100,200,300].includes(dipMs)||(dipMs>0&&(p.windows.length<2||p.windows.some(w=>(w.output_end-w.output_start)*1000<=2*dipMs))))
    throw Error("Некорректный переход.");
  const count=Math.round(p.duration*FPS);
  if(count<1||count>MAX_FRAMES)throw Error("Недопустимое число кадров.");
  const frames=Array.from({length:count},(_,i)=>{
    const t=Math.min((i+0.5)/FPS,p.duration-0.000001);
    const window=p.windows.findIndex(w=>t>=w.output_start&&t<w.output_end);
    if(window<0)throw Error("Разрыв монтажного плана.");
    const w=p.windows[window],source=w.source_start+(t-w.output_start)*(p.rates?.[window]??100)/100;
    const cue=view.sentences.find(s=>!p.removed.includes(s.number)&&s.start<=source&&source<s.end);
    const dip=dipMs?Math.max(0,...p.windows.slice(0,-1).map(w=>1-Math.abs(t-w.output_end)/(dipMs/1000))):0;
    return {source,text:cue?.text??"",window,time:t,dip};
  });
  return {frames,crop:[crop[0],crop[1],crop[2],crop[3]],revision:view.revision,sha:view.plan_sha256,uid:view.clip_uid,duration:count/FPS,layers,caption:captionPresentation(p.subtitle_style)};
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
  let still:ImageBitmap|undefined,broll:HTMLVideoElement|undefined;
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
    if(plan.layers.some(l=>l.kind===3)){
      const response=await abortable(fetch("/synthetic-graphic-image.png",{signal:controller.signal,cache:"no-store"}),controller.signal);
      if(!response.ok)throw Error("Тестовое изображение недоступно.");
      const blob=await abortable(response.blob(),controller.signal);
      if(blob.size>65536)throw Error("Неожиданный размер изображения.");
      // Close a late bitmap even if abortable has already rejected.
      const decoded=createImageBitmap(blob).then(bitmap=>{
        if(controller.signal.aborted){bitmap.close();throw Error("Экспорт отменён.");}
        return bitmap;
      });
      still=await abortable(decoded,controller.signal);
      if(still.width!==36||still.height!==64)throw Error("Неожиданное тестовое изображение.");
    }
    if(plan.layers.some(l=>l.kind===4)){
      broll=document.createElement("video");broll.muted=true;broll.playsInline=true;broll.preload="auto";
      const asset=broll;
      await waitVideo(asset,"loadeddata",controller.signal,()=>{asset.src="/synthetic-broll.mp4";asset.load();});
      if(asset.videoWidth!==36||asset.videoHeight!==64||Math.abs(asset.duration-1)>0.05)
        throw Error("Неожиданный тестовый B-roll.");
    }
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
      // Match the existing preview ordering: source dip, ordered layers, cues.
      if(frame.dip>0){
        ctx.fillStyle="black";ctx.globalAlpha=frame.dip;ctx.fillRect(0,0,W,H);ctx.globalAlpha=1;
      }
      for(const l of plan.layers){
        const ms=frame.time*1000;
        if(ms<l.start||ms>=l.end)continue;
        let progress=(ms-l.start)/(l.end-l.start);
        if(l.easing===1)progress=progress*progress*(3-2*progress);
        const ratio=1+(l.scale/100-1)*progress;
        const x=W*(l.x+(l.endX-l.x)*progress)/100,y=H*(l.y+(l.endY-l.y)*progress)/100;
        const w=W*l.w*ratio/100,h=H*l.h*ratio/100;
        ctx.fillStyle=l.kind===1?"white":l.kind===2?"blue":"black";
        ctx.fillRect(x,y,w,h);
        let image:CanvasImageSource|undefined;
        if(l.kind===3){if(!still)throw Error("Изображение недоступно.");image=still;}
        if(l.kind===4){
          if(!broll)throw Error("B-roll недоступен.");
          const asset=broll,target=(ms-l.start)/1000;
          if(Math.abs(asset.currentTime-target)>0.000001||asset.seeking)
            await waitVideo(asset,"seeked",controller.signal,()=>{asset.currentTime=target;});
          live();
          if(asset.readyState<2||Math.abs(asset.currentTime-target)>0.05)throw Error("Кадр B-roll недоступен.");
          image=asset;
        }
        if(image){
          const fit=Math.min(w/36,h/64),iw=36*fit,ih=64*fit;
          ctx.drawImage(image,x+(w-iw)/2,y+(h-ih)/2,iw,ih);
        }
      }
      if(frame.text){
        const p=plan.caption;
        ctx.textAlign="center";ctx.textBaseline="middle";
        if(p){
          ctx.font=(p.bold?"bold ":"")+p.size+"px sans-serif";
          const y=H-p.bottom-p.size/2;
          if(p.box){const width=Math.min(W-2,ctx.measureText(frame.text).width+4);ctx.fillStyle="#000000";ctx.fillRect((W-width)/2,y-p.size/2-2,width,p.size+4);}
          else{ctx.strokeStyle="#000000";ctx.lineWidth=1;ctx.strokeText(frame.text,W/2,y,W-6);}
          ctx.fillStyle=p.color;ctx.fillText(frame.text,W/2,y,W-6);
        }else{
          ctx.fillStyle="#000000";ctx.fillRect(0,126,W,26);
          ctx.fillStyle="#ffffff";ctx.font="bold 12px sans-serif";ctx.fillText(frame.text,W/2,139,W-6);
        }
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
    still?.close();
    if(broll){broll.removeAttribute("src");broll.load();}
    video.removeAttribute("src");video.load();
  }
}
