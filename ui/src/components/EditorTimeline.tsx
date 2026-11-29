import {useEffect,useRef,useState} from "react";
import type {CutDemoView,CutPreview} from "../api/client";
type Span={start:number;end:number;label:string;key:string};
type Props={plan:CutPreview;sentences:CutDemoView["sentences"];layers:number[][];position:number;selected:number|null;ready:boolean;onSelect:(index:number)=>void;onSeek:(time:number)=>void};
const pct=(time:number,duration:number)=>Math.max(0,Math.min(100,time/duration*100));
const fmt=(n:number)=>n.toFixed(2)+" с";
export function EditorTimeline({plan,sentences,layers,position,selected,ready,onSelect,onSeek}:Props){
  const [zoom,setZoom]=useState(1);
  const scroll=useRef<HTMLDivElement>(null),clock=useRef<HTMLDivElement>(null);
  const duration=plan.duration;
  const text:Span[]=plan.windows.flatMap((w,i)=>sentences.flatMap(s=>{
    if(plan.removed.includes(s.number))return [];
    const start=Math.max(s.start,w.source_start),end=Math.min(s.end,w.source_end);
    if(end<=start)return [];
    const ratio=(w.output_end-w.output_start)/(w.source_end-w.source_start);
    return [{start:w.output_start+(start-w.source_start)*ratio,end:w.output_start+(end-w.source_start)*ratio,label:s.text,key:i+":"+s.number}];
  }));
  const videos=plan.windows.map((w,i)=>({start:w.output_start,end:w.output_end,label:"Фрагмент "+(i+1),key:String(i)}));
  const overlays=layers.map((l,i)=>({start:l[4]/1000,end:l[5]/1000,label:l[6]===4?"B-roll":l[6]===3?"Фото":"Графика",key:String(i)}));
  const dip=(plan.dip_ms??0)/1000;
  const transitions=dip?plan.windows.slice(0,-1).map((w,i)=>({start:Math.max(0,w.output_end-dip),end:Math.min(duration,w.output_end+dip),label:"Затемнение",key:String(i)})):[];
  const tracks=[{name:"Видео",kind:"video",spans:videos},{name:"Текст",kind:"text",spans:text},{name:"Звук",kind:"audio",spans:plan.music?.length?[{start:0,end:duration,label:"Фоновый звук",key:"music"}]:[]},{name:"Слои",kind:"layer",spans:overlays},{name:"Стыки",kind:"transition",spans:transitions}];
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
      <div className="timeline-labels" aria-hidden="true"><div className="timeline-ruler-label">Время</div>{tracks.map(t=><div key={t.kind}>{t.name}</div>)}</div>
      <div className="timeline-scroll" ref={scroll} role="region" aria-label="Дорожки выходного времени" tabIndex={0}>
        <div className="timeline-clock" ref={clock} style={{width:zoom*100+"%"}} data-zoom={zoom}>
          <div className="timeline-ruler" aria-hidden="true">{Array.from({length:5},(_,i)=><span key={i} style={{left:i*25+"%"}}>{(duration*i/4).toFixed(2)}</span>)}</div>
          {tracks.map(t=><div key={t.kind} className={"timeline-track timeline-"+t.kind} data-track={t.kind} aria-label={t.name}>
            {t.spans.map((s,i)=>{
              const style={left:pct(s.start,duration)+"%",width:(pct(s.end,duration)-pct(s.start,duration))+"%"};
              const label=s.label+" · "+fmt(s.start)+" – "+fmt(s.end);
              return t.kind==="video"?<button type="button" key={s.key} title={label} aria-label={"Выбрать фрагмент "+(i+1)+" на таймлайне"} aria-pressed={selected===i}
                disabled={!ready} className="timeline-block" style={style} onClick={()=>{onSelect(i);onSeek(s.start);}}>{s.label}</button>:
                <span key={s.key} className="timeline-block" style={style} title={label}>{s.label}</span>;
            })}
            {!t.spans.length&&<span className="timeline-empty">Нет</span>}
          </div>)}
          <div className="timeline-playhead" aria-hidden="true" style={{left:pct(position,duration)+"%"}}/>
        </div>
      </div>
    </div>
    <p className="secondary timeline-note">Все дорожки — выходное время. Субтитры и слои по текущему плану; без вымышленной звуковой волны.</p>
  </section>;
}
