import {useQuery} from "@tanstack/react-query";
import {useState} from "react";
import {api,type SourceScope} from "../api/client";
import {useLocalLibrary} from "../components/LocalLibrary";
import {SyntheticEditor} from "../components/SyntheticEditor";
import {RegisteredEditor,type RegisteredAvailability} from "../components/RegisteredEditor";
import {SyntheticCutPreview} from "../components/SyntheticCutPreview";
import {navigate} from "../lib/route";
export function DemoWorkspace(){
  const cut=useQuery({queryKey:["synthetic-cut"],queryFn:()=>api.syntheticCut(),retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const text=useQuery({queryKey:["synthetic-editor"],queryFn:api.syntheticEditor,retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const [registered,setRegistered]=useState<RegisteredAvailability>("loading");
  const active=!!cut.data?.enabled||!!text.data?.enabled||registered==="enabled";
  const [textOpen,setTextOpen]=useState(false);
  const choose=!active&&!cut.isLoading&&!text.isLoading&&registered==="disabled"&&!cut.isError&&!text.isError;
  const projects=useQuery({queryKey:["projects"],queryFn:api.projects,enabled:choose,retry:false});
  const ready=(projects.data??[]).filter(p=>p.can_review);
  return <main className="workspace demo-workspace">
    <div className="workspace-heading"><div><h1>Редактор</h1><p className="secondary">{active?"Тестовый режим · учебное видео":"Выберите видео или откройте готовый ролик"}</p></div><div className="editor-entry-actions"><button className="v2-primary" onClick={()=>navigate({name:"add",from:"editor"})}>Добавить видео</button><button className="v2-button" onClick={()=>navigate({name:"sources"})}>К моим видео</button></div></div>
    {(cut.isLoading||text.isLoading||registered==="loading")&&<p role="status">Загрузка редактора…</p>}
    {(cut.isError||text.isError)&&<section className="v2-panel" role="alert"><p>Часть редактора недоступна.</p><button className="v2-button" onClick={()=>{void cut.refetch();void text.refetch();}}>Повторить</button></section>}
    {choose&&<section className="v2-panel"><h2>Откройте готовое видео</h2><p className="secondary">Здесь можно посмотреть готовые ролики. Обработка новых видео пока недоступна.</p>
      {projects.isLoading&&<p role="status">Загрузка видео…</p>}
      {projects.isError&&<p role="alert">Не удалось загрузить видео. <button onClick={()=>void projects.refetch()}>Повторить</button></p>}
      {projects.isSuccess&&!ready.length&&<p>Готовых видео для просмотра нет.</p>}
      <div className="editor-project-picker">{ready.map(p=><button type="button" className="v2-button" key={p.stem} onClick={()=>navigate({name:"overview",stem:p.stem})}>{p.display_name??p.stem} · {p.clip_count} кл.</button>)}</div>
      <p className="secondary">Тестовый монтаж доступен только в отдельном учебном режиме.</p></section>}
    <RegisteredEditor onAvailability={setRegistered}/>
    {cut.data?.enabled&&<SyntheticCutPreview/>}
    {text.data?.enabled&&<details className="v2-panel separate-text-demo" onToggle={e=>setTextOpen(e.currentTarget.open)}>
      <summary>Текст · отдельная демонстрация</summary>
      <p className="secondary">Другой тестовый план, не субтитры текущей нарезки. Закрытие сбрасывает несохранённую правку текста.</p>
      {textOpen&&<SyntheticEditor/>}
    </details>}
  </main>;
}

/** No unscoped demo fallback when the requested library editor is unavailable. */
export function ScopedEditorWorkspace({scope}:{scope:SourceScope}){
  const library=useLocalLibrary(true);
  const item=library.data?.find(p=>p.source_id===scope.source_id&&p.source_sha256===scope.source_sha256);
  const [registered,setRegistered]=useState<RegisteredAvailability>("loading");
  return <main className="workspace demo-workspace">
    <div className="workspace-heading"><div><h1>Редактор</h1>{item&&<p className="secondary">{item.filename} · тестовый проект</p>}</div>
      <button className="v2-button" onClick={()=>navigate({name:"sources"})}>К моим видео</button></div>
    {library.isPending&&<p role="status">Загрузка проекта…</p>}
    {library.isError&&<p role="alert">Не удалось открыть библиотеку. <button onClick={()=>void library.refetch()}>Повторить</button></p>}
    {library.isSuccess&&!item&&<p role="alert">Видео с этой идентичностью недоступно.</p>}
    {item&&!library.isError&&<>
      {registered==="loading"&&<p role="status">Загрузка редактора…</p>}
      {registered==="disabled"&&<p role="status">Сначала выберите ролик в библиотеке.</p>}
      <RegisteredEditor scope={scope} onAvailability={setRegistered}/>
    </>}
  </main>;
}
