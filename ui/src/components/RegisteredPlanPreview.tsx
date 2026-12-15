import {useEffect,useLayoutEffect,useRef,useState,type MutableRefObject} from "react";
import {scopedUrl,type ClipPlanView,type SourceScope} from "../api/client";

// Source-window preview only, not a final crop/effects/audio render.
export function RegisteredPlanPreview({plan,revision,clipUid,locked,stopRef,onStart,scope}:{plan:ClipPlanView;revision:number;clipUid:string;locked:boolean;stopRef:MutableRefObject<(()=>void)|null>;onStart:()=>void;scope?:SourceScope}){
  const media=useRef<HTMLVideoElement>(null),windowIndex=useRef(0),running=useRef(false),seeking=useRef(false);
  const [position,setPosition]=useState(0),[playing,setPlaying]=useState(false),[ready,setReady]=useState(false),[error,setError]=useState(false);
  const duration=plan.planned_duration_s;
  const windows=plan.windows;
  const supported=windows.length>0&&Number.isFinite(duration)&&duration>0&&windows.every(w=>
    [w.source_start,w.source_end,w.plan_start,w.plan_end].every(Number.isFinite)&&w.source_end>w.source_start&&w.plan_end>w.plan_start);
  const src=scopedUrl("/api/registered-editor/source?"+new URLSearchParams({revision:String(revision),plan_sha256:plan.revision_sha256,clip_uid:clipUid}),scope);
  function stop(){
    running.current=false;media.current?.pause();setPlaying(false);
  }
  function fail(){stop();setError(true);}
  function resume(){
    const v=media.current;
    if(v&&running.current&&!seeking.current)void v.play().catch(e=>{if(running.current&&!seeking.current&&e?.name!=="AbortError")fail();});
  }
  function seek(t:number){
    const v=media.current;if(!v||!supported)return;
    const at=Math.max(0,Math.min(duration,t));
    const i=at===duration?windows.length-1:windows.findIndex(w=>at>=w.plan_start&&at<w.plan_end);
    if(i<0){fail();return;}
    const w=windows[i],rate=(w.source_end-w.source_start)/(w.plan_end-w.plan_start);
    if(rate<0.25||rate>4||!Number.isFinite(rate)){fail();return;}
    windowIndex.current=i;setPosition(at);
    const target=Math.min(w.source_end,w.source_start+(at-w.plan_start)*rate);
    v.pause();v.playbackRate=rate;
    if(Math.abs(v.currentTime-target)>0.001||v.seeking){seeking.current=true;v.currentTime=target;}
    else{seeking.current=false;resume();}
  }
  function tick(){
    const v=media.current;if(!v||seeking.current||!running.current)return;
    const w=windows[windowIndex.current];if(!w)return;
    if(v.currentTime>=w.source_end-0.015){
      const next=windows[windowIndex.current+1];
      if(next)seek(next.plan_start);
      else{stop();setPosition(duration);}
    }else if(v.currentTime>=w.source_start){
      setPosition(Math.min(w.plan_end,w.plan_start+(v.currentTime-w.source_start)/v.playbackRate));
    }
  }
  // The parent coordinates both players, including a preview awaiting seeked.
  // Clearing running synchronously prevents an old seek from resuming audio.
  useLayoutEffect(()=>{
    const v=media.current;
    stopRef.current=stop;
    return ()=>{running.current=false;v?.pause();if(stopRef.current===stop)stopRef.current=null;};
  },[stopRef]);
  useEffect(()=>{if(locked)stop();},[locked]);
  useEffect(()=>{
    if(!playing)return;
    let frame=0;const loop=()=>{tick();if(running.current)frame=requestAnimationFrame(loop);};
    frame=requestAnimationFrame(loop);return()=>cancelAnimationFrame(frame);
  },[playing,plan]);
  const word=plan.words.find(w=>position>=w.plan_start&&position<w.plan_end);
  return <section className="v2-panel" aria-label="Предпросмотр сохранённого монтажа">
    <h3>Предпросмотр · ревизия {revision}</h3>
    <p className="secondary">Исходные кадры и звук по сохранённым окнам, с текстом плана. Приблизительные склейки; итоговые эффекты и кадрирование — только в MP4.</p>
    {!supported?<p role="alert">План не поддерживает воспроизведение окон.</p>:<>
      <video ref={media} src={src} aria-label="Исходник по плану" playsInline preload="metadata"
        style={{width:"100%",maxHeight:280,background:"#111"}}
        onLoadedMetadata={()=>{const v=media.current;if(!v||windows.some(w=>w.source_end>v.duration+0.05)){fail();return;}setReady(true);seek(0);}}
        onSeeked={()=>{seeking.current=false;resume();}} onPlay={e=>{if(!running.current)e.currentTarget.pause();}} onTimeUpdate={tick} onEnded={stop} onError={fail}/>
      <p aria-label="Текст текущего окна" style={{minHeight:"1.5em"}}>{word?.word??" "}</p>
      <button type="button" disabled={!ready||error||locked} onClick={()=>{
        if(running.current){stop();return;}
        // Only explicit start claims playback. A queued play/seeked event
        // from the previous window must never reclaim it from the MP4.
        onStart();running.current=true;setPlaying(true);seek(position>=duration?0:position);
      }}>{playing?"Пауза":"Воспроизвести план"}</button>
      <input type="range" min={0} max={duration} step={0.01} value={position} aria-label="Позиция плана"
        disabled={!ready||error||locked} onChange={e=>seek(Number(e.target.value))}/>
      <p>{position.toFixed(2)} / {duration.toFixed(2)} с</p>
    </>}
    {error&&<p role="alert">Предпросмотр недоступен. Обновите сохранённый план.</p>}
  </section>;
}
