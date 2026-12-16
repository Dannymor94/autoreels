import {useRef,useState,type RefObject} from "react";
import {useQuery,useQueryClient} from "@tanstack/react-query";
import {sourceOperations,scopedKey,scopedUrl,type SourceScope,type RegisteredEditorView,type ExportCommand,type ExportView} from "../api/client";
const labels:Record<ExportView["status"],string>={disabled:"Выключено",idle:"Готов к запуску",preparation_unconfirmed:"Подготовка не подтверждена",queued:"В очереди",running:"Рендер",cancelling:"Отмена",reconcile:"Требуется сверка",success:"Готово",empty:"Нет результата",failed:"Ошибка",cancelled:"Отменено"};
const active=(s?:ExportView["status"])=>s==="queued"||s==="running"||s==="cancelling";

export function RegisteredExport({editor,locked,mediaRef,onPlaybackOrRenderStart,scope}:{editor:RegisteredEditorView;locked:boolean;mediaRef:RefObject<HTMLVideoElement>;onPlaybackOrRenderStart:()=>void;scope?:SourceScope}){
  const key=scopedKey(["registered-export"],scope),operations=sourceOperations(scope);
  const [starting,setStarting]=useState(false),[busy,setBusy]=useState(false),[error,setError]=useState(false);
  const startGuard=useRef(false),actionGuard=useRef(false);
  const qc=useQueryClient();
  const q=useQuery({queryKey:key,queryFn:()=>operations.registeredExport(),retry:false,
    refetchInterval:query=>starting||active(query.state.data?.status)?500:false});
  const state=q.data;
  if(scope&&state?.clip_uid&&state.clip_uid!==editor.clip_uid)return <p role="alert">Экспорт относится к другому клипу. Обновите проект.</p>;
  if(!state?.enabled)return q.isError?<p role="alert">Экспорт недоступен. <button onClick={()=>void q.refetch()}>Обновить</button></p>:null;
  async function send(command:ExportCommand){
    const isStart=command.action==="start",guard=isStart?startGuard:actionGuard;
    if(guard.current)return;
    guard.current=true;
    if(isStart)onPlaybackOrRenderStart();
    (isStart?setStarting:setBusy)(true);setError(false);
    try{await operations.commandRegisteredExport(command);}
    catch{setError(true);}
    finally{await qc.invalidateQueries({queryKey:key,exact:true});guard.current=false;(isStart?setStarting:setBusy)(false);}
  }
  function change(action:"cancel"|"reconcile"){
    if(!state||busy||state.op_id===null||state.editor_revision===null||state.plan_sha256===null||state.clip_uid===null||state.job_revision===null)return;
    void send({action,op_id:state.op_id,editor_revision:state.editor_revision,plan_sha256:state.plan_sha256,clip_uid:state.clip_uid,job_revision:state.job_revision});
  }
  return <section className="v2-panel registered-export" aria-label="Тестовый экспорт">
    <h3>Экспорт MP4</h3>
    <p className="secondary">{editor.project_id.startsWith("autocut-")?"Рендер выбранной сохранённой ревизии Autocut. Один синтетический экспорт, без автоматического повтора.":"Один заранее подготовленный синтетический экспорт. Повторный запуск и передача медиа выключены."}</p>
    <p role="status">{labels[state.status]}{state.editor_revision!==null?" · ревизия "+state.editor_revision:""}</p>
    {state.editor_revision!==null&&(state.editor_revision!==editor.revision||state.plan_sha256!==editor.plan_sha256)&&<p role="status">Результат предыдущей ревизии.</p>}
    {state.status==="idle"&&<button type="button" disabled={locked||starting||error||q.isError||q.isFetching} onClick={()=>void send({
      action:"start",op_id:crypto.randomUUID(),editor_revision:editor.revision,plan_sha256:editor.plan_sha256,clip_uid:editor.clip_uid,job_revision:null
    })}>Запустить рендер ревизии {editor.revision}</button>}
    {active(state.status)&&<button disabled={busy||state.status==="cancelling"} onClick={()=>change("cancel")}>Отменить экспорт</button>}
    {(state.status==="running"||state.status==="cancelling")&&!starting&&<button disabled={busy} onClick={()=>change("reconcile")}>Зафиксировать прерванное исполнение</button>}
    {state.status==="reconcile"&&<p>Результат не подтверждён. Автоматический повтор запрещён.</p>}
    {state.status==="preparation_unconfirmed"&&<p>Слот заблокирован до ручной сверки. Повторный запуск запрещён.</p>}
    {state.artifact_ready&&state.artifact_sha256&&<><video ref={mediaRef} className="synthetic-preview-video" controls playsInline preload="metadata"
      onPlay={e=>{if(!e.currentTarget.paused)onPlaybackOrRenderStart();}}
      src={scopedUrl("/api/registered-export/artifact?artifact="+state.artifact_sha256,scope)} aria-label="Готовый тестовый MP4"/>
      <a href={scopedUrl("/api/registered-export/artifact?artifact="+state.artifact_sha256,scope)} download="registered-export.mp4">Скачать MP4</a></>}
    {state.status==="success"&&!state.artifact_ready&&<p role="alert">Сохранённый артефакт недоступен или изменён.</p>}
    {(error||q.isError)&&<p role="alert">Ответ не подтверждён. Проверьте состояние перед следующим действием.</p>}
    <button disabled={busy||starting} onClick={()=>void q.refetch().then(r=>{if(r.isSuccess)setError(false);})}>Обновить состояние</button>
  </section>;
}
