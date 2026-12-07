import {useEffect,useRef,useState} from "react";
import {useQuery,useQueryClient} from "@tanstack/react-query";
import {api,type RegisteredEditorView,type ExportCommand,type ExportView} from "../api/client";
const labels:Record<ExportView["status"],string>={disabled:"Выключено",idle:"Готов",preparation_unconfirmed:"Подготовка не подтверждена",queued:"В очереди",running:"Рендер",cancelling:"Отмена",reconcile:"Требуется сверка",success:"Готово",empty:"Нет результата",failed:"Ошибка",cancelled:"Отменено"};
const active=(s:ExportView)=>["queued","running","cancelling"].includes(s.status);
export function RegisteredBatch({editor,locked}:{editor:RegisteredEditorView;locked:boolean}){
  const key=["registered-batch",editor.project_id];
  const qc=useQueryClient();
  const identity=editor.revision+":"+editor.plan_sha256;
  const lastIdentity=useRef(identity);
  const [selection,setSelection]=useState<{identity:string;uids:string[]}>({identity:"",uids:[]});
  const picked=selection.identity===identity?selection.uids:[];
  const [busy,setBusy]=useState(false),[error,setError]=useState(false);
  const [reviewUid,setReviewUid]=useState<string|null>(null);
  const guard=useRef(false);
  const q=useQuery({queryKey:key,queryFn:api.registeredBatch,retry:false,
    refetchInterval:query=>query.state.data?.some(active)?500:false});
  useEffect(()=>{
    if(lastIdentity.current!==identity){lastIdentity.current=identity;void qc.invalidateQueries({queryKey:["registered-batch",editor.project_id]});}
  },[identity,editor.project_id,qc]);
  const rows=q.data??[];
  if(!rows.length)return q.isError?<p role="alert">Пакетный экспорт недоступен. <button onClick={()=>void q.refetch()}>Обновить</button></p>:null;
  const idle=rows.every(r=>r.status==="idle"&&r.editor_revision===editor.revision&&r.plan_sha256===editor.plan_sha256);
  const chosen=rows.filter(r=>r.clip_uid&&picked.includes(r.clip_uid));
  async function send(commands:ExportCommand[]){
    if(guard.current)return;
    guard.current=true;setBusy(true);setError(false);
    try{await api.commandRegisteredBatch(commands);}
    catch{setError(true);}
    finally{await qc.invalidateQueries({queryKey:["registered-batch"]});guard.current=false;setBusy(false);}
  }
  function start(){
    if(!idle||locked||busy||error||q.isError||q.isFetching||chosen.length<2)return;
    void send(chosen.map(r=>({action:"start",op_id:crypto.randomUUID(),editor_revision:editor.revision,plan_sha256:editor.plan_sha256,clip_uid:r.clip_uid!,job_revision:null})));
  }
  function cancel(r:ExportView){
    if(busy||!r.op_id||r.editor_revision===null||!r.plan_sha256||!r.clip_uid||r.job_revision===null)return;
    void send([{action:"cancel",op_id:r.op_id,editor_revision:r.editor_revision,plan_sha256:r.plan_sha256,clip_uid:r.clip_uid,job_revision:r.job_revision}]);
  }
  return <section className="v2-panel registered-export" aria-label="Пакетный экспорт">
    <h3>Пакетный экспорт MP4</h3>
    <p>{idle?"Выберите клипы одной ревизии":rows.every(r=>r.status==="idle")?"Обновляется список клипов":"Зафиксированный пакет · "+rows.filter(r=>r.status==="success").length+" из "+rows.length+" готово"}</p>
    <p className="secondary">Один подготовленный тестовый пакет. Выбор клипа для монтажа не меняет выбор экспорта.</p>
    {rows.some(r=>r.status!=="idle"&&r.editor_revision!==null&&(r.editor_revision!==editor.revision||r.plan_sha256!==editor.plan_sha256))&&<p role="status">Пакет относится к предыдущей ревизии.</p>}
    {rows.map((r,i)=>{const label=r.clip_alias?Number(r.clip_alias.slice(1)):i+1;return <div className="plan-window" key={r.clip_uid??i}>
      {idle&&r.clip_uid?<label><input type="checkbox" checked={picked.includes(r.clip_uid)} disabled={locked||busy||error}
        onChange={e=>setSelection({identity,uids:e.target.checked?[...picked,r.clip_uid!]:picked.filter(x=>x!==r.clip_uid)})}/> Клип {label}</label>:<strong>Клип {label}</strong>}
      <p role="status">{labels[r.status]}{r.editor_revision!==null?" · ревизия "+r.editor_revision:""}</p>
      {active(r)&&<button disabled={busy||r.status==="cancelling"} onClick={()=>cancel(r)}>Отменить клип {label}</button>}
      {r.artifact_ready&&r.artifact_sha256&&r.op_id&&<div className="registered-result">
        <button type="button" aria-pressed={reviewUid===r.clip_uid} onClick={()=>setReviewUid(old=>old===r.clip_uid?null:r.clip_uid)}>Смотреть клип {label}</button>
        <a download={"clip-"+label+".mp4"} href={"/api/registered-batch/artifact?artifact="+r.artifact_sha256+"&op_id="+encodeURIComponent(r.op_id)}>Скачать клип {label}</a>
        {reviewUid===r.clip_uid&&<><p className="secondary">Готовый MP4 · ревизия {r.editor_revision}, не живой предпросмотр.</p><video key={r.artifact_sha256} controls playsInline preload="metadata" aria-label={"Готовый MP4 клип "+label} src={"/api/registered-batch/artifact?artifact="+r.artifact_sha256+"&op_id="+encodeURIComponent(r.op_id)}/></>}
      </div>}
    </div>;})}
    {idle&&<button disabled={locked||busy||error||q.isError||q.isFetching||chosen.length<2} onClick={start}>Запустить пакет ({chosen.length})</button>}
    {rows.some(r=>r.status==="reconcile"||r.status==="preparation_unconfirmed")&&<p role="alert">Пакет остановлен до сверки. Автоматический повтор запрещён.</p>}
    {(error||q.isError)&&<p role="alert">Ответ не подтверждён. Обновите состояние.</p>}
    <button disabled={busy} onClick={()=>void q.refetch().then(r=>{if(r.isSuccess)setError(false);})}>Обновить пакет</button>
  </section>;
}
