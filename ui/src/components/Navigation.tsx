import { navigate,type Route } from "../lib/route";
import { UiIcon } from "./UiIcon";
export function Navigation({route,onEditor}:{route:Route;onEditor:()=>void}){
  return <nav className="app-nav" aria-label="Разделы приложения">
    <button type="button" aria-current={route.name==="sources"||route.name==="overview"?"page":undefined} onClick={()=>navigate({name:"sources"})}><UiIcon name="folder"/>Проекты</button>
    <button type="button" aria-current={route.name==="review"||route.name==="editor"||(route.name==="export"&&(route.cut||route.invalidCut))?"page":undefined} onClick={()=>{if(route.name==="export"&&(route.cut||route.invalidCut))navigate({name:"editor"});else if(route.name!=="editor"&&route.name!=="review")onEditor();}}><UiIcon name="scissors"/>Редактор</button>
    <button type="button" aria-current={route.name==="jobs"?"page":undefined} onClick={()=>navigate({name:"jobs"})}><UiIcon name="jobs"/>Задания</button>
    <button type="button" aria-current={route.name==="settings"||(route.name==="export"&&!route.cut&&!route.invalidCut)?"page":undefined} onClick={()=>navigate({name:"settings"})}><UiIcon name="settings"/>Настройки</button>
  </nav>;
}
