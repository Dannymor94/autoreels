import {useEffect,useRef,useState} from "react";
import {useQuery} from "@tanstack/react-query";
import {api,type ClipPlanView,type RenderMode} from "../api/client";
import {formatDuration,type ClipGroup} from "../lib/clips";

const kinds={desktop:"Mac / ПК",remote:"Доверенный сервер",mobile:"Телефон"} as const;
const digest=(s:string)=>/^[a-f0-9]{64}$/.test(s);
const MAX=16;
type Draft={clip:string;plan:ClipPlanView};
export function BatchExportDraft({stem,groups}:{stem:string;groups:ClipGroup[]}){
  const [open,setOpen]=useState(false),[selected,setSelected]=useState<string[]>([]);
  const [kind,setKind]=useState<RenderMode["kind"]|"">(""),[target,setTarget]=useState("");
  const [checked,setChecked]=useState<Draft[]|null>(null),[busy,setBusy]=useState(false),[failed,setFailed]=useState(false);
  const epoch=useRef(0);
  const groupKey=JSON.stringify(groups.map(g=>g.clip));
  useEffect(()=>{epoch.current++;setSelected([]);setChecked(null);setBusy(false);setFailed(false);return()=>{epoch.current++;};},[stem,groupKey]);
  const inventory=useQuery({queryKey:["render-targets"],queryFn:api.renderTargets,enabled:open,retry:false});
  const valid=!inventory.isError&&!inventory.isFetching&&inventory.data?.schema_version===1;
  const nodes=valid?(inventory.data?.targets??[]).filter(t=>t.kind===kind&&t.authorized&&t.availability==="ready"&&t.capabilities.includes("render")&&
      !!t.adapter_version.trim()&&inventory.data!.targets.filter(x=>x.target_id===t.target_id).length===1):[];
  const actualTarget=nodes.find(t=>t.target_id===target);
  const ordered=groups.filter(g=>selected.includes(g.clip)).map(g=>g.clip);
  const canCheck=ordered.length>=2&&ordered.length<=MAX&&!busy;
  function reset(){epoch.current++;setChecked(null);setBusy(false);setFailed(false);}
  function choose(ids:string[]){reset();setSelected(ids);}
  async function check(){
    if(!canCheck)return;
    const token=++epoch.current;
    setBusy(true);setFailed(false);setChecked(null);
    try{
      const plans=await Promise.all(ordered.map(async clip=>({clip,plan:await api.clipPlan(stem,clip)})));
      const head=plans[0].plan;
      if(!digest(head.revision_sha256)||!/^full:[a-f0-9]{64}$/.test(head.recorded_source_id)||
         plans.some(({plan:p})=>p.revision_sha256!==head.revision_sha256||p.recorded_source_id!==head.recorded_source_id||
           !digest(p.clip_ref)||!Number.isFinite(p.planned_duration_s)||p.planned_duration_s<=0)||
         new Set(plans.map(p=>p.plan.clip_ref)).size!==plans.length)throw Error("unbound selection");
      if(epoch.current===token)setChecked(plans);
    }catch{if(epoch.current===token)setFailed(true);}
    finally{if(epoch.current===token)setBusy(false);}
  }
  return <section className="v2-panel batch-draft" aria-label="Пакетный экспорт">
    <button className="v2-button" aria-expanded={open} onClick={()=>{reset();setOpen(!open);}}>{open?"Закрыть выбор клипов":"Пакетный экспорт"}</button>
    {open&&<>
      <p className="secondary">Выберите 2–16 клипов из одного базового плана. Это проверка черновика, не постановка в очередь и не экспорт готовых файлов.</p>
      <div className="batch-draft-actions"><button type="button" disabled={busy||groups.length>MAX} onClick={()=>choose(groups.map(g=>g.clip))}>Выбрать все</button><button type="button" disabled={busy||!selected.length} onClick={()=>choose([])}>Снять выбор</button><strong>Выбрано: {ordered.length}</strong></div>
      <div className="batch-draft-list">{groups.map(g=><label key={g.clip}><input type="checkbox" checked={selected.includes(g.clip)} disabled={busy||(!selected.includes(g.clip)&&selected.length>=MAX)}
        onChange={e=>choose(e.target.checked?[...selected,g.clip]:selected.filter(id=>id!==g.clip))}/><span>{g.clip} · {g.info.title??"Клип"} <small>{formatDuration(g.info.duration_s)}</small></span></label>)}</div>
      <label>Место исполнения<select value={kind} onChange={e=>{reset();setKind(e.target.value as typeof kind);setTarget("");}}>
        <option value="">Не выбрано</option>{Object.entries(kinds).map(([v,n])=><option key={v} value={v}>{n}</option>)}
      </select></label>
      {inventory.isFetching&&<p role="status">Проверяем исполнителей…</p>}
      {inventory.isError&&<p role="alert">Исполнители недоступны. <button onClick={()=>void inventory.refetch()}>Повторить</button></p>}
      {valid&&kind&&(!nodes.length?<p role="status">Нет подтверждённых исполнителей этого типа.</p>:
        <label>Конкретный исполнитель<select value={actualTarget?.target_id??""} onChange={e=>{reset();setTarget(e.target.value);}}><option value="">Не выбран</option>
          {nodes.map(t=><option key={t.target_id} value={t.target_id}>{t.target_id} · {t.platform}</option>)}</select></label>)}
      <button className="v2-button" disabled={!canCheck} onClick={()=>void check()}>{busy?"Проверка…":"Проверить планы клипов"}</button>
      {failed&&<p role="alert">Не удалось подтвердить единую ревизию и исходник всех клипов.</p>}
      {checked&&<div role="status">Проверены планы: {checked.length} · базовая ревизия <code>{checked[0].plan.revision_sha256.slice(0,12)}</code> · {checked.reduce((s,p)=>s+p.plan.planned_duration_s,0).toFixed(2)} с.<p>Это не подтверждение наличия исходника на исполнителе и не разрешение на рендер.</p></div>}
      <button type="button" className="v2-primary" disabled>Запустить пакетный экспорт</button>
      <p className="secondary">Запуск пакета пока не подключён. Черновик не сохраняется после выхода.</p>
    </>}
  </section>;
}
