import {useQuery} from "@tanstack/react-query";
import {useState} from "react";
import {api} from "../api/client";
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
    <div className="workspace-heading"><div><h1>Редактор</h1><p className="secondary">{registered==="enabled"?"Зарегистрированный тестовый план":active?"Демонстрационный монтаж · синтетические материалы":"Выберите клип в проекте"}</p></div><button className="v2-button" onClick={()=>navigate({name:"sources"})}>К проектам</button></div>
    {(cut.isLoading||text.isLoading||registered==="loading")&&<p role="status">Загрузка редактора…</p>}
    {(cut.isError||text.isError)&&<section className="v2-panel" role="alert"><p>Часть редактора недоступна.</p><button className="v2-button" onClick={()=>{void cut.refetch();void text.refetch();}}>Повторить</button></section>}
    {choose&&<section className="v2-panel"><h2>Выберите готовый проект</h2><p className="secondary">Откройте клип для просмотра и ревью. Монтаж нового исходника пока не включён в рабочем режиме.</p>
      {projects.isLoading&&<p role="status">Загрузка проектов…</p>}
      {projects.isError&&<p role="alert">Не удалось загрузить проекты. <button onClick={()=>void projects.refetch()}>Повторить</button></p>}
      {projects.isSuccess&&!ready.length&&<p>Готовых проектов для просмотра нет.</p>}
      <div className="editor-project-picker">{ready.map(p=><button type="button" className="v2-button" key={p.stem} onClick={()=>navigate({name:"overview",stem:p.stem})}>{p.display_name??p.stem} · {p.clip_count} кл.</button>)}</div>
      <p className="secondary">Для безопасного пробного монтажа запустите Start Demo.command из папки проекта.</p></section>}
    <RegisteredEditor onAvailability={setRegistered}/>
    {cut.data?.enabled&&<SyntheticCutPreview/>}
    {text.data?.enabled&&<details className="v2-panel separate-text-demo" onToggle={e=>setTextOpen(e.currentTarget.open)}>
      <summary>Текст · отдельная демонстрация</summary>
      <p className="secondary">Другой тестовый план, не субтитры текущей нарезки. Закрытие сбрасывает несохранённую правку текста.</p>
      {textOpen&&<SyntheticEditor/>}
    </details>}
  </main>;
}
