import {useQuery,useQueryClient} from "@tanstack/react-query";
import {useEffect,useRef,useState} from "react";
import {api,ApiResponseError,sourceOperations,scopedKey,type SourceScope,type LocalIntakeView} from "../api/client";
import {navigate} from "../lib/route";

export const localIntakeKey=["local-intake"];
export function useLocalIntake(){
  return useQuery({queryKey:localIntakeKey,queryFn:api.localIntake,retry:false,refetchOnMount:"always"});
}
export function LocalIntakeCard({state,scope,compact=false}:{state:LocalIntakeView;scope?:SourceScope;compact?:boolean}){
  const key=["local-analysis",state.source_id,state.source_sha256,scope?"library":"single"];
  const operations=sourceOperations(scope);
  const mounted=useRef(false);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  const qc=useQueryClient();
  const analysis=useQuery({queryKey:key,queryFn:()=>operations.localAnalysis(),
    enabled:state.enabled&&!!state.source_id&&!!state.source_sha256,retry:false,
    refetchOnMount:"always",refetchInterval:q=>["queued","running","cancelling"].includes(q.state.data?.status??"")?750:false});
  const busy=useRef(false);
  const [starting,setStarting]=useState(false),[uncertain,setUncertain]=useState(false);
  const [selection,setSelection]=useState<string|null>(null),[selectionError,setSelectionError]=useState(false);
  const unavailable=analysis.error instanceof ApiResponseError&&analysis.error.status===404;
  const current=!analysis.isError&&analysis.data?.source_id===state.source_id&&
    analysis.data?.source_sha256===state.source_sha256?analysis.data:null;
  async function start(){
    if(!current||current.status!=="ready"||busy.current||uncertain)return;
    busy.current=true;setStarting(true);
    try{
      const result=await operations.startLocalAnalysis({source_id:current.source_id,source_sha256:current.source_sha256});
      if(result.source_id!==current.source_id||result.source_sha256!==current.source_sha256)throw Error("source mismatch");
      qc.setQueryData(key,result);
    }catch{setUncertain(true);}
    finally{busy.current=false;setStarting(false);}
  }
  async function openClip(label:string){
    if(!current?.full_pipeline||current.status!=="success"||!current.artifact_sha256
        ||!current.labels.includes(label)||busy.current||(selectionError&&selection!==label)
        ||(current.accepted_label!==null&&current.accepted_label!==label))return;
    if(current.accepted_label===label){navigate({name:"editor",scope});return;}
    busy.current=true;setSelection(label);setSelectionError(false);setStarting(true);
    try{
      const next=await operations.acceptAutocutProposal({label,proposal_sha256:current.artifact_sha256});
      if(!next.enabled||next.plan?.recorded_source_id!=="full:"+current.source_sha256)throw Error("source mismatch");
      qc.setQueryData(key,{...current,accepted_label:label});
      await qc.invalidateQueries({queryKey:scopedKey(["registered-export"],scope),exact:true});
      if(mounted.current)navigate({name:"editor",scope});
    }catch{setSelectionError(true);}
    finally{busy.current=false;setStarting(false);}
  }
  if(!state.enabled||!state.source_id)return null;
  const panel=current?<section aria-label="Обработка видео">
      <p className="secondary">{current.full_pipeline?"Тестовый режим: полный локальный конвейер с синтетическими данными.":"Тестовый режим: используется подготовленный синтетический текст, без обращения к внешним сервисам."}</p>
      {current.status==="ready"&&<button type="button" className="v2-primary" disabled={starting||uncertain} onClick={()=>void start()}>Сделать короткие ролики</button>}
      {starting&&<p role="status">Запускаем обработку…</p>}
      {current.status==="queued"&&<p role="status">Видео в очереди</p>}
      {["running","cancelling"].includes(current.status)&&<p role="status">Подбираем фрагменты…</p>}
      {current.status==="success"&&<><h4>Предложенные ролики</h4><ul>{current.titles.map((title,i)=>{
        const label=current.labels[i];
        return <li key={label??i}>{title}{current.full_pipeline&&label&&
          <button type="button" className="v2-primary" aria-label={current.accepted_label===label?"Открыть редактор":"Редактировать ролик: "+title}
            disabled={starting||(!current.artifact_sha256)||(current.accepted_label!==null&&current.accepted_label!==label)||(selectionError&&selection!==label)}
            onClick={()=>void openClip(label)}>{current.accepted_label===label?"Открыть редактор":selectionError&&selection===label?"Повторить выбор":"Редактировать ролик"}</button>}</li>;
      })}</ul>{current.full_pipeline?<p className="secondary">В тестовой сборке можно выбрать один ролик и экспортировать сохранённый монтаж.</p>:<p className="secondary">Предложения сохранены. Редактор этого исходника ещё не подключён.</p>}
      {selectionError&&<p role="alert">Выбор не подтверждён. Повторите тот же выбор.</p>}</>}
      {current.status==="empty"&&<p role="status">Подходящих фрагментов не найдено.</p>}
      {["failed","cancelled","reconcile"].includes(current.status)&&<p role="alert">Обработка остановлена. Повторный запуск автоматически не выполняется.</p>}
      {uncertain&&<p role="alert">Запуск не подтверждён. <button type="button" onClick={()=>void analysis.refetch().then(r=>{if(r.isSuccess&&r.data.source_id===state.source_id&&r.data.source_sha256===state.source_sha256)setUncertain(false);})}>Проверить состояние</button></p>}
    </section>:unavailable?<p className="secondary">Автоматический монтаж этого файла ещё не подключён.</p>:analysis.isError||analysis.isSuccess?<p role="alert">Не удалось подтвердить состояние обработки. <button type="button" onClick={()=>void analysis.refetch()}>Проверить состояние</button></p>:<p role="status">Проверяем доступность обработки…</p>;
  if(compact)return <>{panel}</>;
  return <section className="v2-panel" aria-label="Добавленное видео">
    <h3>{state.filename}</h3>
    <p role="status">Видео добавлено на компьютер</p>
    <p className="secondary">{state.width}×{state.height} · {Math.round(state.duration_s??0)} с · {(Number(state.size_bytes)/1048576).toFixed(2)} МиБ</p>
    {state.preview_sha256&&<><video className="wizard-video" aria-label="Совместимый предпросмотр" controls playsInline preload="metadata"
       src={"/api/local-intake/preview?"+new URLSearchParams({sha256:state.preview_sha256})}/>
       <p className="secondary">Первые {Math.round(state.preview_duration_s??0)} с для проверки. Оригинал сохранён без изменений.</p></>}
    {panel}
  </section>;
}
