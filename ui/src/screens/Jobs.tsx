import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type JobCommand, type SyntheticJob } from "../api/client";

const statusNames = {queued:"В очереди",running:"Выполняется",success:"Успешно",empty:"Нет подходящих клипов",failed:"Ошибка",cancelled:"Отменено"} as const;
const stages = {queued:"Ожидание",prepare:"Подготовка",plan:"План монтажа",simulate_render:"Имитация рендера",done:"Завершено",cancelled:"Остановлено"} as const;
const targets = {desktop:"Компьютер",remote:"Сервер",mobile:"Телефон"} as const;
const outcomes = {success:"Успех",empty:"Пустой результат",failed:"Ошибка"} as const;
type Pending = {id:string, body:JobCommand};
const MAX_BATCH=8;

export function Jobs() {
  const q = useQuery({queryKey:["synthetic-jobs"],queryFn:api.jobs,retry:false,
    refetchInterval:query=>query.state.data?.enabled ? 1000 : false});
  const [kind,setKind] = useState<SyntheticJob["target_kind"] | "">("");
  const [outcome,setOutcome] = useState<SyntheticJob["outcome"]>("success");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState(false);
  const [batchSize,setBatchSize]=useState(3);
  const [batchProgress,setBatchProgress]=useState<{done:number;total:number}|null>(null);
  const pending = useRef<Pending[]>([]);
  const guard = useRef(false);
  const alive=useRef(true);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  async function send(commands:Pending[],progress:{done:number;total:number}|null=null) {
    if (guard.current||!commands.length) return;
    guard.current=true; setBusy(true); setError(false); pending.current=[...commands];setBatchProgress(progress);
    try {
      while(alive.current&&pending.current.length){
        const command=pending.current[0];
        await api.jobCommand(command.id,command.body);
        pending.current.shift();
        if(progress){progress={done:progress.done+1,total:progress.total};if(alive.current)setBatchProgress(progress);}
      }
    } catch { if(alive.current)setError(true); }
    finally {
      try{if(alive.current)await q.refetch();}finally{guard.current=false;if(alive.current)setBusy(false);}
    }
  }
  function create(count=1) {
    if (!kind || pending.current.length || guard.current||!Number.isInteger(count)||count<1||count>MAX_BATCH) return;
    const commands=Array.from({length:count},():Pending=>({id:crypto.randomUUID(),body:{action:"create",target_kind:kind,outcome}}));
    void send(commands,count>1?{done:0,total:count}:null);
  }
  function cancel(id:string) {
    if (pending.current.length || guard.current) return;
    void send([{id,body:{action:"cancel",target_kind:null,outcome:null}}]);
  }
  const enabled=q.data?.enabled === true && !q.isError;
  const locked=busy || error || !enabled;
  return <main className="workspace jobs-screen">
    <div className="workspace-heading"><div><h1>Задания</h1><p className="secondary">Тестовая очередь — без обработки видео</p></div></div>
    {q.isLoading && <p role="status">Загрузка заданий…</p>}
    {q.isError && <p role="alert">Не удалось загрузить очередь. <button onClick={()=>void q.refetch()}>Повторить</button></p>}
    {q.data && !q.data.enabled && <p>Тестовая очередь отключена. Реальный запуск пока не подключён.</p>}
    {enabled && <><section className="pipeline-settings">
      <h2>Новое тестовое задание</h2>
      <label>Тестовый исполнитель<select value={kind} disabled={locked} onChange={e=>setKind(e.target.value as typeof kind)}>
        <option value="">Выберите устройство</option>
        {Object.entries(targets).map(([v,n])=><option key={v} value={v}>{n} (имитация)</option>)}
      </select></label>
      <label>Тестовый результат<select value={outcome} disabled={locked} onChange={e=>setOutcome(e.target.value as typeof outcome)}>
        {Object.entries(outcomes).map(([v,n])=><option key={v} value={v}>{n}</option>)}
      </select></label>
      <button disabled={locked || !kind} onClick={()=>create()}>Создать тестовое задание</button>
      <label>Размер тестового пакета<select aria-label="Размер тестового пакета" value={batchSize} disabled={locked} onChange={e=>setBatchSize(Number(e.target.value))}>
        {Array.from({length:MAX_BATCH-1},(_,i)=><option key={i+2} value={i+2}>{i+2}</option>)}
      </select></label>
      <button disabled={locked||!kind} onClick={()=>create(batchSize)}>Создать тестовый пакет</button>
      {batchProgress&&<p role="status">Подтверждено заданий: {batchProgress.done} / {batchProgress.total}</p>}
      <p className="secondary">Пакет отправляется последовательно в существующую тестовую очередь. Уже подтверждённые задания остаются при ошибке; при выходе с экрана новые запросы пакета не отправляются. Автоматического повтора или реального рендера нет.</p>
    </section>
    {error && <section role="alert" className="pipeline-settings"><p>Ответ не подтверждён. Повтор использует прежние идентификаторы неподтверждённых заданий.</p>
      <button disabled={busy} onClick={()=>{if(pending.current.length)void send(pending.current,batchProgress);}}>Повторить запрос</button>
      <button disabled={busy} onClick={()=>{pending.current=[];setError(false);setBatchProgress(null);void q.refetch();}}>Обновить очередь без повтора</button>
    </section>}
    {!q.data?.jobs.length && <p>Заданий нет.</p>}
    {q.data?.jobs.map(j=><article key={j.job_id} className="pipeline-settings job-row">
      <h2>{targets[j.target_kind]} · {statusNames[j.status]}</h2>
      <p className="secondary">{stages[j.stage]} · {j.progress}% · тестовая версия {j.revision}</p>
      <progress max={100} value={j.progress} aria-label="Прогресс задания"/>
      <p className="secondary">Имитация · {j.job_id.slice(0,8)}</p>
      {(j.status==="queued"||j.status==="running")&&<button disabled={locked} onClick={()=>cancel(j.job_id)}>Отменить задание</button>}
    </article>)}</>}
  </main>;
}
