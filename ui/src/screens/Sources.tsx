import {useState} from "react";
import { useQuery } from "@tanstack/react-query";
import { api,type ProjectItem } from "../api/client";
import { L } from "../labels";
import { SourceRow } from "../components/SourceRow";
import { SizePicker } from "../components/SizePicker";
import { ProjectWizard } from "../components/ProjectWizard";
import { UiIcon } from "../components/UiIcon";
import { SIZES,useSize } from "../lib/size";
import { navigate } from "../lib/route";
import { persist } from "../lib/persist";

export function Sources({onSelect}:{onSelect:(stem:string)=>void}){
  const q=useQuery({queryKey:["projects"],queryFn:api.projects,retry:false});
  const demo=useQuery({queryKey:["synthetic-cut"],queryFn:()=>api.syntheticCut(),retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const [size,setSize]=useSize();
  const [filtersOpen,setFiltersOpen]=useState(false);
  const [compact,setCompact]=useState(()=>persist.compactProjects());
  const [search,setSearch]=useState(""),[status,setStatus]=useState("all"),[sort,setSort]=useState("default"),[creating,setCreating]=useState(false);
  const items=q.data??[];
  const term=search.trim().toLocaleLowerCase("ru");
  let visible=items.filter(s=>(status==="all"||s.status===status)&&(!term||[s.display_name??"",s.stem].some(v=>v.toLocaleLowerCase("ru").includes(term))));
  if(sort==="default")visible=[...visible].sort((a,b)=>Number(b.can_review)-Number(a.can_review));
  if(sort==="name")visible=[...visible].sort((a,b)=>(a.display_name??a.stem).localeCompare(b.display_name??b.stem,"ru"));
  if(sort==="clips")visible=[...visible].sort((a,b)=>b.clip_count-a.clip_count);
  const ready=items.filter(x=>x.status==="ready").length;
  if(creating)return <main className="workspace wizard-workspace"><ProjectWizard onClose={()=>setCreating(false)}/></main>;
  return <main className="workspace project-home">
    <div className="workspace-heading"><div><h1>Проекты</h1><p className="secondary">Продолжите монтаж или подготовьте новое видео</p></div>
      <button type="button" className="v2-primary" aria-expanded={creating} onClick={()=>setCreating(v=>!v)}><UiIcon name="plus"/>Новый проект</button>
    </div>
    {q.isLoading&&<section className="v2-panel" role="status">Загрузка проектов…</section>}
    {q.isError&&<section className="v2-panel" role="alert"><h2 className="v2-alert">Ошибка: не удалось загрузить проекты</h2><p className="secondary">Проверьте подключение к локальному серверу.</p><div><button className="v2-button" onClick={()=>void q.refetch()}>Повторить загрузку</button></div></section>}
    {q.isSuccess&&<>
      <section className="project-stats" aria-label="Сводка проектов">
        <div className="project-stat"><strong>{items.length}</strong><span>Всего проектов</span></div>
        <div className="project-stat"><strong>{ready}</strong><span>Есть ролики</span></div>
        <div className="project-stat"><strong>{items.filter(s=>s.status==="unprocessed"||s.status==="draft").length}</strong><span>Не завершены</span></div>
      </section>
      <div className="project-toolbar">
        <label>Поиск<input className="v2-input" value={search} maxLength={120} placeholder="Название проекта" onChange={e=>setSearch(e.target.value)}/></label>
        <button className="v2-button project-filter-toggle" type="button" aria-expanded={filtersOpen} aria-controls="project-filters" onClick={()=>setFiltersOpen(v=>!v)}><UiIcon name="settings"/>Фильтры{status!=="all"||sort!=="default"?" · активны":""}</button>
        <div id="project-filters" className="project-filter-fields" data-open={filtersOpen}>
        <label>Статус<select className="v2-input" value={status} onChange={e=>setStatus(e.target.value)} aria-label="Фильтр проектов">
          <option value="all">Все проекты</option>{(Object.entries({ready:"Есть ролики",unprocessed:"Не обработан",draft:"Черновик",failed:"Ошибка",empty:"Нет роликов",unknown:"Неясный статус"}) as [ProjectItem["status"],string][]).map(([v,n])=><option key={v} value={v}>{n}</option>)}
        </select></label>
        <label>Сортировка<select className="v2-input" value={sort} onChange={e=>setSort(e.target.value)}>
          <option value="default">С готовыми клипами первыми</option><option value="name">По названию</option><option value="clips">По числу клипов</option></select></label>
        <SizePicker value={size} onChange={setSize}/>
        <button type="button" className="v2-button" aria-pressed={compact} onClick={()=>{const next=!compact;setCompact(next);persist.setCompactProjects(next);}}>{compact?"Карточки":"Компактный список"}</button>
        </div>
      </div>
      {!items.length&&<section className="v2-panel"><h2>{L.noSources}</h2><p className="secondary">Выберите видео в мастере создания проекта или попробуйте деморедактор.</p></section>}
      {!!items.length&&!visible.length&&<section className="v2-panel"><h2>Ничего не найдено</h2><div><button className="v2-button" onClick={()=>{setSearch("");setStatus("all");}}>Сбросить фильтры</button></div></section>}
      <ul className={"project-list"+(compact?" project-list-compact":"")}>{visible.map(s=><SourceRow key={s.stem} source={s} thumbH={compact?48:SIZES[size].thumbH} onOpen={()=>onSelect(s.stem)}/>)}</ul>
    </>}
    {demo.data?.enabled&&!demo.isError&&<section className="v2-panel demo-entry"><div><h2>Попробуйте редактор</h2><p className="secondary">Учебный проект: нарезка, текст, эффекты и локальный тестовый MP4. Реальные видео не используются.</p></div>
      <button className="v2-button" onClick={()=>navigate({name:"editor"})}>Открыть деморедактор</button></section>}
  </main>;
}
