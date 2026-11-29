import {useQuery} from "@tanstack/react-query";
import {api} from "../api/client";
import {SyntheticEditor} from "../components/SyntheticEditor";
import {SyntheticCutPreview} from "../components/SyntheticCutPreview";
import {navigate} from "../lib/route";
export function DemoWorkspace(){
  const cut=useQuery({queryKey:["synthetic-cut"],queryFn:()=>api.syntheticCut(),retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const text=useQuery({queryKey:["synthetic-editor"],queryFn:api.syntheticEditor,retry:false,refetchOnWindowFocus:false,refetchOnReconnect:false});
  const active=!!cut.data?.enabled||!!text.data?.enabled;
  return <main className="workspace demo-workspace">
    <div className="workspace-heading"><div><h1>Редактор</h1><p className="secondary">{active?"Демонстрационный монтаж · синтетические материалы":"Выберите клип в проекте"}</p></div><button className="v2-button" onClick={()=>navigate({name:"sources"})}>К проектам</button></div>
    {(cut.isLoading||text.isLoading)&&<p role="status">Загрузка редактора…</p>}
    {(cut.isError||text.isError)&&<section className="v2-panel" role="alert"><p>Часть редактора недоступна.</p><button className="v2-button" onClick={()=>{void cut.refetch();void text.refetch();}}>Повторить</button></section>}
    {!active&&!cut.isLoading&&!text.isLoading&&!cut.isError&&!text.isError&&<section className="v2-panel"><h2>Нет открытого клипа</h2><p className="secondary">Демонстрационный режим выключен. Откройте клип из готового проекта.</p></section>}
    {text.data?.enabled&&<SyntheticEditor/>}
    {cut.data?.enabled&&<SyntheticCutPreview/>}
  </main>;
}
