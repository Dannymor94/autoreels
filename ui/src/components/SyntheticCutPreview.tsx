import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type CutPreview, type CutCommand } from "../api/client";
import type { components } from "../api/types.gen";
import { WholeSourceControls } from "./WholeSourceControls";
import { LocalMediaShelf } from "./LocalMediaShelf";
import { LocalImageOverlay } from "./LocalImageOverlay";
import { SavedCutExport } from "./SavedCutExport";
import { EditorTimeline,type TimelineTrack } from "./EditorTimeline";
import {UiIcon} from "./UiIcon";
import {persist,type EditorTool,type EditingMode} from "../lib/persist";
import {outputTextSpans} from "../lib/outputTextSpans";
import {captionPresentation,captionCss,captionNames,captionLabel,customCaptionDefaults,drawStyledCaption,CAPTION_W,CAPTION_H,type CustomSubtitleStyle} from "../lib/captionStyle";
import {ModuleSettingsPanel} from "./ModuleSettingsPanel";
import type { SelectedMedia } from "../lib/localMedia";
import { navigate as goToRoute } from "../lib/route";
type Selection=components["schemas"]["CutSelectionEvent"];

const queryKey = ["synthetic-cut"];

const seconds = (n:number) => n.toFixed(2)+" с";
const equal = (a:number[],b:number[]) => a.length===b.length && a.every((v,i)=>v===b[i]);
const chronological = (order:number[]) => equal(order,[...order].sort((a,b)=>a-b));
const sameGraphic=(a:CutPreview,b:CutPreview|undefined)=>equal(a.graphic??[],b?.graphic??[]);
const sameDip=(a:CutPreview,b:CutPreview|undefined)=>(a.dip_ms??null)===(b?.dip_ms??null)&&sameGraphic(a,b);
const sameMusic=(a:CutPreview,b:CutPreview|undefined)=>equal(a.music??[],b?.music??[])&&sameDip(a,b);
const sameCrop=(a:CutPreview,b:CutPreview|undefined)=>equal(a.crop??[],b?.crop??[])&&sameMusic(a,b);
const frameNames=["Исходный кадр","Приблизить 1,6×","Сместить влево","Сместить вправо","Сместить вверх","Сместить вниз","Приблизить 2×"];
const frameCodes=[[],[18,30,60,100],[0,30,60,100],[36,30,60,100],[18,0,60,100],[18,60,60,100],[24,40,48,80]];
const rateAt=(plan:CutPreview,i:number)=>(plan.rates?.[i]??100)/100;
const windowIndexAt=(plan:CutPreview,t:number)=>{const i=plan.windows.findIndex(w=>t<w.output_end);return i<0?plan.windows.length-1:i;};

function sourceTime(plan:CutPreview,t:number) {
  const pos=Math.max(0,Math.min(plan.duration,t));
  const i=windowIndexAt(plan,pos),w=plan.windows[i];
  return w.source_start+Math.max(0,Math.min(w.source_end-w.source_start,(pos-w.output_start)*rateAt(plan,i)));
}

function StyledCaptionOverlay({style,text}:{style:NonNullable<CutPreview["subtitle_style"]>;text:string}){
  const ref=useRef<HTMLCanvasElement>(null);
  const [unavailable,setUnavailable]=useState(false);
  const scale=3;
  const name=typeof style==="object"?"custom":style;
  useLayoutEffect(()=>{
    if(unavailable)return;
    const ctx=ref.current?.getContext("2d");
    const p=captionPresentation(style);
    if(!ctx||!p){setUnavailable(true);return;}
    ctx.setTransform(scale,0,0,scale,0,0);
    ctx.clearRect(0,0,CAPTION_W,CAPTION_H);
    drawStyledCaption(ctx,text,p);
  },[style,text,unavailable]);
  if(unavailable)return <div className="synthetic-preview-cue" data-subtitle-style={name} data-caption-fallback="true" style={captionCss(captionPresentation(style))}>{text}</div>;
  return <div className="synthetic-preview-cue caption-canvas-overlay" data-subtitle-style={name}>
    <canvas aria-hidden="true" ref={ref} width={CAPTION_W*scale} height={CAPTION_H*scale}/>
    <span className="caption-a11y">{text}</span>
  </div>;
}

function BrollPreview({time,playing}:{time:number;playing:boolean}) {
  const ref=useRef<HTMLVideoElement>(null);
  const [failed,setFailed]=useState(false);
  function sync(){
    const v=ref.current;
    if(!v||v.readyState<1||failed)return;
    const target=Math.max(0,Math.min(time,v.duration-1/30));
    if(!v.seeking&&Math.abs(v.currentTime-target)>(playing?0.12:0.02))v.currentTime=target;
    if(playing&&v.paused)void v.play().catch(()=>{if(ref.current===v)setFailed(true);});
    if(!playing)v.pause();
  }
  useEffect(sync,[time,playing,failed]);
  return <>{failed?<span className="secondary">Предпросмотр недоступен</span>:
    <video ref={ref} src="/synthetic-broll.mp4" muted playsInline preload="auto" onLoadedMetadata={sync}
      onError={()=>setFailed(true)} style={{width:"100%",height:"100%",objectFit:"contain",display:"block"}}/>}</>;
}

function CustomCaptionControls({initial,disabled,onApply}:{initial:CustomSubtitleStyle;disabled:boolean;onApply:(style:CustomSubtitleStyle)=>void}){
  const [value,setValue]=useState(initial);
  const changed=Object.keys(value).some(k=>value[k as keyof CustomSubtitleStyle]!==initial[k as keyof CustomSubtitleStyle]);
  return <details className="caption-presets"><summary>Свой стиль</summary>
    <label>Размер текста: {value.font_size}<input aria-label="Размер субтитров" type="range" min={72} max={180} step={12} value={value.font_size} disabled={disabled} onChange={e=>setValue({...value,font_size:Number(e.target.value)})}/></label>
    <label>Цвет текста <input aria-label="Цвет субтитров" type="color" value={"#"+value.text_color} disabled={disabled} onChange={e=>setValue({...value,text_color:e.target.value.slice(1).toUpperCase()})}/></label>
    <label>Высота от нижнего края: {Math.round(value.position_v/1920*100)}%<input aria-label="Положение субтитров" type="range" min={96} max={960} step={12} value={value.position_v} disabled={disabled} onChange={e=>setValue({...value,position_v:Number(e.target.value)})}/></label>
    <label><input type="checkbox" checked={value.background} disabled={disabled} onChange={e=>setValue({...value,background:e.target.checked})}/> Чёрный фон</label>
    <div className="editor-spelling-actions"><button type="button" disabled={disabled||!changed} onClick={()=>setValue(initial)}>Сбросить</button><button type="button" disabled={disabled} onClick={()=>onApply(value)}>Сохранить оформление</button></div>
    <p className="secondary">Настройки вступят в силу после сохранения. При смене ревизии черновик сбрасывается.</p>
  </details>;
}

export function SyntheticCutPreview() {
  const qc=useQueryClient();
  const q=useQuery({queryKey,queryFn:()=>api.syntheticCut(),retry:false,
    refetchOnWindowFocus:false,refetchOnReconnect:false});
  const [draft,setDraft]=useState<number[]|null>(null);
  const [spelling,setSpelling]=useState<{number:number;value:string;original:string;revision:number;sha:string}|null>(null);
  const [spellingError,setSpellingError]=useState(false);
  const [styleError,setStyleError]=useState(false);
  useEffect(()=>setStyleError(false),[q.data?.revision,q.data?.plan_sha256]);
  useEffect(()=>{setSpelling(null);setSpellingError(false);},[q.data?.revision,q.data?.plan_sha256]);
  const removed=q.data?.current_removed??[];
  const selected=draft??removed;
  const [busy,setBusy]=useState(false);
  const [graphicDraft,setGraphicDraft]=useState<number[]|null>(null);
  const [graphicError,setGraphicError]=useState(false);
  const [previewBusy,setPreviewBusy]=useState(false);
  const [writeError,setWriteError]=useState(false);
  const pending=useRef<CutCommand|null>(null);
  const guard=useRef(false);
  const [position,setPosition]=useState(0);
  const [tool,setTool]=useState<EditorTool>(()=>persist.editorTool());
  const [focusMode,setFocusMode]=useState(()=>window.matchMedia("(max-width:700px)").matches&&persist.mobileFocus());
  const [sheetOpen,setSheetOpen]=useState(()=>!window.matchMedia("(max-width:700px)").matches||!persist.mobileFocus());
  const [infoOpen,setInfoOpen]=useState(false);
  const [viewportHeight,setViewportHeight]=useState<number|null>(null);
  const focusButton=useRef<HTMLButtonElement>(null);
  const sheetContent=useRef<HTMLDivElement>(null);
  useEffect(()=>{
    if(!focusMode)return;
    const viewport=window.visualViewport;
    const resize=()=>setViewportHeight(Math.max(1,Math.floor(viewport?.height??window.innerHeight)));
    const escape=(e:KeyboardEvent)=>{if(e.key==="Escape"&&!e.defaultPrevented){setFocusMode(false);setSheetOpen(true);if(window.matchMedia("(max-width:700px)").matches)persist.setMobileFocus(false);}};
    resize();viewport?.addEventListener("resize",resize);window.addEventListener("resize",resize);window.addEventListener("keydown",escape);
    return()=>{viewport?.removeEventListener("resize",resize);window.removeEventListener("resize",resize);window.removeEventListener("keydown",escape);};
  },[focusMode]);
  function toggleFocus(){const next=!focusMode;setFocusMode(next);setSheetOpen(!next);if(window.matchMedia("(max-width:700px)").matches)persist.setMobileFocus(next);focusButton.current?.focus();}
  const [mode,setMode]=useState<EditingMode>(()=>persist.editingMode());
  const [textOpen,setTextOpen]=useState(false);
  const [modulesOpen,setModulesOpen]=useState(false);
  const [mediaFilter,setMediaFilter]=useState<"all"|"png"|"mp4"|"wav">("all");
  const [dismissed,setDismissed]=useState<string[]>([]);
  useEffect(()=>setDismissed([]),[q.data?.revision,q.data?.plan_sha256]);
  const [focusedWindow,setFocusedWindow]=useState<number|null>(null);
  function openTool(next:EditorTool){setTextOpen(false);setTool(next);persist.setEditorTool(next);setSheetOpen(true);if(sheetContent.current)sheetContent.current.scrollTop=0;}
  function openTrack(track:TimelineTrack){
    if(track==="text"){setTextOpen(true);setSheetOpen(true);if(sheetContent.current)sheetContent.current.scrollTop=0;return;}
    setTextOpen(false);openTool(({video:"cut",audio:"sound",layer:"visual",transition:"transition"} as const)[track]);
  }
  useEffect(()=>setFocusedWindow(null),[q.data?.revision]);
  const [localImage,setLocalImage]=useState<{asset:SelectedMedia;revision:number;sha:string;start:number;end:number}|null>(null);
  const [ready,setReady]=useState(false);
  const [playing,setPlaying]=useState(false);
  const [error,setError]=useState(false);
  const video=useRef<HTMLVideoElement>(null);
  const audio=useRef<HTMLAudioElement>(null);
  const audioMode=useRef<"idle"|"montage"|"audition">("idle");
  const audioEpoch=useRef(0);
  const [audioError,setAudioError]=useState(false);
  const [auditioning,setAuditioning]=useState(false);
  const activeWindow=useRef(0);
  const plan=q.data?.plans.find(p=>equal(p.removed,removed)&&p.plan_sha256===q.data?.plan_sha256);
  const baseline=q.data?.plans.find(p=>!p.removed.length&&chronological(p.order)&&!p.trim&&!p.rates&&!p.crop&&!p.music&&!p.dip_ms&&!p.graphic);
  const untrimmed=q.data?.plans.find(p=>!p.trim&&!p.rates&&plan&&sameCrop(p,plan)&&equal(p.removed,plan.removed)&&equal(p.order,plan.order));
  const normalSpeed=q.data?.plans.find(p=>!p.rates&&plan&&sameCrop(p,plan)&&equal(p.removed,plan.removed)&&equal(p.order,plan.order)&&equal(p.trim??[],plan.trim??[]));
  const kept=(q.data?.sentences??[]).map(s=>s.number).filter(n=>!selected.includes(n));
  const currentOrder=plan?.order??[];
  const wantedOrder=chronological(currentOrder)?kept:
    [...currentOrder.filter(n=>kept.includes(n)),...kept.filter(n=>!currentOrder.includes(n))];
  const candidate=q.data?.plans.find(p=>!p.trim&&!p.rates&&sameCrop(p,plan)&&equal(p.removed,selected)&&equal(p.order,wantedOrder));
  const writeLocked=busy||previewBusy||writeError||q.isError||q.isFetching||(q.data?.revision??0)>=100;
  const locked=writeLocked||!!spelling;
  const usable=!!plan && !!baseline && ready && !error && !q.isError && !busy;

  // The background track lives in output time, not source time. It is
  // intentionally approximate: the demo has no speech to duck against.
  function stopMusic(){
    audioEpoch.current++;
    audioMode.current="idle";
    audio.current?.pause();
    setAuditioning(false);
  }
  function syncMusic(p:CutPreview,pos:number,force=false){
    const a=audio.current;
    if(!a||!p.music||audioMode.current!=="montage")return;
    const fade=p.music[2]?Math.max(0,Math.min(1,pos/0.5,(p.duration-pos)/0.5)):1;
    a.volume=p.music[1]/100*fade;
    const length=a.duration;
    if(Number.isFinite(length)&&length>0&&!a.seeking){
      const target=((pos%length)+length)%length;
      const diff=Math.abs(a.currentTime-target);
      if(force||Math.min(diff,Math.abs(length-diff))>0.15)a.currentTime=target;
    }
  }
  function startMusic(p:CutPreview,pos:number,mode:"montage"|"audition"){
    const a=audio.current;
    if(!a||!p.music)return;
    const epoch=++audioEpoch.current;
    audioMode.current=mode;
    setAudioError(false);
    setAuditioning(mode==="audition");
    a.pause();a.playbackRate=1;a.loop=mode==="montage";
    a.volume=p.music[1]/100;
    if(mode==="montage")syncMusic(p,pos,true);
    else a.currentTime=0;
    // Invoke from the play click itself, not a delayed effect: mobile
    // browsers may require a user activation for audible playback.
    void a.play().catch(()=>{
      if(audioEpoch.current===epoch&&audio.current===a){
        audioMode.current="idle";setAuditioning(false);setAudioError(true);
      }
    });
  }
  function move(t:number) {
    if(!plan||!video.current||!usable)return;
    const pos=Math.max(0,Math.min(plan.duration,t));
    activeWindow.current=windowIndexAt(plan,pos);
    video.current.playbackRate=rateAt(plan,activeWindow.current);
    video.current.currentTime=sourceTime(plan,pos);
    setPosition(pos);
  }
  async function send(command:CutCommand) {
    if(guard.current)return;
    guard.current=true;pending.current=command;setBusy(true);setWriteError(false);
    video.current?.pause();stopMusic();setPlaying(false);
    try {
      const result=await api.saveSyntheticCut(command);
      qc.setQueryData(queryKey,result);
      pending.current=null;setDraft(null);
    } catch {setWriteError(true);}
    finally {guard.current=false;setBusy(false);}
  }
  function changePlan(next:CutPreview,spellingCommit=false) {
    const state=q.data;
    if(!state||(spellingCommit?writeLocked:locked)||pending.current||guard.current||next.plan_sha256===state.plan_sha256)return;
    void send({op_id:crypto.randomUUID(),base_revision:state.revision,
      base_plan_sha256:state.plan_sha256,clip_uid:state.clip_uid,
      candidate_plan_sha256:next.plan_sha256,removed:next.removed,
      ...(chronological(next.order)?{}:{order:next.order}),
      ...(next.trim?{trim:next.trim}:{}),
      ...(next.rates?{rates:next.rates}:{}),
      ...(next.crop?{crop:next.crop}:{}),
      ...(next.music?{music:next.music}:{}),
      ...(next.dip_ms?{dip_ms:next.dip_ms}:{}),
      ...(next.graphic?{graphic:next.graphic}:{}),subtitle_tokens:next.subtitle_tokens,subtitle_style:next.subtitle_style});
  }

  useEffect(()=>{
    const v=video.current;
    stopMusic();setAudioError(false);setGraphicDraft(null);setGraphicError(false);
    if(!plan||!v||!ready||error)return;
    v.pause();setPlaying(false);setPosition(0);activeWindow.current=0;v.playbackRate=rateAt(plan,0);v.currentTime=sourceTime(plan,0);
    const a=audio.current;
    return ()=>{audioEpoch.current++;audioMode.current="idle";a?.pause();};
  },[plan,ready,error]);

  useEffect(()=>{
    if(!playing||!plan||!usable)return;
    let frame=0;
    const update=()=>{
      const v=video.current;
      if(!v||v.paused||v.ended)return;
      if(v.seeking) {frame=requestAnimationFrame(update);return;}
      const t=v.currentTime;
      const w=plan.windows[activeWindow.current];
      if(t>=w.source_end){
        const next=plan.windows[activeWindow.current+1];
        if(next){activeWindow.current++;v.playbackRate=rateAt(plan,activeWindow.current);v.currentTime=next.source_start;setPosition(next.output_start);syncMusic(plan,next.output_start);}
        else{v.pause();stopMusic();setPosition(plan.duration);return;}
      }else{
        const pos=Math.max(w.output_start,Math.min(w.output_end,w.output_start+(t-w.source_start)/rateAt(plan,activeWindow.current)));
        setPosition(pos);syncMusic(plan,pos);
      }
      frame=requestAnimationFrame(update);
    };
    frame=requestAnimationFrame(update);
    return ()=>cancelAnimationFrame(frame);
  },[playing,plan,usable]);

  useEffect(()=>{setLocalImage(null);},[q.data?.revision,plan?.plan_sha256,q.data?.enabled]);
  if(!q.data?.enabled || !plan || !baseline)return null;
  function toggle(n:number) {
    setDraft(prev=>{const current=prev??removed;return current.includes(n)?current.filter(x=>x!==n):[...current,n].sort((a,b)=>a-b);});
  }
  function reordered(from:number,to:number) {
    const order=[...plan!.order];
    const a=order.indexOf(from), b=order.indexOf(to);
    if(a<0||b<0||a===b)return;
    order.splice(a,1);order.splice(b,0,from);
    const next=q.data?.plans.find(p=>!p.trim&&!p.rates&&sameCrop(p,plan)&&equal(p.removed,removed)&&equal(p.order,order));
    if(next)changePlan(next);
  }
  function canMove(from:number,to:number|undefined) {
    if(to===undefined)return false;
    const order=[...plan!.order];
    const a=order.indexOf(from),b=order.indexOf(to);
    order.splice(a,1);order.splice(b,0,from);
    return !!q.data?.plans.some(p=>!p.trim&&!p.rates&&sameCrop(p,plan)&&equal(p.removed,removed)&&equal(p.order,order));
  }
  function edgeOptions(index:number,edge:number) {
    return q.data?.plans.filter(p=>!p.rates&&sameCrop(p,plan)&&p.trim&&p.trim[0]===index&&p.trim[1]===edge&&
      equal(p.removed,removed)&&equal(p.order,plan!.order))??[];
  }
  function changeRate(index:number,pct:number) {
    if(!plan)return;
    const rates=plan.rates?[...plan.rates]:plan.windows.map(()=>100);
    rates[index]=pct;
    const next=q.data?.plans.find(p=>sameCrop(p,plan)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&
      equal(p.trim??[],plan.trim??[])&&equal(p.rates??p.windows.map(()=>100),rates));
    if(next)changePlan(next);
  }
  const frames=q.data.plans.filter(p=>sameMusic(p,plan)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&
    equal(p.trim??[],plan.trim??[])&&equal(p.rates??[],plan.rates??[]));
  const frameIndex=frameCodes.findIndex(c=>equal(c,plan.crop??[]));
  const [cx,cy,cw,ch]=plan.crop??[0,0,96,160];
  // Replay the server-validated immutable history; navigation is itself a CAS.
  const undo:Selection[]=[{revision:0,removed:[],candidate_plan_sha256:q.data.initial_plan_sha256??baseline.plan_sha256}];
  const redo:Selection[]=[];
  for(const h of [...q.data.history].reverse()){
    if(h.navigation==="undo"){if(undo.length>1)redo.push(undo.pop()!);}
    else if(h.navigation==="redo"){if(redo.length)undo.push(redo.pop()!);}
    else{undo.push(h);redo.length=0;}
  }
  function navigate(kind:"undo"|"redo"){
    const state=q.data;
    const target=kind==="undo"?undo[undo.length-2]:redo[redo.length-1];
    if(!state||!target||locked||pending.current||guard.current)return;
    void send({op_id:crypto.randomUUID(),base_revision:state.revision,base_plan_sha256:state.plan_sha256,
      clip_uid:state.clip_uid,candidate_plan_sha256:target.candidate_plan_sha256,
      removed:target.removed,order:target.order,trim:target.trim,rates:target.rates,crop:target.crop,music:target.music,dip_ms:target.dip_ms,graphic:target.graphic,subtitle_tokens:target.subtitle_tokens,subtitle_style:target.subtitle_style,navigation:kind});
  }
  const tracks=q.data.plans.filter(p=>sameDip(p,plan)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&
    equal(p.trim??[],plan.trim??[])&&equal(p.rates??[],plan.rates??[])&&equal(p.crop??[],plan.crop??[]));
  function changeMusic(code:number[]){
    const next=tracks.find(p=>equal(p.music??[],code));
    if(next)changePlan(next);
  }
  const transitions=q.data.plans.filter(p=>sameGraphic(p,plan)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&
    equal(p.trim??[],plan.trim??[])&&equal(p.rates??[],plan.rates??[])&&equal(p.crop??[],plan.crop??[])&&equal(p.music??[],plan.music??[]));
  function changeDip(ms:number){
    const next=transitions.find(p=>(p.dip_ms??0)===ms);
    if(next)changePlan(next);
  }
  const graphics=q.data.plans.filter(p=>(p.dip_ms??0)===(plan.dip_ms??0)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&
    equal(p.trim??[],plan.trim??[])&&equal(p.rates??[],plan.rates??[])&&equal(p.crop??[],plan.crop??[])&&equal(p.music??[],plan.music??[]));
  const graphic=plan.graphic;
  const customGraphic=graphicDraft??graphic;
  const splitLayers=(code:number[]|null|undefined)=>{
    if(!code)return [];
    if(code[0]===1000||code[0]===1001||code[0]===1002){
      const size=code[0]===1002?11:code[0]===1001?10:9;
      const body=code.slice(1);
      return Array.from({length:body.length/size},(_,i)=>{
        const layer=body.slice(i*size,i*size+size);
        return layer[7]===100&&layer[8]===100?layer.slice(0,7):layer[10]!==undefined&&layer[10]!==100?layer:layer[9]===1?layer.slice(0,10):layer.slice(0,9);
      });
    }
    return Array.from({length:code.length/7},(_,i)=>code.slice(i*7,i*7+7));
  };
  const joinLayers=(items:number[][])=>items.some(layer=>layer[10]!==undefined&&layer[10]!==100)?
    [1002,...items.flatMap(layer=>layer.length>=9?[...layer.slice(0,9),layer[9]??0,layer[10]??100]:[...layer,100,100,0,100])]:
    items.some(layer=>layer[9]===1)?
    [1001,...items.flatMap(layer=>layer.length>=9?[...layer.slice(0,9),layer[9]??0]:[...layer,100,100,0])]:
    items.some(layer=>layer.length>=9)?
    [1000,...items.flatMap(layer=>layer.length>=9?layer.slice(0,9):[...layer,100,100])]:items.flat();
  function layerProgress(layer:number[]){
    const t=Math.max(0,Math.min(1,(position*1000-layer[4])/(layer[5]-layer[4])));
    return layer[9]===1?t*t*(3-2*t):t;
  }
  function layerPosition(layer:number[],axis:0|1){
    return layer.length>=9?layer[axis]+(layer[7+axis]-layer[axis])*layerProgress(layer):layer[axis];
  }
  function layerSize(layer:number[],axis:2|3){
    return layer[axis]*(1+((layer[10]??100)-100)/100*layerProgress(layer));
  }
  const layers=splitLayers(graphic);
  const draftLayers=splitLayers(customGraphic);
  function editLayers(next:number[][]){
    setGraphicDraft(joinLayers(next));setGraphicError(false);
  }
  async function applyGraphic(code=customGraphic){
    const state=q.data;
    if(!state||!code||locked||guard.current)return;
    guard.current=true;setPreviewBusy(true);setGraphicError(false);
    let next:CutPreview|undefined;
    try{next=await api.previewGraphic(state,code);}
    catch{setGraphicError(true);}
    finally{guard.current=false;setPreviewBusy(false);}
    if(next)changePlan(next);
  }
  const graphicNames=(code:number[]|null|undefined)=>!code?"Без графики":(code[0]===1000||code[0]===1001||code[0]===1002)?("Слои с движением: "+splitLayers(code).length):code.length>7?("Графические слои: "+code.length/7):
    (code[6]===4?"Тестовый B-roll":code[6]===3?"Тестовое изображение":code[6]===1?"Белый":"Синий")+" · "+code[0]+"%, "+code[1]+"% · "+code[2]+"×"+code[3]+"% · "+seconds(code[4]/1000)+" – "+seconds(code[5]/1000);
  const dip=plan.dip_ms??0;
  const opacity=dip?Math.max(0,...plan.windows.slice(0,-1).map(w=>1-Math.abs(position-w.output_end)/(dip/1000))):0;
  const music=plan.music;
  const soundtrack=q.data.soundtracks.find(asset=>asset.number===music?.[0]);
  const at=sourceTime(plan,position);
  const cue=q.data.sentences.find(s=>!removed.includes(s.number)&&s.start<=at&&at<s.end);
  const duration=q.data.source_duration;
  const localDraft=localImage&&localImage.sha===plan.plan_sha256&&localImage.revision===q.data.revision?localImage:null;
  const textSpans=outputTextSpans(plan,q.data.sentences);
  const textLocked=locked||!!plan.rates||!!plan.trim||!!graphicDraft||!!localDraft;
  const validSpelling=!!spelling&&spelling.value!==spelling.original&&spelling.value.length>0&&spelling.value.length<=80&&!/[\\{}\s\p{C}]/u.test(spelling.value);
  async function saveSpelling(){
    const state=q.data,edit=spelling;
    if(!state||!edit||!validSpelling||writeLocked||guard.current||edit.revision!==state.revision||edit.sha!==state.plan_sha256)return;
    guard.current=true;setPreviewBusy(true);setSpellingError(false);
    let next:CutPreview|undefined;
    try{next=await api.previewSubtitle(state,edit.number,edit.value);}
    catch{setSpellingError(true);}
    finally{guard.current=false;setPreviewBusy(false);}
    if(next){setSpelling(null);changePlan(next,true);}
  }
  async function applyCaptionStyle(style:string|CustomSubtitleStyle){
    const state=q.data;if(!state||!plan||locked||draft||graphicDraft||localDraft||guard.current)return;
    const current=plan.subtitle_style??"default";
    if(typeof style==="object"&&typeof current==="object"&&Object.keys(style).every(k=>style[k as keyof CustomSubtitleStyle]===current[k as keyof CustomSubtitleStyle]))return;
    if(style===current)return;
    guard.current=true;setPreviewBusy(true);setStyleError(false);
    let next:CutPreview|undefined;
    try{next=await api.previewStyle(state,typeof style==='string'?style:JSON.stringify(style));}
    catch{setStyleError(true);}
    finally{guard.current=false;setPreviewBusy(false);}
    if(next)changePlan(next);
  }
  const proposalKey=(o:typeof q.data.insert_options[number])=>o.sentence+":"+o.asset_number+":"+o.start_ms+":"+o.end_ms;
  const proposals=q.data.insert_options.filter(o=>!dismissed.includes(proposalKey(o)));
  return <section className={"pipeline-settings synthetic-cut editor-shell"+(focusMode?" editor-focus":"")} style={focusMode&&viewportHeight?{height:viewportHeight}:undefined} aria-label="Демонстрационная нарезка предложений">
    <div className="editor-command-bar"><div className="editor-command-meta"><h2>Монтаж <span className="editor-demo-label">Демо</span></h2>
    <p className="secondary editor-demo-note">Встроенный исходник без речи.</p>
    <p className="secondary editor-revision">Ревизия нарезки: {q.data.revision}</p></div>
    <button ref={focusButton} type="button" className="editor-focus-toggle editor-icon-button" aria-label={focusMode?"Выйти из полноэкранного режима":"На весь экран"} title={focusMode?"Выйти из полноэкранного режима":"На весь экран"} aria-pressed={focusMode} onClick={toggleFocus}><UiIcon name={focusMode?"minimize":"maximize"}/></button>
    <div className="editor-command-actions synthetic-word-list">
      <button type="button" className="editor-icon-button" aria-label="Отменить монтаж" title="Отменить монтаж" disabled={locked||undo.length<2} onClick={()=>navigate("undo")}><UiIcon name="undo"/></button>
      <button type="button" className="editor-icon-button" aria-label="Повторить монтаж" title="Повторить монтаж" disabled={locked||!redo.length} onClick={()=>navigate("redo")}><UiIcon name="redo"/></button>
    </div>
        <button className="v2-primary editor-export" type="button" aria-label="Перейти к настройкам экспорта" disabled={busy||previewBusy||writeError||q.isError||q.isFetching||!!draft||!!graphicDraft||!!localDraft||!!spelling}
      onClick={()=>goToRoute({name:"export",cut:{revision:q.data!.revision,sha:plan.plan_sha256,uid:q.data!.clip_uid}})}><UiIcon name="upload"/>Экспорт</button>

    </div>
    <p className="editor-save-state secondary" role="status">{writeError?"Сохранение не подтверждено":busy||previewBusy?"Сохранение…":q.isError?"Ревизия недоступна":q.isFetching?"Проверяем ревизию…":draft||graphicDraft||localDraft||spelling?"Есть несохранённый черновик":"Монтаж сохранён"}</p>
    {(draft||graphicDraft||localDraft||spelling)&&<div><button type="button" disabled={writeLocked} onClick={()=>{setDraft(null);setGraphicDraft(null);setGraphicError(false);setLocalImage(null);setSpelling(null);setSpellingError(false);}}>Сбросить несохранённый черновик</button></div>}
    {busy&&<p role="status">Сохранение нарезки…</p>}
    {writeError&&<div role="alert">
      <p>Сохранение не подтверждено или ревизия изменилась.</p>
      <button disabled={busy} onClick={()=>{if(pending.current)void send(pending.current);}}>Повторить нарезку</button>
      <button disabled={busy} onClick={()=>{pending.current=null;setDraft(null);setWriteError(false);void q.refetch();}}>Обновить нарезку</button>
    </div>}
    {q.isError&&<p role="alert">Нарезка недоступна. <button onClick={()=>void q.refetch()}>Обновить нарезку</button></p>}
    {q.data.revision>=100&&<p>Лимит демонстрационных ревизий достигнут.</p>}
    <div className="editor-mode-bar">
      <div role="group" aria-label="Режим монтажа" className="editor-mode-buttons">
        {(["auto","manual"] as const).map(m=><button type="button" key={m} aria-pressed={mode===m} onClick={()=>{setMode(m);persist.setEditingMode(m);}}>{m==="auto"?"Автомонтаж":"Ручной монтаж"}</button>)}
      </div>
      <button type="button" className="editor-text-toggle" aria-pressed={textOpen} aria-controls="editor-text-panel" onClick={()=>{setTextOpen(v=>!v);setSheetOpen(true);if(sheetContent.current)sheetContent.current.scrollTop=0;}}>Работа с текстом</button>
      <button type="button" className="editor-info-toggle editor-icon-button" aria-label="О режимах монтажа" aria-expanded={infoOpen} aria-controls="editor-mode-info" onClick={()=>setInfoOpen(v=>!v)}><UiIcon name="info"/></button>
      <p id="editor-mode-info" className="secondary" hidden={!infoOpen}>{mode==="auto"?"Предложения можно принять вручную. Ничего не применяется само.":"Все ручные инструменты доступны; предложения скрыты."}</p>
    </div>
    <div className="editor-workbench" data-sheet-open={sheetOpen}>
      <div className="editor-stage">
        <div className="editor-preview-stage">
    <div className="synthetic-preview framing-preview">
      <video ref={video} className="cut-preview-video synthetic-preview-video" playsInline muted preload="metadata"
        style={{width:96/cw*100+"%",height:160/ch*100+"%",left:-cx/cw*100+"%",top:-cy/ch*100+"%"}}
        src="/synthetic-editor-preview.mp4" aria-label="Предпросмотр пробной нарезки"
        onLoadedMetadata={()=>{const v=video.current;if(v&&Math.abs(v.duration-duration)<0.05){v.currentTime=sourceTime(plan,0);setReady(true);}else setError(true);}}
        onPlay={()=>setPlaying(true)} onPause={()=>{setPlaying(false);if(audioMode.current==="montage")stopMusic();}}
        onEnded={()=>{
          const v=video.current,next=plan.windows[activeWindow.current+1];
          if(v&&next){activeWindow.current++;v.playbackRate=rateAt(plan,activeWindow.current);v.currentTime=next.source_start;setPosition(next.output_start);
            startMusic(plan,next.output_start,"montage");
            void v.play().catch(()=>{stopMusic();setError(true);setPlaying(false);});}
          else{stopMusic();setPlaying(false);setPosition(plan.duration);}
        }}
        onError={()=>{stopMusic();setError(true);setPlaying(false);}} />
      {dip>0&&<div className="cut-dip-overlay" aria-hidden="true" style={{opacity}}/>}
      {layers.map((graphic,i)=>position>=graphic[4]/1000&&position<graphic[5]/1000&&<div key={i} className="cut-graphic-overlay" aria-hidden="true"
        style={{position:"absolute",left:layerPosition(graphic,0)+"%",top:layerPosition(graphic,1)+"%",width:layerSize(graphic,2)+"%",height:layerSize(graphic,3)+"%",background:graphic[6]>=3?"black":graphic[6]===1?"white":"blue",pointerEvents:"none"}}>
        {graphic[6]===3&&<img src="/synthetic-graphic-image.png" alt="" style={{width:"100%",height:"100%",objectFit:"contain",display:"block"}}/>}
        {graphic[6]===4&&<BrollPreview time={position-graphic[4]/1000} playing={playing&&!busy}/>} 
      </div>)}
      {localDraft&&<LocalImageOverlay key={localDraft.asset.sha256} asset={localDraft.asset} visible={!error&&position>=localDraft.start&&position<localDraft.end}/>}
      {!error&&cue?.text&&(plan.subtitle_style?<StyledCaptionOverlay style={plan.subtitle_style} text={cue.text}/>:
        <div className="synthetic-preview-cue">{cue.text}</div>)}
    </div>
        </div>
        <div className="editor-transport">
    <label>Позиция монтажа
      <input type="range" min={0} max={plan.duration} step={0.01} value={position} disabled={!usable}
        onChange={e=>{video.current?.pause();stopMusic();move(Number(e.target.value));}} />
    </label>
    <p className="secondary">Монтаж: {seconds(position)} / {seconds(plan.duration)}</p>
    <div className="editor-step-controls" role="group" aria-label="Точная позиция монтажа">
      <button type="button" aria-label="На 0,1 секунды назад" disabled={!usable||position<=0} onClick={()=>{video.current?.pause();stopMusic();move(position-0.1);}}>−0,1 с</button>
      <button type="button" aria-label="На 0,1 секунды вперёд" disabled={!usable||position>=plan.duration} onClick={()=>{video.current?.pause();stopMusic();move(position+0.1);}}>+0,1 с</button>
    </div>
    <button className="editor-play" type="button" aria-label={playing?"Пауза":"Смотреть нарезку"} disabled={!usable} onClick={()=>{
      const v=video.current;if(!v)return;
      if(!v.paused){v.pause();stopMusic();return;}
      const start=position>=plan.duration-0.01?0:position;
      if(start===0)move(0);
      startMusic(plan,start,"montage");
      void v.play().catch(()=>{stopMusic();setError(true);setPlaying(false);});
    }}><UiIcon name={playing?"pause":"play"}/><span>{playing?"Пауза":"Смотреть"}</span></button>
    {error&&<p role="alert">Видео недоступно; план нарезки можно посмотреть без воспроизведения.</p>}

        </div>
            <div className="cut-track-label"><strong>Монтаж</strong><span>{seconds(plan.duration)}{plan.rates?" · скорость изменена":" · убрано "+seconds(Math.max(0,baseline.duration-plan.duration))}</span></div>

        <EditorTimeline plan={plan} sentences={q.data.sentences} layers={layers} position={position} selected={focusedWindow} ready={usable}
          onTrack={openTrack} onSelect={index=>{setFocusedWindow(index);openTrack("video");}} onSeek={t=>{video.current?.pause();stopMusic();move(t);}}/>
      </div>
      <div className="editor-inspector">
        <div className="editor-tool-tabs" role="group" aria-label="Инструменты монтажа">
          {([["cut","Монтаж"],["frame","Кадр"],["sound","Звук"],["visual","Слои"],["transition","Переходы"],["history","История"],["export","Тестовый MP4"]] as [EditorTool,string][]).map(([id,label])=><button type="button" key={id} aria-pressed={!textOpen&&tool===id} aria-controls={"editor-panel-"+id}
            aria-label={id==="export"?"MP4-тест":undefined} onClick={()=>openTool(id)}>{label}</button>)}
          <button type="button" className="editor-sheet-toggle" aria-label={sheetOpen?"Свернуть инструменты":"Развернуть инструменты"} aria-expanded={sheetOpen} aria-controls="editor-sheet" onClick={()=>setSheetOpen(v=>!v)}>{sheetOpen?"Свернуть":"Открыть"}</button>
        </div>
        <div ref={sheetContent} id="editor-sheet" className="editor-tool-content" hidden={focusMode&&!sheetOpen}>
          <section id="editor-text-panel" className="editor-text-panel" hidden={!textOpen} aria-label="Текст текущей нарезки">
            <div className="v2-inline"><h3>Текст текущей нарезки</h3><span className="secondary">Ревизия {q.data.revision}</span></div>
            <div className="caption-presets" role="group" aria-label="Стиль субтитров">
              <h4>Оформление</h4>
              <div className="caption-presets-grid">{Object.entries(captionNames).map(([id,name])=><button type="button" key={id} aria-pressed={(plan.subtitle_style??"default")===id} disabled={locked||!!draft||!!graphicDraft||!!localDraft} onClick={()=>void applyCaptionStyle(id)}><span className={"caption-example caption-example-"+id}>Текст</span><span>{name}</span></button>)}</div>
              <CustomCaptionControls key={q.data.revision+":"+q.data.plan_sha256} initial={customCaptionDefaults(plan.subtitle_style)} disabled={locked||!!draft||!!graphicDraft||!!localDraft} onApply={value=>void applyCaptionStyle(value)}/>
              {styleError&&<p role="alert">Стиль не сохранён. Проверьте актуальность монтажа.</p>}
            </div>
            <p className="secondary">Нажмите фразу для перехода. Отметьте удаление и сохраните; стрелки меняют порядок видео сразу.</p>
            {!!draft&&<p className="secondary">Сначала сохраните или сбросьте выбор удаления, чтобы менять порядок.</p>}
            {textSpans.map(s=>{const i=plan.order.indexOf(s.sentence),prev=plan.order[i-1],next=plan.order[i+1];const blocked=textLocked||!!draft||i<0;return <div key={s.key} className="editor-text-row" data-active={position>=s.start&&position<s.end}>
              <button type="button" className="editor-text-seek" aria-label={"Перейти к фразе: "+s.label} aria-current={position>=s.start&&position<s.end?"true":undefined} disabled={!usable}
                onClick={()=>{video.current?.pause();stopMusic();move(s.start+Math.min(.02,(s.end-s.start)/2));}}><small>{seconds(s.start)}</small><strong>{s.label}</strong></button>
              <button type="button" aria-label={(selected.includes(s.sentence)?"Снять удаление: ":"Отметить удаление: ")+s.label} aria-pressed={selected.includes(s.sentence)} disabled={textLocked} onClick={()=>toggle(s.sentence)}>{selected.includes(s.sentence)?"Вернуть":"Убрать"}</button>
              <button type="button" className="editor-spelling-open" aria-label={"Исправить слово: "+s.label} disabled={locked||!!draft||!!graphicDraft||!!localDraft} onClick={()=>{setSpelling({number:s.sentence,value:s.label,original:s.label,revision:q.data!.revision,sha:q.data!.plan_sha256});setSpellingError(false);video.current?.pause();stopMusic();}}>Исправить текст</button>
              {spelling?.number===s.sentence&&<div className="editor-spelling-form">
                <label htmlFor="cut-spelling">Исправление слова</label>
                <input id="cut-spelling" autoFocus maxLength={80} autoComplete="off" disabled={writeLocked} value={spelling.value} onChange={e=>{setSpelling({...spelling,value:e.target.value});setSpellingError(false);}}/>
                <small>Одно слово, без пробелов. Звук и время не меняются.</small>
                {spellingError&&<p role="alert">Исправление не принято. Проверьте слово и актуальность монтажа.</p>}
                <div className="editor-spelling-actions"><button type="button" disabled={writeLocked} onClick={()=>{setSpelling(null);setSpellingError(false);}}>Отмена</button><button type="button" className="v2-primary" disabled={writeLocked||!validSpelling} onClick={()=>void saveSpelling()}>Сохранить слово</button></div>
              </div>}
              <div className="editor-text-order" role="group" aria-label={"Порядок фразы: "+s.label}>
                <button type="button" aria-label={"Переместить фразу выше: "+s.label} disabled={blocked||!canMove(s.sentence,prev)} onClick={()=>reordered(s.sentence,prev)}>↑ Раньше</button>
                <button type="button" aria-label={"Переместить фразу ниже: "+s.label} disabled={blocked||!canMove(s.sentence,next)} onClick={()=>reordered(s.sentence,next)}>↓ Позже</button>
              </div>
            </div>;})}
            {q.data.sentences.filter(s=>removed.includes(s.number)).map(s=><div key={"removed:"+s.number} className="editor-text-row removed-text"><span><small>Вырезано</small><strong>{s.text}</strong></span>
              <button type="button" aria-label={"Вернуть вырезанную фразу: "+s.text} aria-pressed={!selected.includes(s.number)} disabled={textLocked} onClick={()=>toggle(s.number)}>{selected.includes(s.number)?"Вернуть":"Не возвращать"}</button></div>)}
            {draft&&!candidate&&<p role="status">Такое сочетание пока недоступно для тестового плана.</p>}
            <button type="button" className="v2-primary" disabled={textLocked||!candidate||equal(removed,selected)} onClick={()=>candidate&&changePlan(candidate)}>Сохранить правки текста и видео</button>
            <p className="secondary">Исправление слова сохраняется в истории монтажа. В этом демо каждое предложение содержит одно слово.</p>
          </section>
          <section className="editor-tool-panel" id="editor-panel-cut" hidden={textOpen||tool!=="cut"} aria-label="Инструменты: Монтаж">
    <h3>Нарезка и порядок</h3>
    {focusedWindow!==null&&<p className="secondary">Выбран фрагмент {focusedWindow+1}</p>}
    <div className="synthetic-word-list">
      {q.data.sentences.map(s=><button type="button" key={s.number}
        aria-pressed={selected.includes(s.number)} className={removed.includes(s.number)?"cut-removed":""}
        disabled={locked||!!plan.rates||!!plan.trim} onClick={()=>toggle(s.number)}>{s.text}</button>)}
    </div>
    <div className="synthetic-word-list">
      <button disabled={locked||!!plan.rates||!!plan.trim||!selected.length||!candidate||equal(removed,selected)} onClick={()=>candidate&&changePlan(candidate)}>Убрать выбранное</button>
      <button disabled={locked||plan.plan_sha256===baseline.plan_sha256} onClick={()=>changePlan(baseline)}>Восстановить исходное</button>
    </div>
    <h3>Порядок фрагментов</h3>
    <p className="secondary">Перетащи за ручку или используй стрелки. Вырезанные предложения не возвращаются.</p>
    <div aria-label="Порядок фрагментов" role="list">
      {plan.order.map((n,i)=>{
        const previous=plan.order[i-1],next=plan.order[i+1];
        const text=q.data?.sentences.find(s=>s.number===n)?.text??String(n);
        return <div key={n} role="listitem" data-reorder-number={n} className="synthetic-word-list">
          <button type="button" aria-label={"Перетащить "+text} disabled={locked||!!plan.rates||!!plan.trim} style={{touchAction:"none"}}
            onPointerDown={e=>{if(e.isPrimary&&e.button===0)e.currentTarget.setPointerCapture(e.pointerId);}}
            onPointerUp={e=>{
              if(!e.currentTarget.hasPointerCapture(e.pointerId))return;
              e.currentTarget.releasePointerCapture(e.pointerId);
              const target=document.elementFromPoint(e.clientX,e.clientY)?.closest("[data-reorder-number]");
              if(target)reordered(n,Number(target.getAttribute("data-reorder-number")));
            }}>↕</button>
          <span>{i+1}. {text}</span>
          <button type="button" aria-label={"Выше: "+text} disabled={locked||!!plan.rates||!!plan.trim||!canMove(n,previous)} onClick={()=>reordered(n,previous)}>↑</button>
          <button type="button" aria-label={"Ниже: "+text} disabled={locked||!!plan.rates||!!plan.trim||!canMove(n,next)} onClick={()=>reordered(n,next)}>↓</button>
        </div>;
      })}
    </div>
    {!!selected.length&&!candidate&&<p role="status">Выбери один непрерывный диапазон, оставив хотя бы одно предложение.</p>}
    <div className="cut-track-label"><strong>Исходник</strong><span>{seconds(duration)}</span></div>
    <div className="cut-track" role="img" aria-label="Сохранённые участки исходного видео">
      {plan.windows.map((w,i)=><span key={i} style={{left:(w.source_start/duration*100)+"%",width:((w.source_end-w.source_start)/duration*100)+"%"}}/>)}
    </div>
    <h3>Границы фрагментов</h3>
    <p className="secondary">Выбирай безопасные границы по карте речи. Пока можно изменять одну границу за раз; для другой границы, удаления или перестановки сначала сбрось это изменение.</p>
    {plan.windows.map((w,index)=><div key={index} className={"synthetic-word-list trim-row"+(focusedWindow===index?" is-focused":"")}>
      <strong>Фрагмент {index+1}</strong>
      {[1,2].map(edge=>{
        const options=edgeOptions(index,edge);
        const active=plan.trim?.[0]===index&&plan.trim?.[1]===edge;
        const label=(edge===1?"Начало":"Конец")+" фрагмента "+(index+1);
        const original=untrimmed?.windows[index];
        return <label key={edge}>{label}
          <select aria-label={label} value={active?plan.plan_sha256:untrimmed?.plan_sha256??""}
            disabled={locked||!!plan.rates||!untrimmed||!options.length||!!plan.trim&&!active}
            onChange={e=>{const next=[untrimmed,...options].find(p=>p?.plan_sha256===e.target.value);if(next)changePlan(next);}}>
            <option value={untrimmed?.plan_sha256??""}>{seconds((edge===1?original?.source_start:original?.source_end)??(edge===1?w.source_start:w.source_end))} · исходная</option>
            {options.map(p=><option key={p.plan_sha256} value={p.plan_sha256}>{seconds(p.trim![2]/1000)}</option>)}
          </select>
        </label>;
      })}
    </div>)}
    {plan.trim&&<button disabled={locked||!!plan.rates||!untrimmed} onClick={()=>untrimmed&&changePlan(untrimmed)}>Сбросить изменение границы</button>}
    <h3>Скорость фрагментов</h3>
    <p className="secondary">Скорость сохраняется вместе с монтажом. Для изменения границ, удаления или перестановки сначала сбрось скорость. Предпросмотр приблизительный.</p>
    {plan.windows.map((_,index)=><label key={index}>Скорость фрагмента {index+1}
      <select aria-label={"Скорость фрагмента "+(index+1)} value={plan.rates?.[index]??100}
        disabled={locked||!normalSpeed||!q.data?.plans.some(p=>p.rates&&sameCrop(p,plan)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&equal(p.trim??[],plan.trim??[]))}
        onChange={e=>changeRate(index,Number(e.target.value))}>
        {[50,100,200].map(n=>{
          const rates=plan.rates?[...plan.rates]:plan.windows.map(()=>100);rates[index]=n;
          const available=q.data?.plans.some(p=>sameCrop(p,plan)&&equal(p.removed,removed)&&equal(p.order,plan.order)&&
            equal(p.trim??[],plan.trim??[])&&equal(p.rates??p.windows.map(()=>100),rates));
          return <option key={n} value={n} disabled={!available}>{n/100}×</option>;
        })}
      </select>
    </label>)}
    {plan.rates&&<button disabled={locked||!normalSpeed} onClick={()=>normalSpeed&&changePlan(normalSpeed)}>Сбросить скорость</button>}
    {q.data.longform_review&&<details>
      <summary>Длинное видео: пример поиска дублей</summary>
      <p className="secondary">Отдельный синтетический текст без видео. Длительность исходника: {seconds(q.data.longform_review.source_duration_ms/1000)}. Ничего не удаляется автоматически.</p>
      <p>Возможные повторы: {q.data.longform_review.candidates.length}</p>
      {q.data.longform_review.candidates.map(candidate=><div key={candidate.earlier+":"+candidate.later}>
        <strong>{candidate.kind==="exact_text"?"Повтор текста":"Возможный повторный дубль"}</strong>
        {[candidate.earlier,candidate.later].map(n=>{
          const s=q.data?.longform_review?.sentences.find(item=>item.number===n);
          return s?<p key={n}>#{n} · {seconds(s.start_ms/1000)} – {seconds(s.end_ms/1000)} · {s.text}</p>:null;
        })}
        <p className="secondary">Совпавших слов: {candidate.matched_tokens}. Проверь смысл обеих фраз перед удалением.</p>
      </div>)}
      <p className="secondary">Таймкоды транскрипта, не границы вырезания.</p>
      <WholeSourceControls/>
    </details>}
          </section>
          <section className="editor-tool-panel" id="editor-panel-frame" hidden={textOpen||tool!=="frame"} aria-label="Инструменты: Кадр">
    <h3>Кадрирование</h3>
    <div className="frame-presets" role="group" aria-label="Быстрые варианты кадра">{[0,1,6].map(i=><button type="button" key={i} aria-pressed={frameIndex===i} disabled={locked||!frames.some(p=>equal(p.crop??[],frameCodes[i]))} onClick={()=>{const next=frames.find(p=>equal(p.crop??[],frameCodes[i]));if(next&&next.plan_sha256!==plan.plan_sha256)changePlan(next);}}>{i===0?"Исходный":i===1?"1,6×":"2×"}</button>)}</div>
    <label>Масштаб и положение кадра
      <select aria-label="Кадрирование" value={frameIndex} disabled={locked}
        onChange={e=>{const code=frameCodes[Number(e.target.value)];const next=frames.find(p=>equal(p.crop??[],code));if(next)changePlan(next);}}>
        {frameNames.map((name,i)=><option key={i} value={i} disabled={!frames.some(p=>equal(p.crop??[],frameCodes[i]))}>{name}</option>)}
      </select>
    </label>
    <p className="secondary">Настройка кадра сохраняет нарезку, порядок, границы и скорость. Субтитры остаются поверх кадра.</p>
          </section>
          <section className="editor-tool-panel" id="editor-panel-sound" hidden={textOpen||tool!=="sound"} aria-label="Инструменты: Звук">
    <h3>Звуковые дорожки</h3>
    <p className="secondary">Фон — {soundtrack?.label??"выключен"}. Сохранённый локальный MP4 пока без звука.</p>
    <label>Фоновый звук
      <select aria-label="Фоновый звук" value={music?.[0]??0} disabled={locked}
        onChange={e=>{const n=Number(e.target.value);changeMusic(n?[n,...(music?.slice(1)??[20,1,1])]:[]);}}>
        <option value={0}>Без фонового звука</option>
        {q.data.soundtracks.map(asset=><option key={asset.number} value={asset.number}>{asset.label}</option>)}
      </select>
    </label>
    <details>
      <summary>Библиотека звуков ({q.data.soundtracks.length})</summary>
      {q.data.soundtracks.map(asset=><div key={asset.number}>
        <strong>{asset.label}</strong>
        <p className="secondary">Формат: {asset.format.toUpperCase()} · {asset.rights==="synthetic"?"Синтетический ассет":asset.rights}</p>
        <p className="secondary">{asset.rights_note}</p>
        <p className="secondary">SHA-256: <code style={{overflowWrap:"anywhere"}}>{asset.sha256}</code></p>
      </div>)}
      <p className="secondary">Только встроенные тестовые файлы; импорт пользовательских медиа отключён.</p>
    </details>
    {music&&soundtrack&&<>
      <label>Громкость фона
        <select aria-label="Громкость фона" value={music[1]} disabled={locked}
          onChange={e=>changeMusic([music[0],Number(e.target.value),music[2],music[3]])}>
          {[10,20,30].map(n=><option key={n} value={n}>{n}%</option>)}
        </select>
      </label>
      <label><input type="checkbox" checked={!!music[2]} disabled={locked}
        onChange={e=>changeMusic([music[0],music[1],Number(e.target.checked),music[3]])}/> Плавное появление и затухание (0,5 с)</label>
      <label><input type="checkbox" checked={!!music[3]} disabled={locked}
        onChange={e=>changeMusic([music[0],music[1],music[2],Number(e.target.checked)])}/> Приглушать фон под голос</label>
      <audio key={music[0]} ref={audio} preload="metadata" src={"/synthetic-soundtrack-"+music[0]+".wav"}
        aria-label="Тестовая звуковая дорожка" onLoadedMetadata={()=>syncMusic(plan,position,true)}
        onEnded={()=>{if(audioMode.current==="audition")stopMusic();}}
        onError={()=>{stopMusic();setAudioError(true);}}/>
      <button disabled={locked||playing} onClick={()=>{
        if(auditioning)stopMusic();else startMusic(plan,0,"audition");
      }}>{auditioning?"Остановить фон":"Прослушать фон"}</button>
      {audioError&&<p role="status">Фон не воспроизводится в этом браузере. Настройки монтажа сохранены.</p>}
      <p className="secondary">«Смотреть нарезку» воспроизводит видео и фон вместе. Громкость и фейды приблизительные; приглушение под реальную речь и нормализация выполняются при рендере.</p>
    </>}
          </section>
          <section className="editor-tool-panel" id="editor-panel-visual" hidden={textOpen||tool!=="visual"} aria-label="Инструменты: Слои">
    {mode==="auto"&&<section className="editor-proposals" aria-label="Предложения вставок">
    <h3>Предложения вставок</h3>
    <p className="secondary">Фиксированные тестовые предложения, не результат ИИ. Интервал рассчитан по карте речи текущего монтажа.</p>
    {!proposals.length&&<p className="secondary">Нет совместимых предложений.</p>}
    {proposals.map(option=><article className="v2-panel" key={proposalKey(option)}>
      <strong>{option.asset_number===3?"Фото":"B-roll"} · фраза {option.sentence}</strong>
      <p>{q.data!.sentences.find(s=>s.number===option.sentence)?.text} · {seconds(option.start_ms/1000)} – {seconds(option.end_ms/1000)}</p>
      <div className="v2-inline"><button disabled={locked||!!graphicDraft||!!draft||!!localDraft} onClick={()=>void applyGraphic(option.graphic)}>
        Принять вставку · {option.asset_number===3?"PNG":"MP4"}</button>
      <button type="button" disabled={locked||!!graphicDraft||!!draft||!!localDraft} onClick={()=>{setGraphicDraft([...option.graphic]);setGraphicError(false);}}>Настроить вставку</button>
      <button type="button" disabled={locked} onClick={()=>setDismissed(old=>[...old,proposalKey(option)])}>Скрыть предложение</button></div>
    </article>)}
    {!!dismissed.length&&<button type="button" onClick={()=>setDismissed([])}>Показать скрытые предложения</button>}
    <details onToggle={e=>setModulesOpen(e.currentTarget.open)}><summary>Настроить модули автомонтажа</summary>{modulesOpen&&<ModuleSettingsPanel/>}</details>
    </section>}
    <h3>Слои в монтаже ({layers.length}/4)</h3>
    {!layers.length&&<p className="secondary">Добавьте изображение, B-roll или графический слой.</p>}
    {layers.map((layer,index)=><div className="editor-layer-card" key={index}><div><strong>{index+1}. {layer[6]===4?"B-roll":layer[6]===3?"Фото":"Графика"}</strong><p className="secondary">{seconds(layer[4]/1000)} – {seconds(layer[5]/1000)}</p></div><button type="button" disabled={!usable} aria-label={"Посмотреть слой "+(index+1)} onClick={()=>{video.current?.pause();stopMusic();move(layer[4]/1000);}}>Посмотреть</button></div>)}
    <h3>Библиотека медиа</h3>
    <p className="secondary">Встроенные тестовые материалы. Личные файлы не загружаются.</p>
    <div className="media-filter" role="group" aria-label="Тип медиа">{([["all","Все"],["png","Фото"],["mp4","Видео"],["wav","Звук"]] as const).map(([v,label])=><button type="button" key={v} aria-pressed={mediaFilter===v} onClick={()=>setMediaFilter(v)}>{label}</button>)}</div>
    <details><summary>Примерить своё изображение локально</summary>
      <LocalMediaShelf onPreviewImage={asset=>{
        if(locked||!usable||plan.duration<0.1)return;
        video.current?.pause();stopMusic();
        const start=Math.max(0,Math.min(position,plan.duration-0.1));
        move(start);
        setLocalImage({asset,revision:q.data!.revision,sha:plan.plan_sha256,start,end:Math.min(plan.duration,start+1)});
      }} onRemove={sha=>setLocalImage(old=>old?.asset.sha256===sha?null:old)} onClear={()=>setLocalImage(null)}/>
      {localDraft&&<div>
        <p role="status">Локальная примерка: {localDraft.asset.file.name} · {seconds(localDraft.start)} – {seconds(localDraft.end)}</p>
        <p className="secondary">Черновик поверх тестового кадра, не часть манифеста или экспорта. Любая сохранённая правка монтажа сбрасывает примерку.</p>
        <button type="button" onClick={()=>setLocalImage(null)}>Убрать локальную примерку</button>
      </div>}
    </details>
    <div className="media-catalog">
      {q.data.visual_assets.filter(asset=>mediaFilter==="all"||asset.format===mediaFilter).map(asset=>{
        const target=graphics.find(p=>p.graphic?.length===7&&p.graphic[6]===asset.number);
        const already=layers.some(layer=>layer[6]===asset.number);
        const canAdd=layers.length<4&&!already&&plan.duration>=0.1;
        return <article key={asset.number}>
          {asset.format==="png"?<img src="/synthetic-graphic-image.png" alt="Тестовая фотография" width={54} height={96}/>:
            <video src="/synthetic-broll.mp4" muted playsInline preload="metadata" width={54} height={96}/>}
          <strong>{asset.format==="png"?"Тестовая фотография":"Тестовый B-roll"}</strong>
          <p className="secondary">{asset.format.toUpperCase()} · {asset.label}</p>
          <button type="button" disabled={locked||!!graphicDraft||!canAdd}
            onClick={()=>void applyGraphic(joinLayers([...layers,[10,10,25,25,0,
              Math.min(asset.number===4?1000:500,Math.floor(plan.duration*1000)),asset.number]]))}>
            Добавить в монтаж · {asset.format.toUpperCase()}</button>
          {graphic&&<button type="button" disabled={locked||!!graphicDraft||!target||target.plan_sha256===plan.plan_sha256}
            onClick={()=>target&&changePlan(target)}>Заменить текущие слои · {asset.format.toUpperCase()}</button>}
          {already&&<p className="secondary">Этот тип медиа уже в монтаже.</p>}
          {graphicError&&<p role="status">Не удалось применить параметры слоя.</p>}
          <details><summary>Происхождение файла</summary><p className="secondary">{asset.rights_note}</p><p className="secondary" style={{overflowWrap:"anywhere"}}>SHA-256: {asset.sha256}</p></details>
        </article>;
      })}
      {q.data.soundtracks.filter(()=>mediaFilter==="all"||mediaFilter==="wav").map(asset=>{
        const target=tracks.find(p=>p.music?.[0]===asset.number&&p.music[1]===(music?.[1]??20)&&p.music[2]===(music?.[2]??1)&&p.music[3]===(music?.[3]??1));
        return <article key={"sound"+asset.number}>
          <strong>{asset.label}</strong><p className="secondary">WAV · Фоновый звук</p>
          <button type="button" disabled={locked||!target||target.plan_sha256===plan.plan_sha256}
            onClick={()=>target&&changePlan(target)}>Выбрать звук · {asset.label}</button>
        </article>;
      })}
    </div>
    <h3>Графический слой</h3>
    <label>Положение, цвет и интервал
      <select aria-label="Графический слой" value={JSON.stringify(graphic??[])} disabled={locked||graphics.length<2}
        onChange={e=>{const next=graphics.find(p=>JSON.stringify(p.graphic??[])===e.target.value);if(next)changePlan(next);}}>
        {graphics.map(p=><option key={p.plan_sha256} value={JSON.stringify(p.graphic??[])}>{graphicNames(p.graphic)}</option>)}
      </select>
    </label>
    {customGraphic&&<details>
      <summary>Точная настройка слоя</summary>
      {draftLayers.map((layer,index)=><fieldset key={index}>
        <legend>Слой {index+1}</legend>
        {["X, %","Y, %","Ширина, %","Высота, %","Начало, мс","Конец, мс"].map((label,i)=>
          <label key={label}>{label}<input type="number" step={1} min={i===2||i===3?5:0}
            aria-label={draftLayers.length===1?label:"Слой "+(index+1)+" "+label}
            max={i<4?100:Math.floor(plan.duration*1000)}
            value={layer[i]} disabled={locked}
            onChange={e=>editLayers(draftLayers.map((item,j)=>j===index?item.map((n,k)=>k===i?e.currentTarget.valueAsNumber||0:n):item))}/></label>)}
        {layer[6]<=2&&<label>Цвет<select aria-label={"Цвет слоя "+(index+1)} value={layer[6]} disabled={locked}
          onChange={e=>editLayers(draftLayers.map((item,j)=>j===index?item.map((n,k)=>k===6?Number(e.currentTarget.value):n):item))}>
          <option value={1}>Белый</option><option value={2}>Синий</option></select></label>}
        {layer[6]>=3&&<>
          <label><input type="checkbox" checked={layer.length>=9} disabled={locked}
            aria-label={"Движение слоя "+(index+1)}
            onChange={e=>editLayers(draftLayers.map((item,j)=>j!==index?item:e.target.checked?
              [...item.slice(0,7),item[0],item[1]]:item.slice(0,7)))}/> Движение между ключевыми кадрами</label>
          {layer.length>=9&&["Конечный X, %","Конечный Y, %"].map((label,i)=><label key={label}>{label}
            <input type="number" step={1} min={0} max={Math.floor(100-layer[2+i]*(layer[10]??100)/100)} value={layer[7+i]} disabled={locked}
              aria-label={label+" слоя "+(index+1)}
              onChange={e=>editLayers(draftLayers.map((item,j)=>j===index?
                item.map((n,k)=>k===7+i?e.currentTarget.valueAsNumber||0:n):item))}/></label>)}
          {layer.length>=9&&<>
            <label>Плавность движения<select aria-label={"Плавность слоя "+(index+1)} value={layer[9]===1?1:0} disabled={locked}
              onChange={e=>editLayers(draftLayers.map((item,j)=>j===index?
                [...item.slice(0,9),Number(e.target.value),item[10]??100]:item))}>
              <option value={0}>Линейно</option><option value={1}>Плавное начало и конец</option>
            </select></label>
            <label>Масштаб в конце, %<input type="number" step={1} min={50} max={200}
              aria-label={"Конечный масштаб слоя "+(index+1)} value={layer[10]??100} disabled={locked}
              onChange={e=>editLayers(draftLayers.map((item,j)=>j===index?
                [...item.slice(0,9),item[9]??0,e.currentTarget.valueAsNumber||0]:item))}/></label>
            <p className="secondary">Первый кадр — начало слоя, второй — конец. Масштаб меняется пропорционально, внутри кадра.</p>
          </>}
        </>}
        {draftLayers.length>1&&<>
          <button type="button" disabled={locked||index===0} onClick={()=>{const next=[...draftLayers];[next[index-1],next[index]]=[next[index],next[index-1]];editLayers(next);}}>Слой {index+1} ниже</button>
          <button type="button" disabled={locked||index===draftLayers.length-1} onClick={()=>{const next=[...draftLayers];[next[index+1],next[index]]=[next[index],next[index+1]];editLayers(next);}}>Слой {index+1} выше</button>
          <button type="button" disabled={locked} onClick={()=>editLayers(draftLayers.filter((_,j)=>j!==index))}>Удалить слой {index+1}</button>
        </>}
      </fieldset>)}
      <button type="button" disabled={locked||draftLayers.length>=4||plan.duration<0.1}
        onClick={()=>editLayers([...draftLayers,[20,10,20,20,0,Math.min(500,Math.floor(plan.duration*1000)),2]])}>Добавить графический слой</button>
      {graphicDraft&&<button type="button" disabled={locked} onClick={()=>{setGraphicDraft(null);setGraphicError(false);}}>Отменить настройку слоёв</button>}
      <button type="button" disabled={locked||!graphicDraft} onClick={()=>void applyGraphic()}>Применить параметры</button>
      {graphicError&&<p role="alert">Проверь положение, размеры и интервал слоя.</p>}
    </details>}
    <p className="secondary">До четырёх слоёв, снизу вверх. В одном наборе — не более одного фото и одного видео. Кадрирование, музыка и переходы сохраняют слои. Для изменения нарезки или скорости сначала убери слои. Отмена и повтор сохраняют набор.</p>
          </section>
          <section className="editor-tool-panel" id="editor-panel-transition" hidden={textOpen||tool!=="transition"} aria-label="Инструменты: Переходы">
    <h3>Переходы</h3>
    <div className="transition-presets" role="group" aria-label="Быстрые переходы">{[0,100,200,300].map(ms=><button type="button" key={ms} aria-pressed={dip===ms} disabled={locked||transitions.length<2||(ms!==0&&!transitions.some(p=>p.dip_ms===ms))} onClick={()=>{if(dip!==ms)changeDip(ms);}}>{ms===0?"Нет":ms+" мс"}</button>)}</div>
    <label>Переход на стыках
      <select aria-label="Переход на стыках" value={dip} disabled={locked||transitions.length<2}
        onChange={e=>changeDip(Number(e.target.value))}>
        <option value={0}>Без эффекта</option>
        {[100,200,300].map(ms=><option key={ms} value={ms} disabled={!transitions.some(p=>p.dip_ms===ms)}>Затемнение · {ms} мс с каждой стороны</option>)}
      </select>
    </label>
    <p className="secondary">Затемнение не меняет длительность, звук или время субтитров. Для несовместимых коротких фрагментов сначала отключи переход.</p>
          </section>
          <section className="editor-tool-panel" id="editor-panel-history" hidden={textOpen||tool!=="history"} aria-label="Инструменты: История">
    <details><summary>История нарезки ({q.data.history.length})</summary>
      {q.data.history.map(h=><p key={h.revision}>#{h.revision} · {(h.navigation==="undo"?"Отмена · ":h.navigation==="redo"?"Повтор · ":"")+(h.subtitle_tokens?"Исправленный текст · ":"")+(h.subtitle_style?"Стиль: "+captionLabel(h.subtitle_style)+" · ":"")+(h.crop?"Кадрирование · ":"")+(h.music?"Фон "+h.music[0]+" · "+h.music[1]+"% · ":"")+(h.dip_ms?"Переход "+h.dip_ms+" мс · ":"")+(h.graphic?"Графический слой · ":"")+(h.rates?"Скорость: "+h.rates.map(n=>n/100+"×").join(" / "):h.trim?"Граница фрагмента "+(h.trim[0]+1)+" · "+(h.trim[1]===1?"начало":"конец")+" "+seconds(h.trim[2]/1000):h.order?.length?"Порядок: "+h.order.join(" → ")+(h.removed.length?" · убраны "+h.removed.join(", "):""):h.removed.length?"Убраны предложения "+h.removed.join(", "):"Исходное восстановлено")}</p>)}
    </details>
          </section>
          <section className="editor-tool-panel" id="editor-panel-export" hidden={textOpen||tool!=="export"} aria-label="Инструменты: Экспорт">
    <SavedCutExport key={q.data.revision+":"+plan.plan_sha256} view={q.data}
      disabled={busy||previewBusy||writeError||q.isError||q.isFetching||!!draft||!!graphicDraft||!!localDraft||!!spelling}/>
    <p className="secondary">Переход открывает настройки для выбранной сохранённой ревизии. Ничего не запускается автоматически.</p>
          </section>
        </div>
      </div>
    </div>
  </section>;
}
