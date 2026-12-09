import {useEffect,useRef,useState} from "react";
import type {CutDemoView,CutPreview} from "../api/client";
import {outputTextSpans} from "../lib/outputTextSpans";
export type TimelineTrack="video"|"text"|"audio"|"layer"|"transition";
type Props={onTrack:(track:TimelineTrack)=>void;plan:CutPreview;sentences:CutDemoView["sentences"];layers:number[][];position:number;selected:number|null;ready:boolean;onSelect:(index:number)=>void;onSeek:(time:number)=>void};
const pct=(time:number,duration:number)=>Math.max(0,Math.min(100,time/duration*100));
const fmt=(n:number)=>n.toFixed(2)+" с";
export function EditorTimeline({plan,sentences,layers,position,selected,ready,onSelect,onSeek,onTrack}:Props){
  const [zoom,setZoom]=useState(1);
  const scroll=useRef<HTMLDivElement>(null),clock=useRef<HTMLDivElement>(null);
  const duration=plan.duration;
  // Native two-finger gesture, restricted to the timeline. One finger retains
  // normal scrolling; +/- controls and browser zoom elsewhere remain available.
  useEffect(()=>{
    const box=scroll.current;if(!box)return;
    let distance=0,used=false,suppressClick=false;
    const gap=(e:TouchEvent)=>Math.hypot(e.touches[0].clientX-e.touches[1].clientX,e.touches[0].clientY-e.touches[1].clientY);
    const start=(e:TouchEvent)=>{
      if(e.touches.length===1){distance=0;used=false;suppressClick=false;}
      if(e.touches.length===2){distance=gap(e);used=false;suppressClick=true;if(e.cancelable)e.preventDefault();}
    };
    const move=(e:TouchEvent)=>{
      if(e.touches.length!==2||distance<12)return;
      if(e.cancelable)e.preventDefault();
      if(used)return;
      const ratio=gap(e)/distance;
      if(ratio>=1.25||ratio<=0.8){used=true;setZoom(z=>ratio>=1.25?Math.min(4,z*2):Math.max(1,z/2));}
    };
    const end=(e:TouchEvent)=>{if(e.touches.length<2){distance=0;if(suppressClick&&e.cancelable)e.preventDefault();}};
    const pointerDown=(e:PointerEvent)=>{if(e.pointerType!=="touch")suppressClick=false;};
    const click=(e:MouseEvent)=>{if(suppressClick&&e.detail!==0){e.preventDefault();e.stopPropagation();suppressClick=false;}};
    box.addEventListener("touchstart",start,{passive:false});
    box.addEventListener("touchmove",move,{passive:false});
    box.addEventListener("touchend",end,{passive:false});
    box.addEventListener("touchcancel",end,{passive:false});
    box.addEventListener("pointerdown",pointerDown,true);
    box.addEventListener("click",click,true);
    return()=>{box.removeEventListener("touchstart",start);box.removeEventListener("touchmove",move);box.removeEventListener("touchend",end);box.removeEventListener("touchcancel",end);box.removeEventListener("pointerdown",pointerDown,true);box.removeEventListener("click",click,true);};
  },[]);
  const text=outputTextSpans(plan,sentences);
  const videos=plan.windows.map((w,i)=>({start:w.output_start,end:w.output_end,label:"Фрагмент "+(i+1),key:String(i)}));
  const overlays=layers.map((l,i)=>({start:l[4]/1000,end:l[5]/1000,label:l[6]===4?"B-roll":l[6]===3?"Фото":"Графика",key:String(i)}));
  const dip=(plan.dip_ms??0)/1000;
  const transitions=dip?plan.windows.slice(0,-1).map((w,i)=>({start:Math.max(0,w.output_end-dip),end:Math.min(duration,w.output_end+dip),label:"Затемнение",key:String(i)})):[];
  const tracks=[{name:"Видео",kind:"video",spans:videos},{name:"Текст",kind:"text",spans:text},{name:"Звук",kind:"audio",spans:plan.music?.length?[{start:0,end:duration,label:"Фоновый звук",key:"music"}]:[]},{name:"Слои",kind:"layer",spans:overlays},{name:"Стыки",kind:"transition",spans:transitions}] as const;
  useEffect(()=>{
    const box=scroll.current,c=clock.current;if(!box||!c)return;
    const x=position/duration*c.clientWidth;
    if(x<box.scrollLeft||x>box.scrollLeft+box.clientWidth-12)
      box.scrollLeft=Math.max(0,x-box.clientWidth/2);
  },[position,duration,zoom]);
  return <section className="editor-timeline" aria-label="Многодорожечный таймлайн">
    <div className="timeline-heading"><strong>Таймлайн</strong><span className="secondary">{fmt(duration)}</span>
      <div className="timeline-zoom" role="group" aria-label="Масштаб таймлайна">
        <button type="button" aria-label="Уменьшить масштаб таймлайна" disabled={zoom===1} onClick={()=>setZoom(z=>z/2)}>−</button>
        <span aria-live="polite">{zoom}×</span>
        <button type="button" aria-label="Увеличить масштаб таймлайна" disabled={zoom===4} onClick={()=>setZoom(z=>z*2)}>+</button>
      </div>
    </div>
    <div className="timeline-grid">
      <div className="timeline-labels"><div className="timeline-ruler-label" aria-hidden="true">Время</div>{tracks.map(t=><div key={t.kind}><button type="button" aria-label={"Открыть инструменты дорожки: "+t.name} onClick={()=>onTrack(t.kind)}>{t.name}</button></div>)}</div>
      <div className="timeline-scroll" ref={scroll} role="region" aria-label="Дорожки выходного времени" tabIndex={0}>
        <div className="timeline-clock" ref={clock} style={{width:zoom*100+"%"}} data-zoom={zoom}>
          <div className="timeline-ruler" role="slider" aria-label="Шкала выходного времени"
            aria-valuemin={0} aria-valuemax={duration} aria-valuenow={Math.max(0,Math.min(duration,position))}
            aria-valuetext={fmt(position)} aria-disabled={!ready} tabIndex={ready?0:-1}
            onKeyDown={e=>{
              if(!ready)return;
              const next=e.key==="Home"?0:e.key==="End"?duration:
                e.key==="ArrowLeft"?position-.1:e.key==="ArrowRight"?position+.1:undefined;
              if(next!==undefined){e.preventDefault();onSeek(Math.max(0,Math.min(duration,next)));}
            }}
            onClick={e=>{
              if(!ready||duration<=0)return;
              const rect=e.currentTarget.getBoundingClientRect();
              if(rect.width>0)onSeek(Math.max(0,Math.min(duration,(e.clientX-rect.left)/rect.width*duration)));
            }}>
            {Array.from({length:5},(_,i)=><span aria-hidden="true" key={i} style={{left:i*25+"%"}}>{(duration*i/4).toFixed(2)}</span>)}
          </div>
          {tracks.map(t=><div key={t.kind} className={"timeline-track timeline-"+t.kind} data-track={t.kind} aria-label={t.name}>
            {t.spans.map((s,i)=>{
              const style={left:pct(s.start,duration)+"%",width:(pct(s.end,duration)-pct(s.start,duration))+"%"};
              const label=s.label+" · "+fmt(s.start)+" – "+fmt(s.end);
              return t.kind==="video"?<button type="button" key={s.key} title={label} aria-label={"Выбрать фрагмент "+(i+1)+" на таймлайне"} aria-pressed={selected===i}
                disabled={!ready} className="timeline-block" style={style} onClick={()=>{onSelect(i);onSeek(s.start);}}>{s.label}</button>:
                <button type="button" key={s.key} className="timeline-block timeline-detail-block" style={style} title={label} aria-label={"Перейти: "+t.name+" · "+label} disabled={!ready} onClick={()=>{onTrack(t.kind);onSeek(t.kind==="text"?s.start+Math.min(.02,(s.end-s.start)/2):s.start);}}>{s.label}</button>;
            })}
            {!t.spans.length&&<span className="timeline-empty">Нет</span>}
          </div>)}
          <div className="timeline-playhead" aria-hidden="true" style={{left:pct(position,duration)+"%"}}/>
        </div>
      </div>
    </div>
    <p className="secondary timeline-note">Нажмите на шкалу времени для перехода. Все дорожки — выходное время. Субтитры и слои по текущему плану; без вымышленной звуковой волны.</p>
  </section>;
}
