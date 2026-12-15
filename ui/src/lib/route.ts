import { useEffect, useRef, useState } from "react";
import type {SourceScope} from "../api/client";

/**
 * Three levels, each with its own address so the browser Back button works:
 *   #/                         → all sources
 *   #/s/<stem>                 → overview of one source (grid / list)
 *   #/s/<stem>/<clip>?v=<var>  → step-by-step review
 */
export type DemoExportRef={revision:number;sha:string;uid:string};
export type Route =
  | { name: "sources" }
  | { name: "add"; from: "sources"|"editor" }
  | { name: "export"; cut?:DemoExportRef; invalidCut?:true }
  | { name: "jobs" }
  | { name: "editor"; scope?:SourceScope }
  | { name: "settings" }
  | { name: "overview"; stem: string }
  | { name: "review"; stem: string; clip: string; variant: string };

export function parseRoute(hash: string): Route {
  const [path, query = ""] = hash.replace(/^#/, "").split("?");
  let parts:string[];
  try{parts=path.split("/").filter(Boolean).map(decodeURIComponent);}catch{return {name:"sources"};}
  if (parts.length === 1 && parts[0] === "export") {
    if(!query)return {name:"export"};
    const p=new URLSearchParams(query),revision=p.get("demo_revision")??"",sha=p.get("demo_sha")??"",uid=p.get("demo_uid")??"";
    if([...p.keys()].length!==3||p.getAll("demo_revision").length!==1||p.getAll("demo_sha").length!==1||p.getAll("demo_uid").length!==1||
       !/^(0|[1-9][0-9]{0,2})$/.test(revision)||Number(revision)>100||
       !/^[0-9a-f]{64}$/.test(sha)||!/^[0-9a-f]{64}$/.test(uid))return {name:"export",invalidCut:true};
    return {name:"export",cut:{revision:Number(revision),sha,uid}};
  }
  if(parts[0]==="add"&&!query&&(parts.length===1||(parts.length===2&&parts[1]==="editor")))
    return {name:"add",from:parts[1]==="editor"?"editor":"sources"};
  if (parts.length === 1 && parts[0] === "jobs") return { name: "jobs" };
  if(parts[0]==="editor"){
    if(!query&&parts.length===1)return {name:"editor"};
    if(!query&&parts.length===3&&/^local-[0-9a-f]{32}$/.test(parts[1])&&/^[0-9a-f]{64}$/.test(parts[2]))
      return {name:"editor",scope:{source_id:parts[1],source_sha256:parts[2]}};
    return {name:"sources"};
  }
  if (parts.length === 1 && parts[0] === "settings") return {name:"settings"};
  if (parts[0] === "s" && parts[1]) {
    if (parts[2]) {
      const v = new URLSearchParams(query).get("v") ?? "";
      return { name: "review", stem: parts[1], clip: parts[2], variant: v };
    }
    return { name: "overview", stem: parts[1] };
  }
  return { name: "sources" };
}

export function formatRoute(r: Route): string {
  if (r.name === "sources") return "#/";
  if (r.name === "add") return r.from==="editor"?"#/add/editor":"#/add";
  if (r.name === "export") return r.invalidCut?"#/export?invalid=1":r.cut?
    "#/export?"+new URLSearchParams({demo_revision:String(r.cut.revision),demo_sha:r.cut.sha,demo_uid:r.cut.uid}):"#/export";
  if(r.name==="editor"&&r.scope)return "#/editor/"+encodeURIComponent(r.scope.source_id)+"/"+encodeURIComponent(r.scope.source_sha256);
  if (r.name === "jobs" || r.name === "editor" || r.name === "settings") return "#/"+r.name;
  const base = `#/s/${encodeURIComponent(r.stem)}`;
  if (r.name === "overview") return base;
  const q = r.variant ? `?v=${encodeURIComponent(r.variant)}` : "";
  return `${base}/${encodeURIComponent(r.clip)}${q}`;
}

// The registered editor owns its unsaved text and unresolved command in memory.
// A single guard covers both app navigation and browser hash/history navigation.
type LeaveGuard=(next:Route)=>boolean;
let editorLeaveGuard:LeaveGuard|null=null;
export function registerEditorLeaveGuard(guard:LeaveGuard){
  editorLeaveGuard=guard;
  return ()=>{if(editorLeaveGuard===guard)editorLeaveGuard=null;};
}
function allowRoute(next:Route,previous:Route){
  // Switching to another editor source is leaving the current draft.
  return (next.name==="editor"&&previous.name==="editor"&&formatRoute(next)===formatRoute(previous))||
    !editorLeaveGuard||editorLeaveGuard(next);
}

/** replace=true changes the address without adding a Back-button step (used for J/K/V). */
export function navigate(r: Route, replace = false): void {
  if(!allowRoute(r,parseRoute(location.hash)))return;
  const hash = formatRoute(r);
  if (replace) history.replaceState(null, "", hash);
  else location.hash = hash;
  if (replace) window.dispatchEvent(new HashChangeEvent("hashchange"));
}

export function useRoute(): Route {
  const [route, setRoute] = useState<Route>(() => parseRoute(location.hash));
  const current=useRef(route);
  useEffect(() => {
    const on = () => {
      const next=parseRoute(location.hash);
      if(current.current.name==="editor"&&!allowRoute(next,current.current)){
        history.replaceState(null,"",formatRoute(current.current));
        return;
      }
      current.current=next;
      setRoute(next);
    };
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}
