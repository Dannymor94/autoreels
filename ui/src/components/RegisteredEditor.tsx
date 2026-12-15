import {useEffect,useLayoutEffect,useRef,useState} from "react";
import {formatRoute,navigate,registerEditorLeaveGuard,type Route} from "../lib/route";
import {sourceOperations,ApiResponseError,type SourceScope,type DemoCommand,type TimelineCommand,type RegisteredEditorView,type AutocutProposal} from "../api/client";
import {RegisteredExport} from "./RegisteredExport";
import {RegisteredBatch} from "./RegisteredBatch";
import {RegisteredPlanPreview} from "./RegisteredPlanPreview";

export type RegisteredAvailability="loading"|"enabled"|"disabled"|"error";
type Command=DemoCommand|TimelineCommand;
type Draft={uid:string;revision:number;hash:string;index:number;before:string;replacement:string};
type Failure="read"|"conflict"|"unknown";
const sec=(n:number)=>n.toFixed(2)+" с";
const name=(alias:string)=>"Клип "+Number(alias.slice(1));
const label=(s:string)=>s.replace(/^r0*(\d+): /,"Клип $1 · ");
const digest=(s:string)=>/^[a-f0-9]{64}$/.test(s);

// One owner, one request at a time; the export panels have independent status
// queries. A clip switch is a read, not a new project or a new revision.
export function RegisteredEditor({onAvailability,scope}:{onAvailability:(s:RegisteredAvailability)=>void;scope?:SourceScope}){
  const operations=sourceOperations(scope);
  const [state,setState]=useState<RegisteredEditorView|null>(null);
  const [proposal,setProposal]=useState<AutocutProposal|null>(null);
  const [proposalError,setProposalError]=useState(false);
  const current=useRef<RegisteredEditorView|null>(null);
  const stopPreview=useRef<(()=>void)|null>(null);
  const exportMedia=useRef<HTMLVideoElement|null>(null);
  const [draft,setDraft]=useState<Draft|null>(null);
  const [busy,setBusy]=useState(false);
  const [failure,setFailure]=useState<Failure|null>(null);
  const pending=useRef<Command|null>(null),guard=useRef(false),generation=useRef(0);
  const [leaveTarget,setLeaveTarget]=useState<Route|null>(null);
  const [leaveBlocked,setLeaveBlocked]=useState(false);
  const leavePermit=useRef<string|null>(null);
  const dirty=!!draft&&draft.replacement!==draft.before;
  // No browser storage: sensitive draft and exact command stay in memory.
  // Native unload confirmation is a warning, not recovery after forced reload.
  useLayoutEffect(()=>{
    const unregister=registerEditorLeaveGuard(next=>{
      if(pending.current){
        setLeaveTarget(null);setLeaveBlocked(true);return false;
      }
      if(leavePermit.current===formatRoute(next))return true;
      if(dirty){setLeaveTarget(next);return false;}
      return true;
    });
    const onUnload=(event:BeforeUnloadEvent)=>{
      if(dirty||pending.current){event.preventDefault();event.returnValue="";}
    };
    window.addEventListener("beforeunload",onUnload);
    return ()=>{unregister();window.removeEventListener("beforeunload",onUnload);};
  },[dirty]);

  function finishLeave(next:Route){
    leavePermit.current=formatRoute(next);
    setLeaveTarget(null);setLeaveBlocked(false);
    navigate(next);
  }

  async function accept(next:RegisteredEditorView,uid:string|undefined,ticket:number){
    const previous=current.current;
    if(!next.enabled){
      if(previous?.enabled)throw Error("registered project unavailable");
      if(ticket!==generation.current)return false;
      current.current=next;setState(next);onAvailability("disabled");return true;
    }
    const selected=next.clips?.find(c=>c.clip_uid===next.clip_uid);
    const autocut=/^autocut-[a-f0-9]{56}$/.test(next.project_id);
    if((next.project_id!=="registered-editor-v1"&&!autocut)||!next.plan||!selected||
        (scope&&(!autocut||next.plan.recorded_source_id!=="full:"+scope.source_sha256))||
        (autocut&&(next.clips.length!==1||selected.clip_alias!=="r01"))||
        !Number.isInteger(next.revision)||next.revision<0||next.revision>100||!digest(next.plan_sha256)||
        next.clips.length<1||next.clips.length>16||
        new Set(next.clips.map(c=>c.clip_uid)).size!==next.clips.length||
        new Set(next.clips.map(c=>c.clip_alias)).size!==next.clips.length||
        next.clips.some(c=>!digest(c.clip_uid)||!/^r\d{2}$/.test(c.clip_alias))||
        (uid!==undefined?next.clip_uid!==uid:selected.clip_alias!=="r01")||
        next.plan.revision_sha256!==next.plan_sha256||next.plan.words.length!==next.word_indices.length||
        next.can_undo!==!!next.undo_clip_uid||next.can_redo!==!!next.redo_clip_uid||
        [next.undo_clip_uid,next.redo_clip_uid].some(k=>k!==null&&!next.clips.some(c=>c.clip_uid===k)))
      throw Error("registered snapshot identity mismatch");
    if(previous?.enabled&&(next.project_id!==previous.project_id||
        JSON.stringify(next.clips)!==JSON.stringify(previous.clips)||
        next.plan.recorded_source_id!==previous.plan?.recorded_source_id||next.revision<previous.revision||
        (next.revision===previous.revision&&next.plan_sha256!==previous.plan_sha256)))
      throw Error("stale registered snapshot");
    const bytes=await crypto.subtle.digest("SHA-256",new TextEncoder().encode("plan-v1:"+next.plan_sha256+":"+selected.clip_alias));
    const ref=Array.from(new Uint8Array(bytes),b=>b.toString(16).padStart(2,"0")).join("");
    if(ref!==next.plan.clip_ref)throw Error("registered plan clip mismatch");
    if(ticket!==generation.current)return false;
    current.current=next;setState(next);onAvailability("enabled");return true;
  }
  async function load(uid?:string){
    if(guard.current||pending.current)return;
    const ticket=++generation.current;guard.current=true;setBusy(true);setFailure(null);
    if(!current.current?.enabled)onAvailability("loading");
    try{
      const next=await operations.registeredEditor(uid);
      if(!next.enabled&&scope){
        await accept(next,uid,ticket);setProposal(null);
      }else if(!next.enabled){
        try{
          const offered=await operations.autocutProposal();
          if(ticket!==generation.current)return;
          if(offered.accepted){
            await accept(await operations.registeredEditor(uid),uid,ticket);setProposal(null);
          }else{
            setProposal(offered);setProposalError(false);
            onAvailability("enabled");
          }
        }catch(error){
          if(!(error instanceof ApiResponseError)||error.status!==404)throw error;
          await accept(next,uid,ticket);
        }
      }else{
        await accept(next,uid,ticket);setProposal(null);
      }
    }
    catch{if(ticket===generation.current){setFailure("read");if(!current.current?.enabled)onAvailability("error");}}
    finally{if(ticket===generation.current){guard.current=false;setBusy(false);}}
  }
  useEffect(()=>{
    void load();
    return ()=>{++generation.current;guard.current=false;};
  },[]);

  async function send(command:Command,afterSave?:Route){
    if(guard.current||(pending.current&&pending.current!==command))return;
    const retrying=pending.current===command;
    const ticket=++generation.current;guard.current=true;pending.current=command;setBusy(true);setFailure(null);
    try{
      const next=await ("window_index" in command?operations.editTimeline(command):operations.editRegistered(command));
      if(await accept(next,command.clip_uid,ticket)){
        pending.current=null;setDraft(null);setLeaveBlocked(false);setLeaveTarget(null);
        if(afterSave)finishLeave(afterSave);
      }
    }catch(error){
      if(ticket!==generation.current)return;
      // An uncertain response may have committed; retry exactly the same ID and
      // payload. A rejected request is never silently rebased.
      if(!retrying&&error instanceof ApiResponseError&&[401,403,409,422].includes(error.status)){
        pending.current=null;setFailure("conflict");
      }else setFailure("unknown");
    }finally{if(ticket===generation.current){guard.current=false;setBusy(false);}}
  }
  async function approveProposal(){
    if(!proposal||guard.current)return;
    const ticket=++generation.current;guard.current=true;setBusy(true);setProposalError(false);
    try{
      const next=await operations.acceptAutocutProposal({label:proposal.label,proposal_sha256:proposal.proposal_sha256});
      if(next.plan?.recorded_source_id!=="full:"+proposal.source_sha256||
          (next.revision===0&&next.plan_sha256!==proposal.plan_sha256))throw Error("proposal identity mismatch");
      if(await accept(next,undefined,ticket))setProposal(null);
    }catch{if(ticket===generation.current)setProposalError(true);}
    finally{if(ticket===generation.current){guard.current=false;setBusy(false);}}
  }
  if(proposal&&!state?.enabled)return <section className="v2-panel" aria-label="Предложенный ролик">
    <h2>Предложенный ролик</h2>
    <p className="secondary">Учебное видео. Откройте предложенный ролик, чтобы изменить монтаж и сохранить MP4.</p>
    <h3>{proposal.title}</h3>
    <p>Длительность: {sec(proposal.duration_s)}</p>
    <details><summary>Подробнее о предложении</summary><p>{proposal.label} · оценка {proposal.score}</p></details>
    <button className="v2-primary" type="button" disabled={busy} onClick={()=>void approveProposal()}>Редактировать ролик</button>
    {(proposalError||failure)&&<p role="alert">Не удалось подтвердить открытие ролика. Повторите тот же выбор. <button disabled={busy} onClick={()=>void load()}>Обновить</button></p>}
  </section>;
  if(!state?.enabled||!state.plan){
    return failure?<section className="v2-panel" role="alert">Рабочий тестовый план недоступен. <button disabled={busy} onClick={()=>void load()}>Повторить</button></section>:null;
  }
  const plan=state.plan;
  const valid=plan.revision_sha256===state.plan_sha256&&plan.words.length===state.word_indices.length;
  const draftValid=!!draft&&draft.uid===state.clip_uid&&draft.revision===state.revision&&draft.hash===state.plan_sha256&&state.words.some(w=>w.index===draft.index&&w.word===draft.before);
  const locked=busy||!!failure||!!pending.current||!valid;
  const editLocked=locked||state.revision>=100;
  const navigationLocked=locked||dirty;
  function switchClip(uid:string){
    if(navigationLocked||guard.current||uid===state!.clip_uid)return;
    setDraft(null);void load(uid);
  }
  function refresh(){
    if(busy||pending.current||(dirty&&!failure))return;
    // Keep an unsaved draft across a conflict refresh; require explicit discard
    // or a new selection instead of applying it to changed anchors.
    if(!dirty)setDraft(null);
    void load(state!.clip_uid);
  }
  function apply(afterSave?:Route){
    if(!state||!draft||!draftValid||!dirty||editLocked||guard.current||!draft.replacement||/\s/.test(draft.replacement))return;
    void send({action:"edit",op_id:crypto.randomUUID(),base_revision:state.revision,base_plan_sha256:state.plan_sha256,
      clip_uid:state.clip_uid,word_index:draft.index,expected_text:draft.before,replacement:draft.replacement},afterSave);
  }
  function timeline(action:TimelineCommand["action"],index:number|null=null){
    if(!state||editLocked||dirty||guard.current)return;
    const uid=action==="undo"?state.undo_clip_uid:action==="redo"?state.redo_clip_uid:state.clip_uid;
    if(!uid)return;
    setDraft(null);
    void send({action,op_id:crypto.randomUUID(),base_revision:state.revision,base_plan_sha256:state.plan_sha256,
      clip_uid:uid,window_index:index});
  }
  return <section className="v2-panel synthetic-editor registered-editor" aria-label="Зарегистрированный редактор">
    <h2>Монтажный план</h2>
    <p className="secondary">{state.project_id.startsWith("autocut-")?"Тестовый ролик · готов к монтажу":"Учебное видео. История правок сохраняется для всех роликов."}</p>
    {leaveBlocked&&<div className="v2-panel" role="alert">
      Переход заблокирован: результат сохранения ещё не подтверждён. Дождитесь ответа или повторите ту же операцию. Не закрывайте и не обновляйте вкладку.
      <button type="button" onClick={()=>setLeaveBlocked(false)}>Остаться в редакторе</button>
    </div>}
    {leaveTarget&&!pending.current&&<section className="v2-panel" aria-label="Несохранённая правка">
      <h3>Сохранить правку перед выходом?</h3>
      <p>Переход в другой раздел без сохранения удалит черновик.</p>
      <button type="button" className="v2-primary" disabled={editLocked||!draftValid||!dirty||!draft?.replacement||/\s/.test(draft.replacement)} onClick={()=>apply(leaveTarget)}>Сохранить и выйти</button>
      <button type="button" disabled={busy||!!pending.current} onClick={()=>{setDraft(null);finishLeave(leaveTarget);}}>Отбросить и выйти</button>
      <button type="button" onClick={()=>setLeaveTarget(null)}>Остаться</button>
    </section>}
    <div role="group" aria-label="Выбор клипа" style={{display:"flex",gap:8,overflowX:"auto",padding:"2px 2px 6px",maxWidth:"100%"}}>
      {state.clips.map(c=><button type="button" key={c.clip_uid} aria-pressed={c.clip_uid===state.clip_uid}
        disabled={navigationLocked} onClick={()=>switchClip(c.clip_uid)}
        style={{minHeight:44,flex:"0 0 auto",fontWeight:c.clip_uid===state.clip_uid?700:400,
          outline:c.clip_uid===state.clip_uid?"2px solid currentColor":undefined}}>{name(c.clip_alias)}</button>)}
    </div>
    <p>Ревизия: {state.revision} · {sec(plan.planned_duration_s)} · {busy?"Обновление…":failure?"Требуется проверка":dirty?"Не сохранено":"Сохранено"}</p>
    {state.project_id.startsWith("autocut-")&&valid?
      <RegisteredPlanPreview scope={scope} key={state.revision+":"+state.plan_sha256+":"+state.clip_uid}
        plan={plan} revision={state.revision} clipUid={state.clip_uid} locked={navigationLocked}
        stopRef={stopPreview} onStart={()=>exportMedia.current?.pause()}/>:
      <p className="secondary">Предпросмотр текущего плана пока недоступен.</p>}
    {!valid&&<p role="alert">Несогласованная ревизия. Обновите план.</p>}
    <div className="synthetic-word-list">
      <button style={{minHeight:44}} disabled={editLocked||dirty||!state.can_undo} onClick={()=>timeline("undo")}>Отменить правку</button>
      <button style={{minHeight:44}} disabled={editLocked||dirty||!state.can_redo} onClick={()=>timeline("redo")}>Повторить правку</button>
      <button style={{minHeight:44}} disabled={busy||!!pending.current||(dirty&&!failure)} onClick={refresh}>Обновить план</button>
    </div>
    {state.undo_label&&<p className="secondary">Отмена: {label(state.undo_label)}</p>}
    {state.redo_label&&<p className="secondary">Повтор: {label(state.redo_label)}</p>}
    {dirty&&<p role="status">Сохраните или отбросьте правку перед переключением, отменой или экспортом.</p>}
    {valid&&plan.windows.map(w=><div className="plan-window" key={w.index}>
      <strong>{w.kind==="hook"?"Хук":"Фрагмент "+(w.index+1)}</strong>
      <small>Исходник {sec(w.source_start)} – {sec(w.source_end)} · план {sec(w.plan_start)} – {sec(w.plan_end)}</small>
      {state.removable_windows.includes(w.index)&&<button disabled={editLocked||dirty} onClick={()=>timeline("remove-window",w.index)}>Удалить фрагмент {w.index+1}</button>}
      <div className="synthetic-word-list">{plan.words.map((cue,i)=>{
        if(cue.window_index!==w.index)return null;
        const index=state.word_indices[i],anchor=state.words.find(x=>x.index===index);
        return <button type="button" key={cue.occurrence_id} aria-pressed={draftValid&&draft?.index===index}
          disabled={editLocked||dirty||!anchor||anchor.word!==cue.word} onClick={()=>setDraft({uid:state.clip_uid,revision:state.revision,hash:state.plan_sha256,index,before:cue.word,replacement:cue.word})}>{cue.word}</button>;
      })}</div>
    </div>)}
    {draft&&<form className="synthetic-word-form" onSubmit={e=>{e.preventDefault();apply();}}>
      {!draftValid&&<p role="alert">Исходная ревизия изменилась. Скопируйте нужный текст, отбросьте старую правку и выберите слово заново.</p>}
      <label>Исправить написание<input value={draft.replacement} maxLength={128} disabled={busy||!!pending.current}
        onChange={e=>{leavePermit.current=null;setDraft({...draft,replacement:e.target.value});}}/></label>
      <button disabled={editLocked||!draftValid||!dirty||!draft.replacement||/\s/.test(draft.replacement)}>Сохранить слово</button>
      <button type="button" disabled={busy||!!pending.current} onClick={()=>{setDraft(null);setLeaveTarget(null);}}>Отбросить правку</button>
    </form>}
    {failure&&<div role="alert">{failure==="unknown"?"Ответ не подтверждён. Повторите сохранение той же операции.":failure==="conflict"?"Правка отклонена. Обновите план; черновик сохранён.":"Не удалось получить план. Обновите его."}
      {failure==="unknown"&&<button disabled={busy} onClick={()=>{if(pending.current)void send(pending.current);}}>Повторить сохранение</button>}
    </div>}
    {state.revision>=100&&<p>Лимит тестовых ревизий достигнут.</p>}
    <details><summary>История правок ({state.operations.length})</summary>
      {state.operations.map((entry,i)=><p key={state.revision-i}>#{state.revision-i} · {label(entry)}</p>)}
    </details>
    <RegisteredExport scope={scope} editor={state} locked={navigationLocked}
      mediaRef={exportMedia} onPlaybackOrRenderStart={()=>stopPreview.current?.()}/>
    {!scope&&<RegisteredBatch editor={state} locked={navigationLocked}/> }
  </section>;
}
