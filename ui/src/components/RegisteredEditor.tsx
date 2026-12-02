import {useRef,useState} from "react";
import {useQuery,useQueryClient} from "@tanstack/react-query";
import {api,type DemoCommand,type DemoEdit} from "../api/client";
import {RegisteredExport} from "./RegisteredExport";
import {RegisteredBatch} from "./RegisteredBatch";
const key=["registered-editor"];
const sec=(n:number)=>n.toFixed(2)+" с";

export function RegisteredEditor(){
  const q=useQuery({queryKey:key,queryFn:api.registeredEditor,retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const qc=useQueryClient();
  const [selected,setSelected]=useState<number|null>(null);
  const [selectionRevision,setSelectionRevision]=useState("");
  const [replacement,setReplacement]=useState("");
  const [busy,setBusy]=useState(false),[error,setError]=useState(false);
  const pending=useRef<DemoCommand|null>(null),guard=useRef(false);
  const state=q.data;
  if(!state?.enabled||!state.plan)return null;
  const plan=state.plan;
  const selectionKey=state.revision+":"+state.plan_sha256;
  const word=selectionRevision===selectionKey?state.words.find(w=>w.index===selected):undefined;
  const locked=busy||error||q.isFetching||q.isError||state.revision>=100;
  const valid=plan.revision_sha256===state.plan_sha256&&plan.words.length===state.word_indices.length;
  async function send(command:DemoCommand){
    if(guard.current)return;
    guard.current=true;pending.current=command;setBusy(true);setError(false);
    try{const next=await api.editRegistered(command);qc.setQueryData(key,next);pending.current=null;setSelected(null);setReplacement("");}
    catch{setError(true);}
    finally{guard.current=false;setBusy(false);}
  }
  function apply(action:DemoCommand["action"],index:number,before:string,after:string){
    if(!state||locked||!valid||pending.current||guard.current)return;
    void send({action,op_id:crypto.randomUUID(),base_revision:state.revision,base_plan_sha256:state.plan_sha256,
      clip_uid:state.clip_uid,word_index:index,expected_text:before,replacement:after});
  }
  function history(action:"undo"|"redo",target:DemoEdit|null){
    if(target)apply(action,target.word_index,action==="undo"?target.after:target.before,action==="undo"?target.before:target.after);
  }
  return <section className="v2-panel synthetic-editor registered-editor" aria-label="Зарегистрированный редактор">
    <h2>Монтажный план</h2>
    <p className="secondary">Изолированный синтетический проект. Редактируется текст принятого плана. Экспорт доступен только при настроенном тестовом исполнителе.</p>
    <p>Ревизия: {state.revision} · {sec(plan.planned_duration_s)}</p>
    {!valid&&<p role="alert">Несогласованная ревизия. Обновите план.</p>}
    {valid&&plan.windows.map(w=><div className="plan-window" key={w.index}>
      <strong>{w.kind==="hook"?"Хук":"Фрагмент "+(w.index+1)}</strong>
      <small>Исходник {sec(w.source_start)} – {sec(w.source_end)} · план {sec(w.plan_start)} – {sec(w.plan_end)}</small>
      <div className="synthetic-word-list">{plan.words.map((cue,i)=>{
        if(cue.window_index!==w.index)return null;
        const index=state.word_indices[i],anchor=state.words.find(x=>x.index===index);
        return <button type="button" key={cue.occurrence_id} aria-pressed={selectionRevision===selectionKey&&selected===index}
          disabled={locked||!anchor||anchor.word!==cue.word} onClick={()=>{setSelected(index);setSelectionRevision(selectionKey);setReplacement(cue.word);}}>{cue.word}</button>;
      })}</div>
    </div>)}
    {valid&&word&&<form className="synthetic-word-form" onSubmit={e=>{e.preventDefault();apply("edit",word.index,word.word,replacement);}}>
      <label>Исправить написание<input value={replacement} maxLength={128} disabled={locked} onChange={e=>setReplacement(e.target.value)}/></label>
      <button disabled={locked||!replacement||replacement===word.word||/\s/.test(replacement)}>Сохранить слово</button>
    </form>}
    <div className="synthetic-word-list">
      <button disabled={locked||!valid||!state.undo} onClick={()=>history("undo",state.undo)}>Отменить правку</button>
      <button disabled={locked||!valid||!state.redo} onClick={()=>history("redo",state.redo)}>Повторить правку</button>
      <button disabled={busy} onClick={()=>{pending.current=null;setSelected(null);setReplacement("");setError(false);void q.refetch();}}>Обновить план</button>
    </div>
    {error&&<div role="alert">Ответ не подтверждён или версия изменилась.
      <button disabled={busy} onClick={()=>{if(pending.current)void send(pending.current);}}>Повторить сохранение</button>
    </div>}
    {state.revision>=100&&<p>Лимит тестовых ревизий достигнут.</p>}
    <details><summary>История правок ({state.history.length})</summary>
      {state.history.map(h=><p key={h.revision}>#{h.revision} · {h.before} → {h.after}</p>)}
    </details>
    <RegisteredExport editor={state} locked={locked||!valid||!!word}/>
    <RegisteredBatch editor={state} locked={locked||!valid||!!word}/>
  </section>;
}
