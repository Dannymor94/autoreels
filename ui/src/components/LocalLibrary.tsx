import {useQuery} from "@tanstack/react-query";
import {useState} from "react";
import {api,type LocalIntakeView} from "../api/client";
import {LocalIntakeCard} from "./LocalIntakeCard";

export const localLibraryKey=["local-library"];
export function useLocalLibrary(enabled:boolean){
  return useQuery({queryKey:localLibraryKey,queryFn:()=>api.localLibrary(),
    enabled,retry:false,refetchOnMount:"always"});
}
export function LocalLibrary({items}:{items:LocalIntakeView[]}){
  const [selected,setSelected]=useState<string|null>(null);
  return <section className="v2-panel" aria-label="Локальная библиотека">
    <h2>Добавленные видео · {items.length}</h2>
    <p className="secondary">Тестовый режим: локальное хранение и предпросмотр. Монтаж доступен только для отдельно подготовленных видео.</p>
    {!items.length&&<p>Добавьте первое видео.</p>}
    <ul className="project-list">{items.map(item=>{
      if(!item.source_id||!item.source_sha256||!item.preview_sha256)return null;
      const open=selected===item.source_id;
      const url="/api/local-library/preview?"+new URLSearchParams({
        source_id:item.source_id,source_sha256:item.source_sha256,sha256:item.preview_sha256});
      return <li className="v2-panel" key={item.source_id}>
        <h3>{item.filename}</h3>
        <p className="secondary">{item.width}×{item.height} · {Math.round(item.duration_s??0)} с · {(Number(item.size_bytes)/1048576).toFixed(2)} МиБ</p>
        <button type="button" className="v2-button" aria-expanded={open} onClick={()=>setSelected(open?null:item.source_id)}>{open?"Закрыть предпросмотр":"Открыть видео"}</button>
        {open&&<><video className="wizard-video" aria-label="Совместимый предпросмотр" controls playsInline preload="metadata" src={url}/>
          <p className="secondary">Первые {Math.round(item.preview_duration_s??0)} с. Оригинал сохранён без изменений.</p>
          <LocalIntakeCard state={item} compact scope={{source_id:item.source_id,source_sha256:item.source_sha256}}/></>}
      </li>;
    })}</ul>
  </section>;
}
