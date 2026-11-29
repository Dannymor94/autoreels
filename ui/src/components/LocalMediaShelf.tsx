import {useEffect,useRef,useState} from "react";
import {inspectLocalMedia,MAX_FILES,MAX_FILE_BYTES,MAX_TOTAL_BYTES,type SelectedMedia} from "../lib/localMedia";
type Props={onPreviewImage?:(item:SelectedMedia)=>void;onRemove?:(sha256:string)=>void;onClear?:()=>void};
export function LocalMediaShelf({onPreviewImage,onRemove,onClear}:Props={}){
  const [items,setItems]=useState<SelectedMedia[]>([]);
  const [busy,setBusy]=useState(false);
  const [notice,setNotice]=useState("");
  const guard=useRef(false),alive=useRef(true);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  async function add(files:File[]){
    if(guard.current||!files.length)return;
    guard.current=true;setBusy(true);setNotice("");
    const next=[...items];let added=0,duplicates=0,rejected=0;
    try{
      // Bound the number of hash operations in a single selection as well as retained bytes.
      for(const file of files.slice(0,MAX_FILES)){
        if(!alive.current)break;
        if(file.size>MAX_FILE_BYTES||next.reduce((n,x)=>n+x.file.size,0)+file.size>MAX_TOTAL_BYTES||next.length>=MAX_FILES){rejected++;continue;}
        try{
          const media=await inspectLocalMedia(file);
          if(next.some(x=>x.sha256===media.sha256)){duplicates++;continue;}
          next.push(media);added++;
        }catch{rejected++;}
      }
      rejected+=Math.max(0,files.length-MAX_FILES);
      if(alive.current){setItems(next);setNotice("Добавлено: "+added+" · Дубликатов: "+duplicates+" · Отклонено: "+rejected);}
    }finally{guard.current=false;if(alive.current)setBusy(false);}
  }
  return <section className="pipeline-settings" aria-label="Локальная библиотека медиа">
    <h2>Локальная библиотека медиа</h2>
    <p className="secondary">Выберите PNG, WAV или MP4 на устройстве. До 8 файлов, 16 МиБ на файл, 32 МиБ суммарно. Только выбор и проверка заголовка и хэша. {onPreviewImage?"PNG можно явно примерить в тестовом кадре. ":""}Подключение к сохранённому проекту ещё не включено. Файлы не отправляются и не сохраняются после закрытия экрана или перезагрузки.</p>
    <label>Выбрать локальные файлы<input aria-label="Выбрать локальные файлы" type="file" accept=".png,.wav,.mp4" multiple disabled={busy}
      onChange={e=>{const files=Array.from(e.currentTarget.files??[]);e.currentTarget.value="";void add(files);}}/></label>
    <p role="status">Выбрано файлов: {items.length}</p>
    {busy&&<p role="status">Проверка файлов…</p>}
    {notice&&<p role="status">{notice}</p>}
    {items.map(item=><div key={item.sha256} className="module-setting" style={{overflowWrap:"anywhere"}}>
      <strong>{item.file.name}</strong>
      <p className="secondary">{item.kind==="image"?"Фото":item.kind==="audio"?"Аудио":"Видео"} · {item.file.size} байт{item.width?" · "+item.width+"×"+item.height:""} · SHA-256 {item.sha256.slice(0,12)}…</p>
      {onPreviewImage&&item.kind==="image"&&<button type="button" disabled={busy||!item.width||!item.height||item.width*item.height>4194304}
        aria-label={"Примерить PNG "+item.file.name} onClick={()=>onPreviewImage(item)}>Примерить в кадре</button>}
      <button type="button" disabled={busy} aria-label={"Убрать "+item.file.name} onClick={()=>{setItems(old=>old.filter(x=>x.sha256!==item.sha256));setNotice("");onRemove?.(item.sha256);}}>Убрать из выбора</button>
    </div>)}
    <button type="button" disabled={busy||!items.length} onClick={()=>{setItems([]);setNotice("");onClear?.();}}>Очистить выбор</button>
  </section>;
}
