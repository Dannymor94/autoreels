import {useQuery,useQueryClient} from "@tanstack/react-query";
import {useRef,useState} from "react";
import {api,ApiResponseError,type LocalIntakeView} from "../api/client";

export const localIntakeKey=["local-intake"];
export function useLocalIntake(){
  return useQuery({queryKey:localIntakeKey,queryFn:api.localIntake,retry:false,refetchOnMount:"always"});
}
export function LocalIntakeCard({state}:{state:LocalIntakeView}){
  const key=["local-analysis",state.source_id,state.source_sha256];
  const qc=useQueryClient();
  const analysis=useQuery({queryKey:key,queryFn:api.localAnalysis,
    enabled:state.enabled&&!!state.source_id&&!!state.source_sha256,retry:false,
    refetchOnMount:"always",refetchInterval:q=>["queued","running","cancelling"].includes(q.state.data?.status??"")?750:false});
  const busy=useRef(false);
  const [starting,setStarting]=useState(false),[uncertain,setUncertain]=useState(false);
  const unavailable=analysis.error instanceof ApiResponseError&&analysis.error.status===404;
  const current=!analysis.isError&&analysis.data?.source_id===state.source_id&&
    analysis.data?.source_sha256===state.source_sha256?analysis.data:null;
  async function start(){
    if(!current||current.status!=="ready"||busy.current||uncertain)return;
    busy.current=true;setStarting(true);
    try{
      const result=await api.startLocalAnalysis({source_id:current.source_id,source_sha256:current.source_sha256});
      if(result.source_id!==current.source_id||result.source_sha256!==current.source_sha256)throw Error("source mismatch");
      qc.setQueryData(key,result);
    }catch{setUncertain(true);}
    finally{busy.current=false;setStarting(false);}
  }
  if(!state.enabled||!state.source_id)return null;
  return <section className="v2-panel" aria-label="Добавленное видео">
    <h3>{state.filename}</h3>
    <p role="status">Видео добавлено на компьютер</p>
    <p className="secondary">{state.width}×{state.height} · {Math.round(state.duration_s??0)} с · {(Number(state.size_bytes)/1048576).toFixed(2)} МиБ</p>
    {state.preview_sha256&&<><video className="wizard-video" aria-label="Совместимый предпросмотр" controls playsInline preload="metadata"
       src={"/api/local-intake/preview?"+new URLSearchParams({sha256:state.preview_sha256})}/>
       <p className="secondary">Первые {Math.round(state.preview_duration_s??0)} с для проверки. Оригинал сохранён без изменений.</p></>}
    {current?<section aria-label="Обработка видео">
      <p className="secondary">Тестовый режим: используется подготовленный синтетический текст, без обращения к внешним сервисам.</p>
      {current.status==="ready"&&<button type="button" className="v2-primary" disabled={starting||uncertain} onClick={()=>void start()}>Сделать короткие ролики</button>}
      {starting&&<p role="status">Запускаем обработку…</p>}
      {current.status==="queued"&&<p role="status">Видео в очереди</p>}
      {["running","cancelling"].includes(current.status)&&<p role="status">Подбираем фрагменты…</p>}
      {current.status==="success"&&<><h4>Предложенные ролики</h4><ul>{current.titles.map((title,i)=><li key={i}>{title}</li>)}</ul><p className="secondary">Предложения сохранены. Редактор этого исходника ещё не подключён.</p></>}
      {current.status==="empty"&&<p role="status">Подходящих фрагментов не найдено.</p>}
      {["failed","cancelled","reconcile"].includes(current.status)&&<p role="alert">Обработка остановлена. Повторный запуск автоматически не выполняется.</p>}
      {uncertain&&<p role="alert">Запуск не подтверждён. <button type="button" onClick={()=>void analysis.refetch().then(r=>{if(r.isSuccess&&r.data.source_id===state.source_id&&r.data.source_sha256===state.source_sha256)setUncertain(false);})}>Проверить состояние</button></p>}
    </section>:unavailable?<p className="secondary">Автоматический монтаж этого файла ещё не подключён. В тестовом режиме доступен один добавленный исходник.</p>:analysis.isError||analysis.isSuccess?<p role="alert">Не удалось подтвердить состояние обработки. <button type="button" onClick={()=>void analysis.refetch()}>Проверить состояние</button></p>:<p role="status">Проверяем доступность обработки…</p>}
  </section>;
}
