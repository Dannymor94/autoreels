import {useQuery} from "@tanstack/react-query";
import {useState} from "react";
import {api} from "../api/client";
import {SyntheticEditor} from "../components/SyntheticEditor";
import {RegisteredEditor} from "../components/RegisteredEditor";
import {SyntheticCutPreview} from "../components/SyntheticCutPreview";
import {navigate} from "../lib/route";
export function DemoWorkspace(){
  const cut=useQuery({queryKey:["synthetic-cut"],queryFn:()=>api.syntheticCut(),retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const text=useQuery({queryKey:["synthetic-editor"],queryFn:api.syntheticEditor,retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const registered=useQuery({queryKey:["registered-editor"],queryFn:api.registeredEditor,retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const active=!!cut.data?.enabled||!!text.data?.enabled||!!registered.data?.enabled;
  const [textOpen,setTextOpen]=useState(false);
  return <main className="workspace demo-workspace">
    <div className="workspace-heading"><div><h1>Редактор</h1><p className="secondary">{registered.data?.enabled?"Зарегистрированный тестовый план":active?"Демонстрационный монтаж · синтетические материалы":"Выберите клип в проекте"}</p></div><button className="v2-button" onClick={()=>navigate({name:"sources"})}>К проектам</button></div>
    {(cut.isLoading||text.isLoading||registered.isLoading)&&<p role="status">Загрузка редактора…</p>}
    {(cut.isError||text.isError)&&<section className="v2-panel" role="alert"><p>Часть редактора недоступна.</p><button className="v2-button" onClick={()=>{void cut.refetch();void text.refetch();}}>Повторить</button></section>}
    {!active&&!cut.isLoading&&!text.isLoading&&!registered.isLoading&&!cut.isError&&!text.isError&&!registered.isError&&<section className="v2-panel"><h2>Нет открытого клипа</h2><p className="secondary">Демонстрационный режим выключен. Откройте клип из готового проекта.</p></section>}
    {registered.isError&&<section className="v2-panel" role="alert">Рабочий тестовый план недоступен. <button onClick={()=>void registered.refetch()}>Повторить</button></section>}
    {registered.data?.enabled&&<RegisteredEditor/>}
    {cut.data?.enabled&&<SyntheticCutPreview/>}
    {text.data?.enabled&&<details className="v2-panel separate-text-demo" onToggle={e=>setTextOpen(e.currentTarget.open)}>
      <summary>Текст · отдельная демонстрация</summary>
      <p className="secondary">Другой тестовый план, не субтитры текущей нарезки. Закрытие сбрасывает несохранённую правку текста.</p>
      {textOpen&&<SyntheticEditor/>}
    </details>}
  </main>;
}
