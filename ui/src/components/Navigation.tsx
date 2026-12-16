import { navigate,type Route } from "../lib/route";
import { UiIcon } from "./UiIcon";
export function Navigation({route,onEditor}:{route:Route;onEditor:()=>void}){
  return <nav className="app-nav" aria-label="Разделы приложения">
    <button type="button" aria-current={route.name==="sources"||route.name==="overview"||(route.name==="add"&&route.from==="sources")?"page":undefined} onClick={()=>navigate({name:"sources"})}><UiIcon name="folder"/>Мои видео</button>
    <button type="button" aria-current={route.name==="review"||route.name==="editor"||(route.name==="add"&&route.from==="editor")||(route.name==="export"&&(route.cut||route.invalidCut))?"page":undefined} onClick={()=>{if(route.name==="export"&&(route.cut||route.invalidCut))navigate({name:"editor"});else if(route.name!=="editor"&&route.name!=="review")onEditor();}}><UiIcon name="scissors"/>Редактор</button>
    <button className="nav-settings" type="button" aria-label="Настройки" title="Настройки" aria-current={route.name==="jobs"||route.name==="settings"||(route.name==="export"&&!route.cut&&!route.invalidCut)?"page":undefined} onClick={()=>navigate({name:"settings"})}><UiIcon name="settings"/></button>
  </nav>;
}
