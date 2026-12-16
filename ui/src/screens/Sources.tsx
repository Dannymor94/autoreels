import {useState} from "react";
import { useQuery } from "@tanstack/react-query";
import { api,type ProjectItem } from "../api/client";
import { L } from "../labels";
import { SourceRow } from "../components/SourceRow";
import { SizePicker } from "../components/SizePicker";
import { UiIcon } from "../components/UiIcon";
import { SIZES,useSize } from "../lib/size";
import { navigate } from "../lib/route";
import { persist } from "../lib/persist";
import {useLocalIntake,LocalIntakeCard} from "../components/LocalIntakeCard";
import {useLocalLibrary,LocalLibrary} from "../components/LocalLibrary";

export function Sources({onSelect}:{onSelect:(stem:string)=>void}){
  const q=useQuery({queryKey:["projects"],queryFn:api.projects,retry:false});
  const demo=useQuery({queryKey:["synthetic-cut"],queryFn:()=>api.syntheticCut(),retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const intake=useLocalIntake();
  const library=useLocalLibrary(intake.data?.enabled===true&&!intake.isError);
  const libraryMode=Array.isArray(library.data);
  const [size,setSize]=useSize();
  const [filtersOpen,setFiltersOpen]=useState(false);
  const [compact,setCompact]=useState(()=>persist.compactProjects());
  const [search,setSearch]=useState(""),[status,setStatus]=useState("all"),[sort,setSort]=useState("default");
  const items=q.data??[];
  const term=search.trim().toLocaleLowerCase("ru");
  let visible=items.filter(s=>(status==="all"||s.status===status)&&(!term||[s.display_name??"",s.stem].some(v=>v.toLocaleLowerCase("ru").includes(term))));
  if(sort==="default")visible=[...visible].sort((a,b)=>Number(b.can_review)-Number(a.can_review));
  if(sort==="name")visible=[...visible].sort((a,b)=>(a.display_name??a.stem).localeCompare(b.display_name??b.stem,"ru"));
  if(sort==="clips")visible=[...visible].sort((a,b)=>b.clip_count-a.clip_count);
  return <main className="workspace project-home">
    <div className="workspace-heading"><div><h1>Мои видео</h1><p className="secondary">Откройте готовые ролики или выберите другое видео.</p></div>
      <button type="button" className="v2-primary" onClick={()=>navigate({name:"add",from:"sources"})}><UiIcon name="plus"/>Добавить видео</button>
    </div>
    {libraryMode&&<LocalLibrary items={library.data!}/>}
    {intake.data?.enabled&&library.isError&&<section className="v2-panel" role="alert">Не удалось загрузить библиотеку. <button onClick={()=>void library.refetch()}>Повторить</button></section>}
    {!libraryMode&&intake.data?.enabled&&!intake.isError&&<LocalIntakeCard state={intake.data}/>}
    {q.isLoading&&<section className="v2-panel" role="status">Загрузка видео…</section>}
    {q.isError&&<section className="v2-panel" role="alert"><h2 className="v2-alert">Ошибка: не удалось загрузить видео</h2><p className="secondary">Проверьте подключение к локальному серверу.</p><div><button className="v2-button" onClick={()=>void q.refetch()}>Повторить загрузку</button></div></section>}
    {q.isSuccess&&<>
      <div className="project-toolbar">
        <label>Поиск<input className="v2-input" value={search} maxLength={120} placeholder="Название видео" onChange={e=>setSearch(e.target.value)}/></label>
        <button className="v2-button project-filter-toggle" type="button" aria-expanded={filtersOpen} aria-controls="project-filters" onClick={()=>setFiltersOpen(v=>!v)}><UiIcon name="settings"/>Фильтры{status!=="all"||sort!=="default"?" · активны":""}</button>
        <div id="project-filters" className="project-filter-fields" data-open={filtersOpen}>
        <label>Статус<select className="v2-input" value={status} onChange={e=>setStatus(e.target.value)} aria-label="Фильтр видео">
          <option value="all">Все видео</option>{(Object.entries({ready:"Есть ролики",unprocessed:"Не обработан",draft:"Черновик",failed:"Ошибка",empty:"Нет роликов",unknown:"Неясный статус"}) as [ProjectItem["status"],string][]).map(([v,n])=><option key={v} value={v}>{n}</option>)}
        </select></label>
        <label>Сортировка<select className="v2-input" value={sort} onChange={e=>setSort(e.target.value)}>
          <option value="default">С готовыми клипами первыми</option><option value="name">По названию</option><option value="clips">По числу клипов</option></select></label>
        <SizePicker value={size} onChange={setSize}/>
        <button type="button" className="v2-button" aria-pressed={compact} onClick={()=>{const next=!compact;setCompact(next);persist.setCompactProjects(next);}}>{compact?"Карточки":"Компактный список"}</button>
        </div>
      </div>
      {!libraryMode&&!items.length&&<section className="v2-panel"><h2>{L.noSources}</h2><p className="secondary">Выберите «Добавить видео». Пока доступен просмотр на устройстве; обработка своих файлов ещё не подключена.</p></section>}
      {!!items.length&&!visible.length&&<section className="v2-panel"><h2>Ничего не найдено</h2><div><button className="v2-button" onClick={()=>{setSearch("");setStatus("all");}}>Сбросить фильтры</button></div></section>}
      <ul className={"project-list"+(compact?" project-list-compact":"")}>{visible.map(s=><SourceRow key={s.stem} source={s} thumbH={compact?48:SIZES[size].thumbH} onOpen={()=>onSelect(s.stem)}/>)}</ul>
    </>}
    {demo.data?.enabled&&!demo.isError&&<section className="v2-panel demo-entry"><div><h2>Тестовый режим</h2><p className="secondary">Учебный проект: нарезка, текст, эффекты и локальный тестовый MP4. Реальные видео не используются.</p></div>
      <button className="v2-button" onClick={()=>navigate({name:"editor"})}>Открыть деморедактор</button></section>}
  </main>;
}
